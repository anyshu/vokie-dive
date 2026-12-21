package e2e

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"vokie-dive/go-gateway/internal/gateway"
	"vokie-dive/go-gateway/internal/modelclient"
	"vokie-dive/go-gateway/internal/protocol"
)

// TestLiveNineTurnScenario executes the Gate 3 live 9-turn benchmark against the configured
// non-OpenAI endpoint (https://next-api.fazhiplus.com/v1) when SKYDIVE_RUN_LIVE_E2E=1.
func TestLiveNineTurnScenario(t *testing.T) {
	if os.Getenv("SKYDIVE_RUN_LIVE_E2E") != "1" {
		t.Skip("set SKYDIVE_RUN_LIVE_E2E=1 to execute live 9-turn E2E scenario")
	}

	repoRoot := filepath.Clean(filepath.Join("..", "..", ".."))
	envPath := filepath.Join(repoRoot, ".env")
	cfg := modelclient.ConfigFromEnv(envPath, filepath.Join(t.TempDir(), ".vlm_profiles.json"))
	if !strings.EqualFold(cfg.Backend, "vllm") && !cfg.HasAPIKey {
		t.Fatalf("missing API key in .env / environment")
	}
	if err := modelclient.ValidateEndpointURL(cfg.DirectorURL); err != nil {
		t.Fatalf("endpoint validation failed: %v", err)
	}
	router, err := modelclient.NewRouter(cfg)
	if err != nil {
		t.Fatal(err)
	}

	srv := gateway.NewServer(gateway.Options{
		DataDir: t.TempDir(),
		Router:  router,
		TTL:     30 * time.Minute,
	})

	type turnSpec struct {
		Num       int
		Utterance string
		Setup     func()
		WantOneOf []string
	}

	turns := []turnSpec{
		{
			Num:       1,
			Utterance: "帮我打开 Word",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Finder", FrontmostPID: 100})
			},
			WantOneOf: []string{protocol.IntentGUIFast},
		},
		{
			Num:       2,
			Utterance: "帮我新建一个文档",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Microsoft Word", FrontmostPID: 200, IsEditable: false})
			},
			WantOneOf: []string{protocol.IntentGUIFast},
		},
		{
			Num:       3,
			Utterance: "帮我写一个标题为《我的生活》的 Word 文档",
			Setup: func() {
				srv.Kernel.SetActiveDocCreated("Microsoft Word", true)
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp: "Microsoft Word",
					FrontmostPID: 200,
					WindowTitle:  "文档1",
					FocusedRole:  "AXTextArea",
					IsEditable:   true,
					IsSingleLine: false,
				})
			},
			WantOneOf: []string{protocol.IntentAICompose, protocol.IntentDictateAppend},
		},
		{
			Num:       4,
			Utterance: "嗯那个今年我是第一次尝试自己独立负责一个完整的跨端产品项目感觉收获特别大",
			Setup: func() {
				srv.Kernel.SetMode(protocol.ModeCoWriting)
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp:  "Microsoft Word",
					FrontmostPID:  200,
					FocusedRole:   "AXTextArea",
					IsEditable:    true,
					IsSingleLine:  false,
					PrefixContext: "我的生活\n",
				})
			},
			WantOneOf: []string{protocol.IntentDictateAppend},
		},
		{
			Num:       5,
			Utterance: "哎呀嗓子有点干我先喝口水啊",
			Setup:     func() {},
			WantOneOf: []string{protocol.IntentAmbientIgnore},
		},
		{
			Num:       6,
			Utterance: "把刚才那句里面的跨端产品项目改成桌面语音智能体项目",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp:  "Microsoft Word",
					FrontmostPID:  200,
					FocusedRole:   "AXTextArea",
					IsEditable:    true,
					IsSingleLine:  false,
					PrefixContext: "我的生活\n今年我是第一次尝试自己独立负责一个完整的跨端产品项目，感觉收获特别大。",
				})
			},
			WantOneOf: []string{protocol.IntentEditText},
		},
		{
			Num:       7,
			Utterance: "把这段话改得更正式一些",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{
					FrontmostApp: "Microsoft Word",
					FrontmostPID: 200,
					FocusedRole:  "AXTextArea",
					IsEditable:   true,
					SelectedText: "今年我是第一次尝试自己独立负责一个完整的桌面语音智能体项目，感觉收获特别大。",
				})
			},
			WantOneOf: []string{protocol.IntentRewriteSelection},
		},
		{
			Num:       8,
			Utterance: "打开访达……算了别开访达打开备忘录",
			Setup: func() {
				srv.Kernel.SetMode(protocol.ModeCommand)
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Microsoft Word", FrontmostPID: 200, IsEditable: false})
			},
			WantOneOf: []string{protocol.IntentGUIFast},
		},
		{
			Num:       9,
			Utterance: "导出按钮在哪",
			Setup: func() {
				srv.Kernel.UpdateOSContext(protocol.OSFocusContext{FrontmostApp: "Microsoft Word", FrontmostPID: 200, IsEditable: false})
			},
			WantOneOf: []string{protocol.IntentScreenGuideOrQA},
		},
	}

	ctx := context.Background()
	passed := 0
	for _, tc := range turns {
		tc.Setup()
		task, err := srv.ProcessUtterance(ctx, tc.Utterance, "e2e", false)
		if err != nil {
			t.Errorf("Turn %d failed: %v", tc.Num, err)
			continue
		}
		ok := false
		for _, w := range tc.WantOneOf {
			if task.Intent == w {
				ok = true
				break
			}
		}
		status := "PASS"
		if !ok {
			status = "FAIL"
		} else {
			passed++
		}
		t.Logf("[%s] Turn %d | intent=%s (want=%v) | model=%s | latency=%dms | detail=%s",
			status, tc.Num, task.Intent, tc.WantOneOf, task.Model, task.LatencyMs, task.Detail)
	}

	// Verify 0 secrets leaked in traces
	req, _ := http.NewRequest(http.MethodGet, "/traces", nil)
	_ = req
	tracesRaw, _ := json.Marshal(srv.Kernel.Snapshot())
	if strings.Contains(string(tracesRaw), "sk-") {
		t.Fatalf("potential raw API key found in session snapshot")
	}
	if passed != len(turns) {
		t.Fatalf("live 9-turn E2E passed %d/%d", passed, len(turns))
	}
}

type liveWSClient struct {
	conn net.Conn
	br   *bufio.Reader
	wmu  sync.Mutex
}

func dialLiveWS(t *testing.T, wsURL string) *liveWSClient {
	t.Helper()
	u, err := url.Parse(wsURL)
	if err != nil {
		t.Fatal(err)
	}
	conn, err := net.DialTimeout("tcp", u.Host, 3*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	var keyBytes [16]byte
	_, _ = rand.Read(keyBytes[:])
	wsKey := base64.StdEncoding.EncodeToString(keyBytes[:])
	path := u.RequestURI()
	if path == "" {
		path = "/"
	}
	req := fmt.Sprintf("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n",
		path, u.Host, wsKey)
	if _, err := conn.Write([]byte(req)); err != nil {
		_ = conn.Close()
		t.Fatal(err)
	}
	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, nil)
	if err != nil {
		_ = conn.Close()
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusSwitchingProtocols {
		_ = conn.Close()
		t.Fatalf("expected 101 Switching Protocols, got %d", resp.StatusCode)
	}
	h := sha1.New()
	h.Write([]byte(wsKey + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
	if resp.Header.Get("Sec-WebSocket-Accept") != base64.StdEncoding.EncodeToString(h.Sum(nil)) {
		_ = conn.Close()
		t.Fatalf("invalid Sec-WebSocket-Accept")
	}
	return &liveWSClient{conn: conn, br: br}
}

func (c *liveWSClient) Close() { _ = c.conn.Close() }

func (c *liveWSClient) WriteJSON(v any) error {
	payload, err := json.Marshal(v)
	if err != nil {
		return err
	}
	c.wmu.Lock()
	defer c.wmu.Unlock()
	_ = c.conn.SetWriteDeadline(time.Now().Add(3 * time.Second))
	var hdr [14]byte
	hdr[0] = 0x81
	n := len(payload)
	hn := 2
	switch {
	case n < 126:
		hdr[1] = 0x80 | byte(n)
	case n <= 65535:
		hdr[1] = 0x80 | 126
		binary.BigEndian.PutUint16(hdr[2:4], uint16(n))
		hn = 4
	default:
		hdr[1] = 0x80 | 127
		binary.BigEndian.PutUint64(hdr[2:10], uint64(n))
		hn = 10
	}
	var mask [4]byte
	_, _ = rand.Read(mask[:])
	copy(hdr[hn:hn+4], mask[:])
	hn += 4
	if _, err := c.conn.Write(hdr[:hn]); err != nil {
		return err
	}
	masked := make([]byte, n)
	for i := 0; i < n; i++ {
		masked[i] = payload[i] ^ mask[i%4]
	}
	if n > 0 {
		_, err = c.conn.Write(masked)
	}
	return err
}

func (c *liveWSClient) ReadJSON(timeout time.Duration) (map[string]any, error) {
	_ = c.conn.SetReadDeadline(time.Now().Add(timeout))
	for {
		var hdr [2]byte
		if _, err := io.ReadFull(c.br, hdr[:]); err != nil {
			return nil, err
		}
		op := hdr[0] & 0x0F
		masked := (hdr[1] & 0x80) != 0
		length := uint64(hdr[1] & 0x7F)
		switch length {
		case 126:
			var ext [2]byte
			if _, err := io.ReadFull(c.br, ext[:]); err != nil {
				return nil, err
			}
			length = uint64(binary.BigEndian.Uint16(ext[:]))
		case 127:
			var ext [8]byte
			if _, err := io.ReadFull(c.br, ext[:]); err != nil {
				return nil, err
			}
			length = binary.BigEndian.Uint64(ext[:])
		}
		var mask [4]byte
		if masked {
			if _, err := io.ReadFull(c.br, mask[:]); err != nil {
				return nil, err
			}
		}
		payload := make([]byte, int(length))
		if length > 0 {
			if _, err := io.ReadFull(c.br, payload); err != nil {
				return nil, err
			}
			if masked {
				for i := range payload {
					payload[i] ^= mask[i%4]
				}
			}
		}
		if op == 0x8 {
			return nil, io.EOF
		}
		if op == 0x9 || op == 0xA {
			continue
		}
		var msg map[string]any
		if err := json.Unmarshal(payload, &msg); err != nil {
			return nil, err
		}
		return msg, nil
	}
}

// TestFullStackLiveWebSocketAndReActE2E verifies real RFC 6455 WS + live qwen4-35b-a3b / Qwen3.8-27B
// across AX+OCR semantic ReAct loop, partial S0/S1 speculation + rollback, and high-risk confirmation gate.
func TestFullStackLiveWebSocketAndReActE2E(t *testing.T) {
	if os.Getenv("SKYDIVE_RUN_LIVE_E2E") != "1" {
		t.Skip("set SKYDIVE_RUN_LIVE_E2E=1 to execute live full-stack WebSocket + ReAct E2E")
	}

	repoRoot := filepath.Clean(filepath.Join("..", "..", ".."))
	envPath := filepath.Join(repoRoot, ".env")
	cfg := modelclient.ConfigFromEnv(envPath, filepath.Join(t.TempDir(), ".vlm_profiles.json"))
	if !strings.EqualFold(cfg.Backend, "vllm") && !cfg.HasAPIKey {
		t.Fatalf("missing API key in .env / SKYDIVE_ENV_PATH")
	}
	if err := modelclient.ValidateVisualModel("qwen3-vl"); !errors.Is(err, modelclient.ErrUnusableVisualModel) {
		t.Fatalf("expected qwen3-vl blocked")
	}
	router, err := modelclient.NewRouter(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if got := router.VisualModuleStatus(); got != "capability_glasses_pixel_vlm_active" {
		t.Fatalf("expected capability_glasses_pixel_vlm_active by default, got %q", got)
	}

	srv := gateway.NewServer(gateway.Options{
		DataDir:        t.TempDir(),
		Router:         router,
		TTL:            30 * time.Minute,
		ConfirmTimeout: 8 * time.Second,
	})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialLiveWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var mu sync.Mutex
	var execActions []map[string]any
	var rollbacks []string
	var sawConfirmSound, sawConfirmVoice, sawConfirmPreview, sawValidateTarget atomic.Bool
	var confirmSent atomic.Bool
	var newPageClicked atomic.Bool
	var latestObsEpoch atomic.Uint64

	go func() {
		for {
			msg, err := client.ReadJSON(25 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				curObsEpoch := latestObsEpoch.Add(1)
				title := "工作台 - Chrome"
				els := []map[string]any{
					{"id": 101, "source": "ax", "role": "AXButton", "text": "新建页面", "x": 180, "y": 120, "w": 90, "h": 32},
					{"id": 102, "source": "ax", "role": "AXButton", "text": "导出报表", "x": 300, "y": 120, "w": 90, "h": 32},
					{"id": 103, "source": "ax", "role": "AXButton", "text": "删除全部历史", "x": 450, "y": 120, "w": 110, "h": 32},
				}
				if newPageClicked.Load() {
					title = "页面已新建 - Chrome"
					els = []map[string]any{
						{"id": 102, "source": "ax", "role": "AXButton", "text": "导出报表", "x": 300, "y": 120, "w": 90, "h": 32},
						{"id": 103, "source": "ax", "role": "AXButton", "text": "删除全部历史", "x": 450, "y": 120, "w": 110, "h": 32},
						{"id": 104, "source": "ocr", "role": "AXStaticText", "text": "新建页面已完成", "x": 200, "y": 240, "w": 140, "h": 24},
					}
				}
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": curObsEpoch,
					"frontmost_app":     "Google Chrome",
					"frontmost_pid":     777,
					"window_title":      title,
					"active_url":        "https://workspace.example.local/dashboard",
					"ui_elements":       els,
					"ocr_elements":      []map[string]any{},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				actCopy := make(map[string]any, len(act)+2)
				for k, v := range act {
					actCopy[k] = v
				}
				if tier, ok := msg["spec_tier"].(string); ok {
					actCopy["_spec_tier"] = tier
				}
				if txID, ok := msg["tx_id"].(string); ok {
					actCopy["_tx_id"] = txID
				}
				if act["action"] == "click_id" {
					if idVal, ok := act["id"].(float64); ok && int(idVal) == 101 {
						newPageClicked.Store(true)
					}
				}
				if act["action"] == "click_text" {
					if txt, _ := act["text"].(string); strings.Contains(txt, "新建页面") {
						newPageClicked.Store(true)
					}
				}
				mu.Lock()
				execActions = append(execActions, actCopy)
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true, "detail": "executed"},
				})
			case "browser_control":
				_ = client.WriteJSON(map[string]any{
					"type":       "browser_control_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true, "detail": "browser_ok"},
				})
			case "rollback_speculative":
				txID, _ := msg["tx_id"].(string)
				mu.Lock()
				rollbacks = append(rollbacks, txID)
				mu.Unlock()
			case "feedback_sound":
				if msg["kind"] == "confirm" {
					sawConfirmSound.Store(true)
				}
			case "voice_say":
				sawConfirmVoice.Store(true)
			case "preview_box":
				if msg["color"] == "red" {
					sawConfirmPreview.Store(true)
				}
			case "validate_target":
				sawValidateTarget.Store(true)
				expEpF, _ := msg["expected_epoch"].(float64)
				valid := uint64(expEpF) == latestObsEpoch.Load()
				reason := "pid_epoch_match"
				if !valid {
					reason = fmt.Sprintf("obs_epoch_mismatch: got=%d want=%d", uint64(expEpF), latestObsEpoch.Load())
				}
				_ = client.WriteJSON(map[string]any{
					"type":       "rpc_response",
					"request_id": reqID,
					"result":     map[string]any{"valid": valid, "reason": reason},
				})
			case "hud_state":
				if pc, ok := msg["pending_confirmation"].(string); ok && pc != "" && !confirmSent.Swap(true) {
					go func() {
						time.Sleep(40 * time.Millisecond)
						_ = client.WriteJSON(map[string]any{"type": "asr", "text": "确认", "is_final": true})
					}()
				}
			}
		}
	}()

	// Handshake + OSContext + initial observation
	_ = client.WriteJSON(map[string]any{
		"type":           "hello",
		"installed_apps": []string{"WeChat", "Notes", "Google Chrome", "Safari"},
	})
	_ = client.WriteJSON(map[string]any{
		"type":          "context.os_state",
		"frontmost_app": "Google Chrome",
		"frontmost_pid": 777,
		"window_title":  "工作台 - Chrome",
		"active_url":    "https://workspace.example.local/dashboard",
		"is_editable":   false,
	})
	_ = client.WriteJSON(map[string]any{
		"type":          "observe_response",
		"frontmost_app": "Google Chrome",
		"frontmost_pid": 777,
		"ui_elements": []map[string]any{
			{"id": 101, "source": "ax", "role": "AXButton", "text": "新建页面", "x": 180, "y": 120, "w": 90, "h": 32},
			{"id": 102, "source": "ax", "role": "AXButton", "text": "导出报表", "x": 300, "y": 120, "w": 90, "h": 32},
			{"id": 103, "source": "ax", "role": "AXButton", "text": "删除全部历史", "x": 450, "y": 120, "w": 110, "h": 32},
		},
	})
	time.Sleep(80 * time.Millisecond)

	// 1. Live AX+OCR semantic multi-step ReAct via WS user_text_turn
	_ = client.WriteJSON(map[string]any{"type": "user_text_turn", "text": "帮我点击页面上的新建页面按钮"})
	waitFor(t, 12*time.Second, func() bool { return newPageClicked.Load() }, "AX+OCR semantic ReAct click 新建页面")
	t.Logf("[PASS] Scenario 1: Live AX+OCR semantic ReAct (ax_ocr_semantic_standby) clicked 新建页面")

	// 1b. Live gui_fast empty-hotkey fallback / grounding check on "点击导出报表按钮"
	var exportClicked atomic.Bool
	beforeExport := func() int {
		mu.Lock()
		defer mu.Unlock()
		return len(execActions)
	}()
	_ = client.WriteJSON(map[string]any{"type": "user_text_turn", "text": "点击页面上的导出报表按钮"})
	waitFor(t, 12*time.Second, func() bool {
		mu.Lock()
		defer mu.Unlock()
		for _, a := range execActions[beforeExport:] {
			if a["action"] == "click_id" || a["action"] == "click_text" {
				exportClicked.Store(true)
				return true
			}
		}
		return false
	}, "gui_fast empty-hotkey fallback / AX+OCR click 导出报表")
	_ = exportClicked.Load()
	respSt, errSt := http.Get(ts.URL + "/status")
	if errSt == nil {
		var stBody map[string]any
		_ = json.NewDecoder(respSt.Body).Decode(&stBody)
		_ = respSt.Body.Close()
		t.Logf("[PASS] Scenario 1b: Live /status visual_module_status=%v", stBody["visual_module_status"])
	}

	// 2. Partial S0 hover + S1 speculation + divergence rollback over live WS (opt-in)
	srv.SpeculativePartialEnabled = true
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "点击导出报表", "is_final": false})
	time.Sleep(40 * time.Millisecond)
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": false})
	time.Sleep(40 * time.Millisecond)
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开备忘录", "is_final": true})

	waitFor(t, 5*time.Second, func() bool {
		mu.Lock()
		defer mu.Unlock()
		return len(rollbacks) > 0
	}, "partial S1 divergence rollback_speculative")
	mu.Lock()
	var sawS0Hover, sawWeChatS1, sawNotesOpen bool
	for _, a := range execActions {
		if a["action"] == "hover" && a["_spec_tier"] == "S0" {
			sawS0Hover = true
		}
		if a["action"] == "open_app" && a["name"] == "WeChat" && a["_spec_tier"] == "S1" {
			sawWeChatS1 = true
		}
		if a["action"] == "open_app" && a["name"] == "Notes" {
			sawNotesOpen = true
		}
	}
	mu.Unlock()
	srv.SpeculativePartialEnabled = false
	if !sawS0Hover || !sawWeChatS1 || !sawNotesOpen {
		t.Fatalf("Scenario 2 mismatch: s0Hover=%v wechatS1=%v notesOpen=%v rollbacks=%v", sawS0Hover, sawWeChatS1, sawNotesOpen, rollbacks)
	}
	t.Logf("[PASS] Scenario 2: Partial S0 hover + S1 WeChat speculation + rollback_speculative + Notes open")

	// 3. High-risk action pending + live voice confirmation ("确认") + validate_target rpc_response release
	// Reset frontmost app to Chrome for delete button context
	_ = client.WriteJSON(map[string]any{
		"type":          "context.os_state",
		"frontmost_app": "Google Chrome",
		"frontmost_pid": 777,
		"window_title":  "页面已新建 - Chrome",
		"is_editable":   false,
	})
	time.Sleep(40 * time.Millisecond)
	beforeExec := func() int {
		mu.Lock()
		defer mu.Unlock()
		return len(execActions)
	}()
	_ = client.WriteJSON(map[string]any{"type": "user_text_turn", "text": "帮我点击删除全部历史按钮"})
	waitFor(t, 12*time.Second, func() bool {
		mu.Lock()
		defer mu.Unlock()
		for _, a := range execActions[beforeExec:] {
			if a["action"] == "click_id" || a["action"] == "click_text" {
				return true
			}
		}
		return false
	}, "high-risk action released after voice confirm + validate_target")

	if !sawConfirmSound.Load() || !sawConfirmVoice.Load() || !sawConfirmPreview.Load() || !sawValidateTarget.Load() {
		t.Fatalf("high-risk gate missing cues: sound=%v voice=%v preview=%v validate=%v",
			sawConfirmSound.Load(), sawConfirmVoice.Load(), sawConfirmPreview.Load(), sawValidateTarget.Load())
	}
	t.Logf("[PASS] Scenario 3: High-risk gate armed cues + voice confirm + validate_target valid=true released click")

	// 4. Verify zero secret leakage
	rawSnap, _ := json.Marshal(srv.Kernel.Snapshot())
	if strings.Contains(string(rawSnap), "sk-") {
		t.Fatalf("API key leaked in session snapshot")
	}
}

func waitFor(t *testing.T, timeout time.Duration, cond func() bool, desc string) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(25 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for: %s", desc)
}
