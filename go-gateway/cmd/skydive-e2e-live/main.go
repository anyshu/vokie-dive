package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var reRawSKToken = regexp.MustCompile(`\bsk-[A-Za-z0-9_\-]{12,}`)

type stageResult struct {
	Name       string
	Status     string
	DurationMs int64
	Detail     string
}

type runner struct {
	rootDir          string
	jevURL           string
	gwURL            string
	httpClient       *http.Client
	results          []stageResult
	cleanupFns       []func()
	textEditOpened   bool
	textEditWasUp    bool
	tempDocPath      string
}

func (r *runner) addCleanup(fn func()) {
	r.cleanupFns = append(r.cleanupFns, fn)
}

func (r *runner) cleanup() {
	for i := len(r.cleanupFns) - 1; i >= 0; i-- {
		r.cleanupFns[i]()
	}
}

func (r *runner) record(name string, ok bool, start time.Time, detail string) {
	st := "PASS"
	if !ok {
		st = "FAIL"
	}
	res := stageResult{
		Name:       name,
		Status:     st,
		DurationMs: time.Since(start).Milliseconds(),
		Detail:     detail,
	}
	r.results = append(r.results, res)
	fmt.Printf("[%s] %-36s | %5dms | %s\n", res.Status, res.Name, res.DurationMs, res.Detail)
}

func resolveRepoRoot() string {
	wd, _ := os.Getwd()
	for _, cand := range []string{wd, filepath.Dir(wd), filepath.Dir(filepath.Dir(wd))} {
		if _, err := os.Stat(filepath.Join(cand, "build.sh")); err == nil {
			return cand
		}
	}
	return wd
}

func resolvePython(rootDir string) string {
	if p := strings.TrimSpace(os.Getenv("SKYDIVE_PYTHON")); p != "" {
		return p
	}
	localVenv := filepath.Join(rootDir, ".venv", "bin", "python")
	if _, err := os.Stat(localVenv); err == nil {
		return localVenv
	}
	return "python3"
}

func resolveEnvPath(rootDir string) string {
	if p := strings.TrimSpace(os.Getenv("SKYDIVE_ENV_PATH")); p != "" {
		return p
	}
	return filepath.Join(rootDir, ".env")
}

func resolveModelsJSON(rootDir string) string {
	if p := strings.TrimSpace(os.Getenv("SKYDIVE_MODELS_JSON")); p != "" {
		return p
	}
	return filepath.Join(rootDir, ".models.json")
}

func isProcessRunning(name string) bool {
	cmd := exec.Command("pgrep", "-x", name)
	return cmd.Run() == nil
}

func stopProcessGracefully(cmd *exec.Cmd) {
	if cmd == nil || cmd.Process == nil {
		return
	}
	_ = cmd.Process.Signal(os.Interrupt)
	done := make(chan error, 1)
	go func() {
		done <- cmd.Wait()
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		_ = cmd.Process.Kill()
		<-done
	}
}

func (r *runner) httpJSON(method, endpoint string, body any, timeout time.Duration) (int, map[string]any, string, error) {
	var bodyReader io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return 0, nil, "", err
		}
		bodyReader = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, endpoint, bodyReader)
	if err != nil {
		return 0, nil, "", err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	client := &http.Client{Timeout: timeout}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, "", err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		return resp.StatusCode, nil, "", err
	}
	var parsed map[string]any
	_ = json.Unmarshal(raw, &parsed)
	return resp.StatusCode, parsed, string(raw), nil
}

func (r *runner) pollUntil(timeout time.Duration, interval time.Duration, check func() (bool, string)) (bool, string) {
	deadline := time.Now().Add(timeout)
	var lastMsg string
	for time.Now().Before(deadline) {
		ok, msg := check()
		if ok {
			return true, msg
		}
		lastMsg = msg
		time.Sleep(interval)
	}
	return false, lastMsg
}

func (r *runner) readTextEditAX() (string, bool, string) {
	code, resp, raw, err := r.httpJSON(http.MethodPost, r.gwURL+"/debug/ax", map[string]any{
		"action": "ax_read_value",
	}, 5*time.Second)
	if err != nil {
		return "", false, err.Error()
	}
	if code != 200 {
		return "", false, fmt.Sprintf("HTTP %d: %s", code, raw)
	}
	if ok, _ := resp["ok"].(bool); !ok {
		errMsg, _ := resp["error"].(string)
		return "", false, errMsg
	}
	val, _ := resp["value"].(string)
	return val, true, ""
}

func main() {
	os.Exit(run())
}

func pickFreePort(preferred int) int {
	ln, err := net.Listen("tcp", fmt.Sprintf("127.0.0.1:%d", preferred))
	if err == nil {
		_ = ln.Close()
		return preferred
	}
	ln2, err2 := net.Listen("tcp", "127.0.0.1:0")
	if err2 != nil {
		return preferred
	}
	defer ln2.Close()
	if addr, ok := ln2.Addr().(*net.TCPAddr); ok && addr.Port > 0 {
		return addr.Port
	}
	return preferred
}

func run() int {
	rootDir := resolveRepoRoot()
	jevPort := pickFreePort(18761)
	gwPort := pickFreePort(18762)
	fmt.Printf("Allocated E2E ports: jev_worker=127.0.0.1:%d skydive-gateway=127.0.0.1:%d\n", jevPort, gwPort)
	r := &runner{
		rootDir:    rootDir,
		jevURL:     fmt.Sprintf("http://127.0.0.1:%d", jevPort),
		gwURL:      fmt.Sprintf("http://127.0.0.1:%d", gwPort),
		httpClient: &http.Client{Timeout: 30 * time.Second},
	}
	defer r.cleanup()

	tempDataDir, err := os.MkdirTemp("", "skydive-e2e-live-data-*")
	if err != nil {
		fmt.Fprintf(os.Stderr, "failed to create temp data dir: %v\n", err)
		return 1
	}
	r.addCleanup(func() { _ = os.RemoveAll(tempDataDir) })

	r.textEditWasUp = isProcessRunning("TextEdit")
	r.addCleanup(func() {
		if r.tempDocPath != "" {
			_ = os.Remove(r.tempDocPath)
		}
		if r.textEditOpened && !r.textEditWasUp {
			_ = exec.Command("pkill", "-x", "TextEdit").Run()
		}
	})

	envPath := resolveEnvPath(rootDir)
	modelsJSON := resolveModelsJSON(rootDir)
	pythonBin := resolvePython(rootDir)
	goBinDir := filepath.Join(rootDir, "go-gateway", "bin")
	hostBin := filepath.Join(rootDir, "macos-host", ".build", "release", "SkydiveHost.app", "Contents", "MacOS", "SkydiveHost")
	if _, err := os.Stat(hostBin); err != nil {
		fmt.Fprintf(os.Stderr, "missing signed SkydiveHost binary at %s: %v\n", hostBin, err)
		return 1
	}

	// 1. Process 1: python/jev_worker.py
	s1Start := time.Now()
	jevProcName := fmt.Sprintf("Process1: jev_worker (:%d)", jevPort)
	jevLog, _ := os.Create(filepath.Join(tempDataDir, "jev_worker.log"))
	jevCmd := exec.Command(pythonBin, filepath.Join(rootDir, "python", "jev_worker.py"))
	jevCmd.Dir = rootDir
	jevCmd.Env = append(os.Environ(),
		"SKYDIVE_MODELS_JSON="+modelsJSON,
		"JEV_PORT="+strconv.Itoa(jevPort),
		"PYTHONUNBUFFERED=1",
	)
	jevCmd.Stdout = jevLog
	jevCmd.Stderr = jevLog
	if err := jevCmd.Start(); err != nil {
		r.record(jevProcName, false, s1Start, "start failed: "+err.Error())
		return 1
	}
	r.addCleanup(func() {
		stopProcessGracefully(jevCmd)
		if jevLog != nil {
			_ = jevLog.Close()
		}
	})

	jevOK, jevMsg := r.pollUntil(90*time.Second, 500*time.Millisecond, func() (bool, string) {
		code, parsed, raw, err := r.httpJSON(http.MethodGet, r.jevURL+"/health", nil, 2*time.Second)
		if err != nil {
			return false, err.Error()
		}
		if code == 200 && parsed["status"] == "ok" {
			return true, fmt.Sprintf("checkpoint=%v", parsed["checkpoint"])
		}
		return false, fmt.Sprintf("code=%d raw=%s", code, raw)
	})
	if jevOK {
		pcm := make([]byte, 5120)
		req, _ := http.NewRequest(http.MethodPost, r.jevURL+"/audio/chunk", bytes.NewReader(pcm))
		req.Header.Set("Content-Type", "application/octet-stream")
		resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
		if err != nil {
			jevOK = false
			jevMsg = "POST /audio/chunk failed: " + err.Error()
		} else {
			var chunkRes map[string]any
			_ = json.NewDecoder(resp.Body).Decode(&chunkRes)
			_ = resp.Body.Close()
			bufBytes, _ := chunkRes["buffered_bytes"].(float64)
			okFlag, _ := chunkRes["ok"].(bool)
			if !okFlag || int(bufBytes) != 5120 {
				jevOK = false
				jevMsg = fmt.Sprintf("unexpected /audio/chunk response: %v", chunkRes)
			} else {
				jevMsg = fmt.Sprintf("health=ok buffered_bytes=%d (%s)", int(bufBytes), jevMsg)
			}
		}
	}
	r.record(jevProcName, jevOK, s1Start, jevMsg)

	// 2. Process 2: skydive-gateway
	s2Start := time.Now()
	gwProcName := fmt.Sprintf("Process2: skydive-gateway (:%d)", gwPort)
	gwLog, _ := os.Create(filepath.Join(tempDataDir, "skydive-gateway.log"))
	gwCmd := exec.Command(filepath.Join(goBinDir, "skydive-gateway"))
	gwCmd.Dir = rootDir
	gwCmd.Env = append(os.Environ(),
		"SKYDIVE_ENV_PATH="+envPath,
		"SKYDIVE_JEV_URL="+r.jevURL,
		"SKYDIVE_DATA_DIR="+tempDataDir,
		fmt.Sprintf("SKYDIVE_GATEWAY_ADDR=127.0.0.1:%d", gwPort),
	)
	gwCmd.Stdout = gwLog
	gwCmd.Stderr = gwLog
	if err := gwCmd.Start(); err != nil {
		r.record(gwProcName, false, s2Start, "start failed: "+err.Error())
		return 1
	}
	r.addCleanup(func() {
		stopProcessGracefully(gwCmd)
		if gwLog != nil {
			_ = gwLog.Close()
		}
	})

	gwOK, gwMsg := r.pollUntil(15*time.Second, 250*time.Millisecond, func() (bool, string) {
		code, parsed, raw, err := r.httpJSON(http.MethodGet, r.gwURL+"/status", nil, 2*time.Second)
		if err != nil {
			return false, err.Error()
		}
		if code == 200 && parsed["ok"] == true {
			return true, fmt.Sprintf("visual=%v session=%v", parsed["visual_module_status"], parsed["session_id"])
		}
		return false, fmt.Sprintf("code=%d raw=%s", code, raw)
	})
	r.record(gwProcName, gwOK, s2Start, gwMsg)

	// 3. Process 3: signed SkydiveHost.app
	s3Start := time.Now()
	hostLog, _ := os.Create(filepath.Join(tempDataDir, "skydive-host.log"))
	hostCmd := exec.Command(hostBin)
	hostCmd.Dir = rootDir
	hostCmd.Env = append(os.Environ(),
		fmt.Sprintf("SKYDIVE_ORCHESTRATOR_WS=ws://127.0.0.1:%d/live/v1", gwPort),
		"SKYDIVE_MUTE_ON_BOOT=1",
		"SKYDIVE_VOICE_FEEDBACK=0",
		"SKYDIVE_SOUND_FEEDBACK=0",
	)
	hostCmd.Stdout = hostLog
	hostCmd.Stderr = hostLog
	if err := hostCmd.Start(); err != nil {
		r.record("Process3: SkydiveHost.app", false, s3Start, "start failed: "+err.Error())
		return 1
	}
	r.addCleanup(func() {
		stopProcessGracefully(hostCmd)
		if hostLog != nil {
			_ = hostLog.Close()
		}
	})

	hostOK, hostMsg := r.pollUntil(20*time.Second, 300*time.Millisecond, func() (bool, string) {
		code, parsed, raw, err := r.httpJSON(http.MethodGet, r.gwURL+"/status", nil, 2*time.Second)
		if err != nil {
			return false, err.Error()
		}
		if code == 200 && parsed["host_connected"] == true {
			return true, fmt.Sprintf("host_connected=true voice_engine=%v", parsed["voice_engine"])
		}
		return false, fmt.Sprintf("host_connected=%v raw=%s", parsed["host_connected"], raw)
	})
	r.record("Process3: SkydiveHost.app", hostOK, s3Start, hostMsg)

	// 4. Process 4: skydive-doctor --live-model
	s4Start := time.Now()
	docCmd := exec.Command(filepath.Join(goBinDir, "skydive-doctor"),
		"--live-model",
		"--jev-url", r.jevURL,
		"--orch-url", r.gwURL,
	)
	docCmd.Dir = rootDir
	docCmd.Env = append(os.Environ(), "SKYDIVE_ENV_PATH="+envPath)
	docOut, docErr := docCmd.CombinedOutput()
	docOK := docErr == nil
	docDetail := ""
	if docOK {
		var rep map[string]any
		if err := json.Unmarshal(docOut, &rep); err != nil {
			docOK = false
			docDetail = "invalid JSON: " + err.Error()
		} else {
			orch, _ := rep["orchestrator"].(map[string]any)
			jev, _ := rep["jev_worker"].(map[string]any)
			live, _ := rep["live_model"].(map[string]any)
			liveVisual, _ := rep["live_visual_model"].(map[string]any)
			mcfg, _ := rep["model_config"].(map[string]any)
			blocked, _ := mcfg["blocked_models"].([]any)
			hasQwen3VL := false
			for _, b := range blocked {
				if s, _ := b.(string); s == "qwen3-vl" {
					hasQwen3VL = true
				}
			}
			noRawKey := !reRawSKToken.Match(docOut)
			docOK = orch["ok"] == true &&
				jev["ok"] == true &&
				live["ok"] == true &&
				liveVisual["ok"] == true &&
				mcfg["non_openai_ok"] == true &&
				mcfg["visual_module_status"] == "capability_glasses_pixel_vlm_active" &&
				hasQwen3VL &&
				noRawKey
			docDetail = fmt.Sprintf("live_ok=%v ttft=%vms visual_ok=%v visual_ttft=%vms visual=%v model=%v blocked=%v raw_key_leak=%v",
				live["ok"], live["ttft_ms"], liveVisual["ok"], liveVisual["ttft_ms"], mcfg["visual_module_status"], mcfg["visual_model"], blocked, !noRawKey)
		}
	} else {
		docDetail = fmt.Sprintf("err=%v out=%s", docErr, string(docOut))
	}
	r.record("Process4: skydive-doctor --live-model", docOK, s4Start, docDetail)

	// 5. Process 5: skydive-mcp stdio JSON-RPC 2.0
	s5Start := time.Now()
	mcpOK, mcpDetail := r.runMCPChecks(filepath.Join(goBinDir, "skydive-mcp"))
	r.record("Process5: skydive-mcp (JSON-RPC 2.0)", mcpOK, s5Start, mcpDetail)

	// Reset mode cursorless back to false for normal desktop checks or keep clean state
	_, _, _, _ = r.httpJSON(http.MethodPost, r.gwURL+"/mode", map[string]any{"cursorless": false}, 3*time.Second)

	// 6. Real Desktop App E2E 1: Calculator.app (4 basic + 1 QA + 1 scientific √2)
	s6Start := time.Now()
	calcOK, calcDetail := r.runCalculatorE2E(hostBin)
	r.record("Desktop E2E 1: Calculator (5+1 QA)", calcOK, s6Start, calcDetail)

	// 7. Real Desktop App E2E 2: TextEdit.app 6-turn real document flow
	s7Start := time.Now()
	teOK, teDetail := r.runTextEditE2E(tempDataDir)
	r.record("Desktop E2E 2: TextEdit (6 turns)", teOK, s7Start, teDetail)

	// 8. Security negative verification
	s8Start := time.Now()
	secOK, secDetail := r.runSecurityNegativeChecks()
	r.record("Security Negative Checks", secOK, s8Start, secDetail)

	// 9. Summary table
	fmt.Println("\n==================== VOKIE DIVE v3.5.1 LIVE E2E SUMMARY ====================")
	allPass := true
	for _, res := range r.results {
		if res.Status != "PASS" {
			allPass = false
		}
		fmt.Printf("%-6s | %-36s | %6dms | %s\n", res.Status, res.Name, res.DurationMs, res.Detail)
	}
	fmt.Println("==========================================================================")
	if !allPass {
		return 1
	}
	return 0
}

func (r *runner) runMCPChecks(mcpBin string) (bool, string) {
	cmd := exec.Command(mcpBin)
	cmd.Env = append(os.Environ(), "SKYDIVE_ORCHESTRATOR_HTTP="+r.gwURL)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		return false, err.Error()
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return false, err.Error()
	}
	if err := cmd.Start(); err != nil {
		return false, err.Error()
	}
	defer func() {
		_ = stdin.Close()
		stopProcessGracefully(cmd)
	}()

	reader := bufio.NewReader(stdout)
	sendRPC := func(id int, method string, params any) (map[string]any, error) {
		req := map[string]any{"jsonrpc": "2.0", "id": id, "method": method}
		if params != nil {
			req["params"] = params
		}
		b, _ := json.Marshal(req)
		if _, err := stdin.Write(append(b, '\n')); err != nil {
			return nil, err
		}
		line, err := reader.ReadString('\n')
		if err != nil {
			return nil, err
		}
		var resp map[string]any
		if err := json.Unmarshal([]byte(line), &resp); err != nil {
			return nil, err
		}
		return resp, nil
	}

	initResp, err := sendRPC(1, "initialize", map[string]any{"protocolVersion": "2024-11-05"})
	if err != nil {
		return false, "initialize failed: " + err.Error()
	}
	if initResp["result"] == nil {
		return false, "initialize missing result"
	}

	listResp, err := sendRPC(2, "tools/list", nil)
	if err != nil {
		return false, "tools/list failed: " + err.Error()
	}
	listRes, _ := listResp["result"].(map[string]any)
	tools, _ := listRes["tools"].([]any)
	if len(tools) != 7 {
		return false, fmt.Sprintf("expected 7 tools, got %d", len(tools))
	}

	extractToolText := func(resp map[string]any) (map[string]any, bool) {
		res, _ := resp["result"].(map[string]any)
		if res["isError"] == true {
			return nil, false
		}
		content, _ := res["content"].([]any)
		if len(content) == 0 {
			return nil, false
		}
		item, _ := content[0].(map[string]any)
		txt, _ := item["text"].(string)
		var out map[string]any
		if err := json.Unmarshal([]byte(txt), &out); err != nil {
			return nil, false
		}
		return out, true
	}

	stResp, err := sendRPC(3, "tools/call", map[string]any{"name": "skydive_status", "arguments": map[string]any{}})
	if err != nil {
		return false, "skydive_status failed: " + err.Error()
	}
	stJSON, ok := extractToolText(stResp)
	if !ok || stJSON["host_connected"] != true {
		return false, fmt.Sprintf("skydive_status host_connected!=true: %v", stJSON)
	}

	modeResp, err := sendRPC(4, "tools/call", map[string]any{"name": "skydive_set_mode", "arguments": map[string]any{"cursorless": true}})
	if err != nil {
		return false, "skydive_set_mode failed: " + err.Error()
	}
	modeJSON, ok := extractToolText(modeResp)
	if !ok {
		return false, "skydive_set_mode error"
	}
	working, _ := modeJSON["working"].(map[string]any)
	if working["cursorless"] != true {
		return false, fmt.Sprintf("expected cursorless=true, got %v", working)
	}

	if _, err := sendRPC(5, "tools/call", map[string]any{
		"name":      "skydive_app_notes",
		"arguments": map[string]any{"action": "add", "app": "Calculator", "note": "Prefer AXPress"},
	}); err != nil {
		return false, "app_notes add failed: " + err.Error()
	}
	listNotesResp, err := sendRPC(6, "tools/call", map[string]any{
		"name":      "skydive_app_notes",
		"arguments": map[string]any{"action": "list"},
	})
	if err != nil {
		return false, "app_notes list failed: " + err.Error()
	}
	notesJSON, ok := extractToolText(listNotesResp)
	if !ok {
		return false, "app_notes list decode error"
	}
	notesMap, _ := notesJSON["notes"].(map[string]any)
	if len(notesMap) == 0 {
		return false, "app_notes list empty after add"
	}
	if _, err := sendRPC(7, "tools/call", map[string]any{
		"name":      "skydive_app_notes",
		"arguments": map[string]any{"action": "clear"},
	}); err != nil {
		return false, "app_notes clear failed: " + err.Error()
	}
	return true, "initialize + 7 tools + status(host_connected=true) + set_mode(cursorless=true) + app_notes(add/list/clear)"
}

func normalizeE2ECalcDisplay(s string) string {
	return strings.Map(func(r rune) rune {
		switch r {
		case ' ', '\t', '\r', '\n', ',', '\u200B', '\u200C', '\u200D', '\u200E', '\u200F', '\uFEFF':
			return -1
		default:
			if r >= '\u202A' && r <= '\u202E' {
				return -1
			}
			if r >= '\u2066' && r <= '\u2069' {
				return -1
			}
			return r
		}
	}, s)
}

func extractOCRTexts(raw map[string]any) []string {
	items, _ := raw["ocr_elements"].([]any)
	var out []string
	for _, it := range items {
		m, _ := it.(map[string]any)
		if txt, _ := m["text"].(string); strings.TrimSpace(txt) != "" {
			out = append(out, txt)
		}
	}
	return out
}

func (r *runner) runCalculatorE2E(hostBin string) (bool, string) {
	// Ensure Calculator is open
	_, _, _, _ = r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "打开计算器",
		"source":      "e2e",
	}, 10*time.Second)
	time.Sleep(400 * time.Millisecond)

	dumpCmd := exec.Command(hostBin, "--dump-obs", "--target-app", "Calculator")
	dumpOut, dumpErr := dumpCmd.CombinedOutput()
	var dumpRep map[string]any
	_ = json.Unmarshal(dumpOut, &dumpRep)
	if dumpErr != nil || strings.Contains(string(dumpOut), "No display found") {
		return false, fmt.Sprintf("dump-obs Calculator failed: err=%v out=%s", dumpErr, strings.TrimSpace(string(dumpOut)))
	}
	uiCount, _ := dumpRep["ui_elements_count"].(float64)
	capMode, _ := dumpRep["capture_mode"].(string)
	frontApp, _ := dumpRep["frontmost_app"].(string)
	lowerFront := strings.ToLower(frontApp)
	if !strings.Contains(lowerFront, "calculator") && !strings.Contains(frontApp, "计算器") {
		return false, fmt.Sprintf("dump-obs --target-app Calculator returned wrong frontmost_app=%q", frontApp)
	}
	if int(uiCount) <= 5 {
		return false, fmt.Sprintf("capture_mode=%s ui_elements_count=%d (<=5; OS AX elements unavailable, check screen lock / AX permissions)", capMode, int(uiCount))
	}
	dumpOCR := extractOCRTexts(dumpRep)
	if len(dumpOCR) == 0 {
		return false, fmt.Sprintf("dump-obs Calculator returned empty ocr_elements (capture_mode=%s)", capMode)
	}
	for _, txt := range dumpOCR {
		if strings.ContainsRune(txt, '\u200E') {
			return false, fmt.Sprintf("dump-obs Calculator ocr_elements still contains U+200E: %q", txt)
		}
	}

	cases := []struct {
		instruction string
		expected    string
	}{
		{"在计算器里先点击清除键(AC或C)归零，再依次点击 7、加、8、等于", "15"},
		{"100 - 20", "80"},
		{"100 - 50 - 20", "30"},
		{"计算一千减二百五十加三十五等于几", "785"},
	}

	var verified []string
	var usedModels []string
	for _, tc := range cases {
		code, enqResp, rawEnq, err := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
			"instruction": tc.instruction,
			"source":      "e2e",
		}, 60*time.Second)
		if err != nil || code != 200 {
			return false, fmt.Sprintf("enqueue Calculator %q failed: code=%d err=%v raw=%s", tc.instruction, code, err, rawEnq)
		}
		fmt.Printf("  [Calculator /enqueue %q] %v\n", tc.instruction, enqResp)

		taskObj, _ := enqResp["task"].(map[string]any)
		taskModel, _ := taskObj["model"].(string)
		if strings.Contains(taskModel, "calc-deterministic") {
			return false, fmt.Sprintf("Calculator %q illegally used calc-deterministic crutch: model=%q", tc.instruction, taskModel)
		}
		if !strings.Contains(taskModel, "deepseek-v4.1-flash") &&
			!strings.Contains(taskModel, "qwen4-35b-a3b") &&
			!strings.Contains(taskModel, "Qwen3.8-27B") &&
			!strings.Contains(taskModel, "holo4-27b-nvfp4") {
			return false, fmt.Sprintf("Calculator %q missing real visual model in task.model=%q", tc.instruction, taskModel)
		}
		usedModels = append(usedModels, taskModel)

		time.Sleep(150 * time.Millisecond)
		_, obs, _, err := r.httpJSON(http.MethodGet, r.gwURL+"/observe", nil, 8*time.Second)
		if err != nil {
			return false, "GET /observe failed: " + err.Error()
		}
		ocrTexts := extractOCRTexts(obs)
		matched := false
		for _, txt := range ocrTexts {
			if normalizeE2ECalcDisplay(txt) == tc.expected {
				matched = true
				break
			}
		}
		if !matched {
			return false, fmt.Sprintf("Calculator %q expected ocr_elements==%q, got %v", tc.instruction, tc.expected, ocrTexts)
		}
		verified = append(verified, tc.expected)
	}

	// 5th check: Capability Glasses screen QA + AR annotation reading "785"
	qaInstruction := "看一下当前计算器屏幕上显示的结果数字是多少并标出位置"
	qaCode, qaResp, qaRaw, qaErr := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": qaInstruction,
		"source":      "e2e",
	}, 45*time.Second)
	if qaErr != nil || qaCode != 200 {
		return false, fmt.Sprintf("Calculator screen QA failed: code=%d err=%v raw=%s", qaCode, qaErr, qaRaw)
	}
	fmt.Printf("  [Calculator QA %q] %v\n", qaInstruction, qaResp)
	qaTask, _ := qaResp["task"].(map[string]any)
	qaIntent, _ := qaTask["intent"].(string)
	qaDetail, _ := qaTask["detail"].(string)
	if qaIntent != "screen_guide_or_qa" {
		return false, fmt.Sprintf("Calculator QA expected intent=screen_guide_or_qa, got %q (detail=%q)", qaIntent, qaDetail)
	}
	if !strings.Contains(qaDetail, "785") || !strings.Contains(qaDetail, "annotate:") {
		return false, fmt.Sprintf("Calculator QA expected annotate + 785 in detail, got %q", qaDetail)
	}

	// 6th check: Multi-Step Mode-Switching Scientific Calculation (√2 ≈ 1.414...)
	sciInstruction := "在计算器中计算根号二等于多少"
	sciCode, sciResp, sciRaw, sciErr := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": sciInstruction,
		"source":      "e2e",
	}, 60*time.Second)
	if sciErr != nil || sciCode != 200 {
		return false, fmt.Sprintf("Calculator scientific √2 failed: code=%d err=%v raw=%s", sciCode, sciErr, sciRaw)
	}
	fmt.Printf("  [Calculator Scientific %q] %v\n", sciInstruction, sciResp)
	sciTask, _ := sciResp["task"].(map[string]any)
	sciModel, _ := sciTask["model"].(string)
	if strings.Contains(sciModel, "calc-deterministic") {
		return false, fmt.Sprintf("Calculator scientific √2 illegally used calc-deterministic crutch: model=%q", sciModel)
	}
	if !strings.Contains(sciModel, "deepseek-v4.1-flash") &&
		!strings.Contains(sciModel, "qwen4-35b-a3b") &&
		!strings.Contains(sciModel, "Qwen3.8-27B") &&
		!strings.Contains(sciModel, "holo4-27b-nvfp4") {
		return false, fmt.Sprintf("Calculator scientific √2 missing real visual model in task.model=%q", sciModel)
	}
	usedModels = append(usedModels, sciModel)

	time.Sleep(150 * time.Millisecond)
	_, sciObs, _, sciObsErr := r.httpJSON(http.MethodGet, r.gwURL+"/observe", nil, 8*time.Second)
	if sciObsErr != nil {
		return false, "GET /observe after √2 failed: " + sciObsErr.Error()
	}
	sciOCR := extractOCRTexts(sciObs)
	sciMatched := false
	for _, txt := range sciOCR {
		norm := normalizeE2ECalcDisplay(txt)
		normCommaDot := normalizeE2ECalcDisplay(strings.ReplaceAll(txt, ",", "."))
		if strings.Contains(norm, "1.414") || strings.Contains(normCommaDot, "1.414") {
			sciMatched = true
			break
		}
	}
	if !sciMatched {
		return false, fmt.Sprintf("Calculator scientific √2 expected ocr_elements containing '1.414', got %v", sciOCR)
	}
	verified = append(verified, "1.414")

	// Restore Basic Calculator mode cleanly at the end of runCalculatorE2E
	_, _, _, _ = r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "在计算器按快捷键 Cmd+1 切回基础计算器",
		"source":      "e2e",
	}, 20*time.Second)

	// Verify /traces contains pixel_vlm_step with has_image=true and non-empty observed
	trCode, trResp, trRaw, trErr := r.httpJSON(http.MethodGet, r.gwURL+"/traces", nil, 5*time.Second)
	if trErr != nil || trCode != 200 {
		return false, fmt.Sprintf("GET /traces failed: code=%d err=%v raw=%s", trCode, trErr, trRaw)
	}
	tracesList, _ := trResp["traces"].([]any)
	pixelStepCount := 0
	pixelWithImageCount := 0
	pixelWithObservedCount := 0
	for _, item := range tracesList {
		tr, _ := item.(map[string]any)
		if tr["kind"] == "pixel_vlm_step" {
			pixelStepCount++
			if meta, ok := tr["meta"].(map[string]any); ok {
				if hi, _ := meta["has_image"].(bool); hi {
					pixelWithImageCount++
				}
				if obsStr, _ := meta["observed"].(string); strings.TrimSpace(obsStr) != "" {
					pixelWithObservedCount++
				}
			}
		}
	}
	if pixelStepCount == 0 || pixelWithImageCount == 0 || pixelWithObservedCount == 0 {
		return false, fmt.Sprintf("expected /traces pixel_vlm_step with has_image=true & non-empty observed, got pixel_steps=%d has_image=%d observed=%d", pixelStepCount, pixelWithImageCount, pixelWithObservedCount)
	}

	return true, fmt.Sprintf("capture_mode=%s ui_elements=%d ocr_verified=%v qa=%q pixel_vlm_steps=%d(has_image=%d,observed=%d) models=%v",
		capMode, int(uiCount), verified, clipSnippet(qaDetail, 48), pixelStepCount, pixelWithImageCount, pixelWithObservedCount, usedModels)
}

func (r *runner) runTextEditE2E(tempDataDir string) (bool, string) {
	tempDoc := filepath.Join(tempDataDir, "skydive_e2e_doc.txt")
	if err := os.WriteFile(tempDoc, []byte(""), 0600); err != nil {
		return false, "failed to create temp doc: " + err.Error()
	}
	r.tempDocPath = tempDoc

	// Turn 1: open TextEdit
	code, t1Resp, t1Raw, err := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "帮我打开文本编辑",
		"source":      "e2e",
	}, 20*time.Second)
	if err != nil || code != 200 {
		return false, fmt.Sprintf("Turn 1 failed: code=%d err=%v raw=%s", code, err, t1Raw)
	}
	r.textEditOpened = true
	fmt.Printf("  [TextEdit Turn 1] %v\n", t1Resp["task"])

	// Open dedicated temporary document via standard LaunchServices (zero AppleEvents)
	if err := exec.Command("open", "-a", "TextEdit", tempDoc).Run(); err != nil {
		return false, "open temp TextEdit doc failed: " + err.Error()
	}
	_, _ = r.pollUntil(4*time.Second, 150*time.Millisecond, func() (bool, string) {
		_, sResp, _, sErr := r.httpJSON(http.MethodGet, r.gwURL+"/session", nil, 2*time.Second)
		if sErr != nil {
			return false, sErr.Error()
		}
		sess, _ := sResp["session"].(map[string]any)
		osCtx, _ := sess["last_os_context"].(map[string]any)
		app, _ := osCtx["frontmost_app"].(string)
		editable, _ := osCtx["is_editable"].(bool)
		if (strings.Contains(strings.ToLower(app), "textedit") || strings.Contains(app, "文本编辑")) && editable {
			return true, app
		}
		return false, fmt.Sprintf("app=%q editable=%v", app, editable)
	})

	// Switch to co_writing mode
	_, _, _, _ = r.httpJSON(http.MethodPost, r.gwURL+"/session/mode", map[string]any{"mode": "co_writing"}, 5*time.Second)

	// Turn 2: compose title 《我的生活》
	if _, _, raw, err := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "帮我写一个标题为《我的生活》的文档",
		"source":      "e2e",
	}, 30*time.Second); err != nil {
		return false, fmt.Sprintf("Turn 2 enqueue failed: %v (%s)", err, raw)
	}
	val2, ok2, err2 := r.readTextEditAX()
	if !ok2 {
		return false, "Turn 2 ax_read_value failed: " + err2
	}
	if !strings.Contains(val2, "我的生活") {
		return false, fmt.Sprintf("Turn 2 readback missing '我的生活': %q", val2)
	}

	// Turn 3: dictate append
	if _, _, raw, err := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "嗯那个今年我是第一次尝试自己独立负责一个完整的跨端产品项目感觉收获特别大",
		"source":      "e2e",
	}, 30*time.Second); err != nil {
		return false, fmt.Sprintf("Turn 3 enqueue failed: %v (%s)", err, raw)
	}
	val3, ok3, err3 := r.readTextEditAX()
	if !ok3 {
		return false, "Turn 3 ax_read_value failed: " + err3
	}
	if !strings.Contains(val3, "我的生活") || !strings.Contains(val3, "跨端产品项目") {
		return false, fmt.Sprintf("Turn 3 readback check failed: %q", val3)
	}

	// Turn 4: ambient ignore
	if _, _, raw, err := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "哎呀嗓子有点干我先喝口水啊",
		"source":      "e2e",
	}, 20*time.Second); err != nil {
		return false, fmt.Sprintf("Turn 4 enqueue failed: %v (%s)", err, raw)
	}
	val4, ok4, err4 := r.readTextEditAX()
	if !ok4 || val4 != val3 {
		return false, fmt.Sprintf("Turn 4 should not mutate text: ok=%v err=%s val4=%q", ok4, err4, val4)
	}

	// Turn 5: anchor replace_last
	if _, _, raw, err := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "把刚才那句里面的跨端产品项目改成桌面语音智能体项目",
		"source":      "e2e",
	}, 30*time.Second); err != nil {
		return false, fmt.Sprintf("Turn 5 enqueue failed: %v (%s)", err, raw)
	}
	val5, ok5, err5 := r.readTextEditAX()
	if !ok5 {
		return false, "Turn 5 ax_read_value failed: " + err5
	}
	if !strings.Contains(val5, "桌面语音智能体项目") || strings.Contains(val5, "跨端产品项目") || !strings.Contains(val5, "我的生活") {
		return false, fmt.Sprintf("Turn 5 anchor replace check failed: %q", val5)
	}

	// Turn 6: ax_select_range + rewrite_selection
	selQuery := "今年我是第一次尝试自己独立负责一个完整的桌面语音智能体项目"
	if !strings.Contains(val5, selQuery) {
		selQuery = "桌面语音智能体项目"
	}
	code, selResp, selRaw, err := r.httpJSON(http.MethodPost, r.gwURL+"/debug/ax", map[string]any{
		"action": "ax_select_range",
		"query":  selQuery,
	}, 5*time.Second)
	if err != nil || code != 200 || selResp["ok"] != true {
		return false, fmt.Sprintf("Turn 6 ax_select_range failed: code=%d err=%v raw=%s", code, err, selRaw)
	}
	sessOK, sessMsg := r.pollUntil(4*time.Second, 150*time.Millisecond, func() (bool, string) {
		_, sResp, _, sErr := r.httpJSON(http.MethodGet, r.gwURL+"/session", nil, 2*time.Second)
		if sErr != nil {
			return false, sErr.Error()
		}
		sess, _ := sResp["session"].(map[string]any)
		osCtx, _ := sess["last_os_context"].(map[string]any)
		selText, _ := osCtx["selected_text"].(string)
		if strings.TrimSpace(selText) != "" {
			return true, selText
		}
		return false, "selected_text empty in /session"
	})
	if !sessOK {
		return false, "Turn 6 session selected_text check failed: " + sessMsg
	}

	if _, _, raw, err := r.httpJSON(http.MethodPost, r.gwURL+"/enqueue", map[string]any{
		"instruction": "把这段话改得更正式一些",
		"source":      "e2e",
	}, 35*time.Second); err != nil {
		return false, fmt.Sprintf("Turn 6 enqueue failed: %v (%s)", err, raw)
	}
	val6, ok6, err6 := r.readTextEditAX()
	if !ok6 {
		return false, "Turn 6 ax_read_value failed: " + err6
	}
	if !strings.Contains(val6, "我的生活") || val6 == val5 {
		return false, fmt.Sprintf("Turn 6 rewrite_selection check failed: %q", val6)
	}
	if strings.Contains(val6, "。，") || strings.Contains(val6, "。。") {
		return false, fmt.Sprintf("Turn 6 punctuation dedup failed (double punctuation found): %q", val6)
	}
	return true, fmt.Sprintf("6 turns verified; final_snippet=%q", clipSnippet(val6, 90))
}

func (r *runner) runSecurityNegativeChecks() (bool, string) {
	code403, _, raw403, err := r.httpJSON(http.MethodPost, r.gwURL+"/vlm-config", map[string]any{
		"backend":      "openai",
		"director_url": "https://api.openai.com/v1",
	}, 5*time.Second)
	if err != nil || code403 != http.StatusForbidden {
		return false, fmt.Sprintf("expected HTTP 403 for api.openai.com, got %d (err=%v raw=%s)", code403, err, raw403)
	}

	code400, _, raw400, err := r.httpJSON(http.MethodPost, r.gwURL+"/vlm-config", map[string]any{
		"visual_model": "qwen3-vl",
	}, 5*time.Second)
	if err != nil || code400 != http.StatusBadRequest {
		return false, fmt.Sprintf("expected HTTP 400 for qwen3-vl, got %d (err=%v raw=%s)", code400, err, raw400)
	}

	codeTr, _, rawTr, err := r.httpJSON(http.MethodGet, r.gwURL+"/traces", nil, 5*time.Second)
	if err != nil || codeTr != http.StatusOK {
		return false, fmt.Sprintf("GET /traces failed: code=%d err=%v", codeTr, err)
	}
	if reRawSKToken.MatchString(rawTr) {
		return false, "raw sk- token found in /traces"
	}
	return true, "openai.com->403, qwen3-vl->400, /traces raw_sk_leaks=0 (" + strconv.Itoa(len(rawTr)) + " bytes scanned)"
}

func clipSnippet(s string, maxRunes int) string {
	rs := []rune(strings.ReplaceAll(s, "\n", "\\n"))
	if len(rs) <= maxRunes {
		return string(rs)
	}
	return string(rs[:maxRunes]) + "..."
}
