package gateway

import (
	"bufio"
	"bytes"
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
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"vokie-dive/go-gateway/internal/appnotes"
	"vokie-dive/go-gateway/internal/duplex"
	"vokie-dive/go-gateway/internal/fastpath"
	"vokie-dive/go-gateway/internal/guard"
	"vokie-dive/go-gateway/internal/modelclient"
	"vokie-dive/go-gateway/internal/protocol"
	"vokie-dive/go-gateway/internal/redact"
	"vokie-dive/go-gateway/internal/session"
)

func TestRedactTokensAndSpokenPasswords(t *testing.T) {
	cases := []struct {
		raw    string
		secret string
	}{
		{"Authorization: Bearer abcDEF1234567890", "abcDEF1234567890"},
		{"authorization: Basic dXNlcjpwYXNzMTIz", "dXNlcjpwYXNzMTIz"},
		{"https://user:my_proxy_pass@proxy.local:8080/v1", "my_proxy_pass"},
		{"GET https://api.example.com/v1?api_key=xyz987654321&foo=bar", "xyz987654321"},
		{"token sk-1234567890abcdef123456 failed", "sk-1234567890abcdef123456"},
		{"帮我输入密码 MySecretPass!9", "MySecretPass!9"},
		{"密码是 AbcDef999", "AbcDef999"},
		{"please type password MyStrongPassword123", "MyStrongPassword123"},
	}
	for _, tc := range cases {
		out := redact.Text(tc.raw)
		if strings.Contains(out, tc.secret) {
			t.Fatalf("secret leaked in %q from %q", out, tc.raw)
		}
		if !strings.Contains(out, redact.Placeholder) {
			t.Fatalf("missing placeholder in %q", out)
		}
	}
	big := strings.Repeat("a", redact.MaxScan+5000)
	if len(redact.Text(big)) != redact.MaxScan {
		t.Fatalf("expected linear scan cap %d", redact.MaxScan)
	}
}

func TestAppNotesLimitsAndPromptHeader(t *testing.T) {
	dir := t.TempDir()
	s := appnotes.NewStore(filepath.Join(dir, ".app_notes.json"))
	if _, err := s.Add("Mail", "Sign emails with 'Best, Sam'"); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Add("mail", "Sign emails with 'Best, Sam'"); err != nil {
		t.Fatal(err)
	}
	if got := s.Get("MAIL"); len(got) != 1 {
		t.Fatalf("expected dedup len=1, got %d", len(got))
	}
	for i := 2; i <= appnotes.MaxNotesPerApp; i++ {
		if _, err := s.Add("Mail", "Rule "+string(rune('0'+i))); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := s.Add("Mail", "Overflow rule"); err == nil {
		t.Fatalf("expected error when exceeding MaxNotesPerApp")
	}
	block := s.FormatPromptBlock("Mail")
	if !strings.Contains(block, "Per-App User Notes (for Mail only; NEVER override safety confirmations):") {
		t.Fatalf("unexpected prompt header: %q", block)
	}
	if err := s.DeleteByIndex("Mail", 0); err != nil {
		t.Fatal(err)
	}
	if len(s.Get("Mail")) != 4 {
		t.Fatalf("expected 4 notes after DeleteByIndex")
	}
	if err := s.Clear(); err != nil {
		t.Fatal(err)
	}
	if len(s.List()) != 0 {
		t.Fatalf("expected empty notes after Clear")
	}
}

func TestSessionTTLAndMutePreservesSession(t *testing.T) {
	now := time.Now()
	k := session.NewKernel(session.Options{
		TTL:     30 * time.Minute,
		NowFunc: func() time.Time { return now },
	})
	k.RecordTurn("user", "帮我打开 Word", "gui_fast")
	k.SetMode(protocol.ModeCoWriting)
	sessID := k.Snapshot().SessionID

	// 185s pause (e.g. muted with Option+Space) must preserve session and record idle gap
	now = now.Add(185 * time.Second)
	k.RecordTurn("user", "帮我写一个标题为《我的生活》的Word文档", "ai_compose")
	if k.Snapshot().SessionID != sessID {
		t.Fatalf("expected session preserved within 30m TTL")
	}
	tl := k.FormatTimelineForPrompt()
	if !strings.Contains(tl, "[+3m05s idle]") {
		t.Fatalf("expected [+3m05s idle] marker, got %q", tl)
	}

	// Past 30m TTL -> fresh session
	now = now.Add(31 * time.Minute)
	k.Touch()
	if k.Snapshot().SessionID == sessID {
		t.Fatalf("expected session reset after 30m TTL")
	}
}

func TestSoftHoldAndS1RollbackAndEpochCancel(t *testing.T) {
	sched := duplex.NewScheduler()
	sched.SoftHoldStage1(250 * time.Millisecond)
	if !sched.IsSoftHeld() {
		t.Fatalf("expected soft hold active")
	}
	if d := sched.EvaluateStage2("嗯", true); d != duplex.HoldReleaseContinue {
		t.Fatalf("expected HoldReleaseContinue for ambient, got %s", d)
	}
	if d := sched.EvaluateStage2("算了别开访达打开备忘录", true); d != duplex.HoldRollbackS1 {
		t.Fatalf("expected HoldRollbackS1, got %s", d)
	}

	// Record S1 entry and pop for rollback
	sched.RecordSpeculative(duplex.SpeculativeJournalEntry{
		TxID:      "tx_1",
		Tier:      duplex.TierS1,
		Action:    "open_app",
		TargetApp: "Finder",
	})
	entry, ok := sched.PopLatestRollbackable()
	if !ok || entry.TxID != "tx_1" {
		t.Fatalf("expected tx_1 popped for rollback")
	}

	// Epoch bump cancels context in <1ms
	k := session.NewKernel(session.Options{})
	ctx, _ := k.BeginEpochContext()
	start := time.Now()
	k.BumpEpoch("barge_in")
	select {
	case <-ctx.Done():
		if time.Since(start) > 10*time.Millisecond {
			t.Fatalf("epoch cancel took too long: %v", time.Since(start))
		}
	case <-time.After(100 * time.Millisecond):
		t.Fatalf("epoch context was not cancelled")
	}
}

func TestModeAwareEndpointingAndEchoSuppression(t *testing.T) {
	// Long verb-less prose MUST pass in co_writing or editable focus, filtered in command mode
	prose := "今年我是第一次尝试自己独立负责一个完整的跨端产品项目感觉收获特别大"
	if duplex.ShouldProcessUtterance(prose, protocol.ModeCommand, false) {
		t.Fatalf("expected verb-less long chatter filtered in command mode")
	}
	if !duplex.ShouldProcessUtterance(prose, protocol.ModeCoWriting, false) {
		t.Fatalf("expected prose accepted in co_writing mode")
	}
	if !duplex.ShouldProcessUtterance(prose, protocol.ModeCommand, true) {
		t.Fatalf("expected prose accepted when isEditable=true")
	}

	// TTS echo filter suppresses overlapping non-owner text but allows "停"
	sched := duplex.NewScheduler()
	sched.SetTTSState(true, "好的我已经帮你打开备忘录了")
	if !sched.ShouldSuppressEcho("好的我已经帮你打开备忘录", false) {
		t.Fatalf("expected TTS echo suppressed")
	}
	if sched.ShouldSuppressEcho("停", false) {
		t.Fatalf("expected barge-in stop allowed during TTS")
	}
}

func TestOpenAIOfficialBanDualLayer(t *testing.T) {
	if err := modelclient.ValidateEndpointURL("https://api.openai.com/v1"); !errors.Is(err, modelclient.ErrOpenAIOfficialBlocked) {
		t.Fatalf("expected api.openai.com blocked, got %v", err)
	}
	if err := modelclient.ValidateEndpointURL("https://openai.com/v1"); !errors.Is(err, modelclient.ErrOpenAIOfficialBlocked) {
		t.Fatalf("expected openai.com blocked, got %v", err)
	}
	if err := modelclient.ValidateEndpointURL("https://next-api.fazhiplus.com/v1"); err != nil {
		t.Fatalf("expected non-OpenAI gateway allowed, got %v", err)
	}
	// HTTP handler /vlm-config must reject api.openai.com with 403
	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:     "openai",
		DirectorURL: "https://next-api.fazhiplus.com/v1",
		APIKey:      "dummy-non-openai-key",
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
	body := `{"url":"https://api.openai.com/v1","director_model":"gpt-4o"}`
	req := httptest.NewRequest(http.MethodPost, "/vlm-config", strings.NewReader(body))
	w := httptest.NewRecorder()
	srv.Handler().ServeHTTP(w, req)
	if w.Code != http.StatusForbidden {
		t.Fatalf("expected 403 on api.openai.com, got %d (%s)", w.Code, w.Body.String())
	}
}

func TestDirectorHAFailoverAndCaseNormalization(t *testing.T) {
	if got := modelclient.NormalizeModelID("qwen3.8-27b"); got != "Qwen3.8-27B" {
		t.Fatalf("expected Qwen3.8-27B, got %q", got)
	}
	var calls atomic.Int32
	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var req struct {
			Model string `json:"model"`
		}
		_ = json.NewDecoder(r.Body).Decode(&req)
		calls.Add(1)
		if req.Model == "qwen4-35b-a3b" {
			http.Error(w, `{"error":"primary overloaded"}`, http.StatusServiceUnavailable)
			return
		}
		if req.Model != "Qwen3.8-27B" {
			http.Error(w, "unexpected model "+req.Model, http.StatusBadRequest)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = w.Write([]byte("data: {\"choices\":[{\"delta\":{\"content\":\"{\\\"intent\\\":\\\"dictate_append\\\",\\\"target_text\\\":\\\"你好世界\\\",\\\"write_mode\\\":\\\"append\\\",\\\"next_mode\\\":\\\"co_writing\\\",\\\"goal\\\":\\\"\\\",\\\"hotkey\\\":[],\\\"compose_delegate\\\":false}\"}}]}\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockLLM.URL,
		ComposerModel: "qwen3.8-27b", // intentionally lowercase to verify normalization
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}
	dec, err := router.RouteDirector(context.Background(), modelclient.DirectorRequest{
		Utterance:   "你好世界",
		SessionMode: protocol.ModeCoWriting,
	})
	if err != nil {
		t.Fatalf("expected failover success, got %v", err)
	}
	if dec.SourceModel != "Qwen3.8-27B" || dec.Intent != protocol.IntentDictateAppend {
		t.Fatalf("unexpected failover decision: %+v", dec)
	}
	if calls.Load() != 2 {
		t.Fatalf("expected 2 calls (primary + failover), got %d", calls.Load())
	}
}

func TestGuardsAndFastpathAndIncrementalJSON(t *testing.T) {
	// TRAP-1: dictation channel forces allow_secure=false
	if guard.SanitizeAllowSecure("dictate_append", "append", "第三节：输入密码策略", true) {
		t.Fatalf("dictation must never unlock secure fields")
	}
	if !guard.SanitizeAllowSecure("gui_grounding_needed", "replace_field", "帮我输入密码登录", true) {
		t.Fatalf("explicit login imperative should allow secure field")
	}
	// Nested result.valid parser
	valid, reason := guard.ParseValidateTargetResult(map[string]any{
		"type":   "rpc_response",
		"result": map[string]any{"valid": false, "reason": "pid_changed"},
	})
	if valid || reason != "pid_changed" {
		t.Fatalf("unexpected validate_target parse: %v %q", valid, reason)
	}
	// Popup aborts micro-batch even with 1 tile
	g := guard.New()
	if abort, _ := g.ShouldAbortMicroBatch(1, true); !abort {
		t.Fatalf("expected popup event to abort micro-batch")
	}
	// SkillCache excludes secure_input and dry_run
	fp := fastpath.NewEngine()
	if fp.SaveSkill("Chrome", "login", map[string]any{"action": "type_text"}, true, false) {
		t.Fatalf("secure skill must not be cached")
	}
	if fp.SaveSkill("Chrome", "click", map[string]any{"action": "click"}, false, true) {
		t.Fatalf("dry_run skill must not be cached")
	}
	// IncrementalActionExtractor
	ext := &modelclient.IncrementalActionExtractor{}
	if len(ext.Feed(`{"action":"cli`)) != 0 {
		t.Fatalf("partial JSON should not emit yet")
	}
	acts := ext.Feed(`ck","x":500,"y":300}`)
	if len(acts) != 1 || acts[0]["action"] != "click" {
		t.Fatalf("expected 1 click action, got %v", acts)
	}
}

func TestRESTCompatibilityEndpoints(t *testing.T) {
	srv := NewServer(Options{DataDir: t.TempDir()})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	for _, path := range []string{"/status", "/metrics", "/traces", "/skills", "/app-notes", "/session", "/preferences", "/settings"} {
		resp, err := http.Get(ts.URL + path)
		if err != nil {
			t.Fatalf("GET %s failed: %v", path, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s returned %d", path, resp.StatusCode)
		}
	}

	// Verify spoken password scrubbed from traces
	srv.RecordTrace("asr_final", "输入密码 UltraSecret99", nil)
	resp, _ := http.Get(ts.URL + "/traces")
	var buf bytes.Buffer
	_, _ = buf.ReadFrom(resp.Body)
	_ = resp.Body.Close()
	if strings.Contains(buf.String(), "UltraSecret99") {
		t.Fatalf("spoken password leaked in /traces: %s", buf.String())
	}
}

// --- Minimal stdlib RFC 6455 WebSocket test client (zero external dependencies) ---

type testWSClient struct {
	conn net.Conn
	br   *bufio.Reader
	wmu  sync.Mutex
}

func dialTestWS(t *testing.T, wsURL string) *testWSClient {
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
	expectedAccept := base64.StdEncoding.EncodeToString(h.Sum(nil))
	if resp.Header.Get("Sec-WebSocket-Accept") != expectedAccept {
		_ = conn.Close()
		t.Fatalf("invalid Sec-WebSocket-Accept")
	}
	return &testWSClient{conn: conn, br: br}
}

func (c *testWSClient) Close() {
	_ = c.conn.Close()
}

func (c *testWSClient) WriteJSON(v any) error {
	payload, err := json.Marshal(v)
	if err != nil {
		return err
	}
	c.wmu.Lock()
	defer c.wmu.Unlock()
	_ = c.conn.SetWriteDeadline(time.Now().Add(3 * time.Second))
	var hdr [14]byte
	hdr[0] = 0x81 // FIN + Text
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

func (c *testWSClient) ReadJSON(timeout time.Duration) (map[string]any, error) {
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

func boolPtr(b bool) *bool { return &b }

func TestQwen3VLQuarantineAndPluggableVisualSlot(t *testing.T) {
	// 1. ValidateVisualModel rejects case-insensitive *qwen3-vl* including org prefixes (L1)
	for _, bad := range []string{"qwen3-vl", "Qwen3-VL-Plus", "QWEN3-VL-72B-Instruct", "Qwen/Qwen3-VL-72B", "ft:qwen3-vl-8b"} {
		if err := modelclient.ValidateVisualModel(bad); !errors.Is(err, modelclient.ErrUnusableVisualModel) {
			t.Fatalf("expected ErrUnusableVisualModel for %q, got %v", bad, err)
		}
	}
	if err := modelclient.ValidateVisualModel("holo4-27b-nvfp4"); err != nil {
		t.Fatalf("expected holo4-27b-nvfp4 allowed, got %v", err)
	}
	if err := modelclient.ValidateVisualModel(""); err != nil {
		t.Fatalf("expected empty model allowed, got %v", err)
	}

	// 2. NewRouter & SaveProfile reject qwen3-vl
	if _, err := modelclient.NewRouter(modelclient.Config{
		DirectorURL: "https://next-api.fazhiplus.com/v1",
		VisualModel: "qwen3-vl",
	}); !errors.Is(err, modelclient.ErrUnusableVisualModel) {
		t.Fatalf("expected NewRouter to reject qwen3-vl, got %v", err)
	}

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:      "openai",
		DirectorURL:  "https://next-api.fazhiplus.com/v1",
		APIKey:       "dummy-key",
		ProfilesPath: filepath.Join(t.TempDir(), ".vlm_profiles.json"),
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := router.SaveProfile(modelclient.Profile{
		Name:  "broken-vl",
		URL:   "https://next-api.fazhiplus.com/v1",
		Model: "Qwen3-VL-Plus",
	}); !errors.Is(err, modelclient.ErrUnusableVisualModel) {
		t.Fatalf("expected SaveProfile to reject Qwen3-VL-Plus, got %v", err)
	}

	// 3. Default Capability Glasses active status (deepseek-v4.1-flash) without explicit visual_url
	if !router.VisualReady() {
		t.Fatalf("expected VisualReady()=true by default (Capability Glasses)")
	}
	if gotModel := router.GetConfig().VisualModel; gotModel != "deepseek-v4.1-flash" {
		t.Fatalf("expected default VisualModel=deepseek-v4.1-flash, got %q", gotModel)
	}
	if got := router.VisualModuleStatus(); got != "capability_glasses_pixel_vlm_active" {
		t.Fatalf("expected capability_glasses_pixel_vlm_active, got %q", got)
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})

	// Check GET /status & GET /vlm-config
	w := httptest.NewRecorder()
	srv.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/status", nil))
	var st map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &st)
	if st["visual_module_status"] != "capability_glasses_pixel_vlm_active" || st["visual_enabled"] != "auto" {
		t.Fatalf("unexpected /status visual fields: %v", st)
	}

	// POST /vlm-config rejects qwen3-vl*
	w = httptest.NewRecorder()
	srv.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/vlm-config", strings.NewReader(`{"visual_model":"Qwen3-VL-Plus"}`)))
	if w.Code != http.StatusBadRequest && w.Code != http.StatusForbidden {
		t.Fatalf("expected 400/403 rejecting Qwen3-VL-Plus, got %d (%s)", w.Code, w.Body.String())
	}

	// POST /vlm-config with explicit independent visual_url switches to external_pixel_vlm_ready
	w = httptest.NewRecorder()
	srv.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/vlm-config", strings.NewReader(`{"visual_url":"http://127.0.0.1:9009/v1","visual_model":"holo4-27b-nvfp4"}`)))
	if w.Code != http.StatusOK {
		t.Fatalf("expected 200 updating external visual_url, got %d (%s)", w.Code, w.Body.String())
	}
	if !router.VisualReady() || router.VisualModuleStatus() != "external_pixel_vlm_ready" {
		t.Fatalf("expected external_pixel_vlm_ready after explicit visual_url, got ready=%v status=%s", router.VisualReady(), router.VisualModuleStatus())
	}

	// POST /vlm-config with visual_enabled="disabled" returns to standby
	w = httptest.NewRecorder()
	srv.Handler().ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/vlm-config", strings.NewReader(`{"visual_enabled":"disabled"}`)))
	if w.Code != http.StatusOK || router.VisualReady() || router.VisualModuleStatus() != "ax_ocr_semantic_standby" {
		t.Fatalf("expected standby when disabled, code=%d ready=%v status=%s", w.Code, router.VisualReady(), router.VisualModuleStatus())
	}

	// M1: Setting visual_url equal to director_url resets VisualExplicitURL=false and restores capability_glasses_pixel_vlm_active under auto; changing director_url refreshes VisualURL when !VisualExplicitURL
	if err := router.UpdateConfig(modelclient.Config{
		VisualEnabled: "auto",
		VisualURL:     "https://next-api.fazhiplus.com/v1",
	}); err != nil {
		t.Fatal(err)
	}
	cfgM1 := router.GetConfig()
	if cfgM1.VisualExplicitURL || !router.VisualReady() || router.VisualModuleStatus() != "capability_glasses_pixel_vlm_active" {
		t.Fatalf("expected VisualExplicitURL reset & capability_glasses_pixel_vlm_active when matching director_url, got %+v", cfgM1)
	}
	if err := router.UpdateConfig(modelclient.Config{
		DirectorURL: "https://alt-gateway.example.local/v1",
	}); err != nil {
		t.Fatal(err)
	}
	cfgM1b := router.GetConfig()
	if cfgM1b.VisualURL != "https://alt-gateway.example.local/v1" || cfgM1b.VisualExplicitURL || router.VisualModuleStatus() != "capability_glasses_pixel_vlm_active" {
		t.Fatalf("expected VisualURL synced to DirectorURL when !VisualExplicitURL, got %+v", cfgM1b)
	}
}

func TestMultiStepGUILoopReActRepeatBreakerAndDryRun(t *testing.T) {
	var stepSeq atomic.Int32
	var mode atomic.Value
	mode.Store("three_step")

	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		var out string
		switch mode.Load().(string) {
		case "three_step":
			switch stepSeq.Add(1) {
			case 1:
				out = `{"action":"click_id","id":12,"high_risk":false}`
			case 2:
				out = `{"action":"browser_control","op":"set_url","url":"https://example.com/docs","high_risk":false}`
			default:
				out = `{"action":"done","summary":"opened_target_page"}`
			}
		case "repeat":
			out = `{"action":"click_id","id":99,"high_risk":false}`
		case "dry_run":
			out = `{"action":"click_id","id":12,"high_risk":false}`
		}
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockLLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
	srv.SpeculativePartialEnabled = true
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	wsURL := "ws" + strings.TrimPrefix(ts.URL, "http") + "/live/v1"
	client := dialTestWS(t, wsURL)
	defer client.Close()

	var mu sync.Mutex
	var actions []string
	var previews []string
	doneCh := make(chan struct{})
	go func() {
		defer close(doneCh)
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":          "observe_response",
					"request_id":    reqID,
					"frontmost_app": "Google Chrome",
					"frontmost_pid": 555,
					"ui_elements": []map[string]any{
						{"id": 12, "source": "ax", "role": "AXButton", "text": "打开文档", "x": 100, "y": 200, "w": 80, "h": 30},
					},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				actName, _ := act["action"].(string)
				mu.Lock()
				actions = append(actions, actName)
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true, "detail": "ok"},
				})
			case "browser_control":
				op, _ := msg["op"].(string)
				mu.Lock()
				actions = append(actions, "browser_control:"+op)
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":       "browser_control_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true, "detail": "navigated"},
				})
			case "preview_box":
				color, _ := msg["color"].(string)
				mu.Lock()
				previews = append(previews, color)
				mu.Unlock()
			}
		}
	}()

	// Wait briefly for WS host connection registration
	deadline := time.Now().Add(time.Second)
	for !srv.hasHostConn() && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}

	// Subtest 1: 3-step ReAct loop
	detail, _, _, err := srv.runMultiStepGUILoop(context.Background(), 1, "打开目标网页", false, 8)
	if err != nil {
		t.Fatalf("3-step ReAct failed: %v", err)
	}
	if detail != "opened_target_page" {
		t.Fatalf("expected opened_target_page, got %q", detail)
	}
	mu.Lock()
	gotActs := append([]string(nil), actions...)
	actions = nil
	mu.Unlock()
	if len(gotActs) != 2 || gotActs[0] != "click_id" || gotActs[1] != "browser_control:set_url" {
		t.Fatalf("unexpected 3-step sequence: %v", gotActs)
	}
	if _, cached := srv.Fastpath.LookupSkill("Google Chrome", "打开目标网页"); cached {
		t.Fatalf("multi-step task must not be cached as single-step SkillCache")
	}

	// Subtest 2: repeat_breaker trips on 3rd identical action
	mode.Store("repeat")
	detail, _, _, err = srv.runMultiStepGUILoop(context.Background(), 1, "重复测试", false, 8)
	if err != nil || !strings.HasPrefix(detail, "repeat_breaker_tripped:") {
		t.Fatalf("expected repeat_breaker_tripped, got detail=%q err=%v", detail, err)
	}
	mu.Lock()
	repeatActs := len(actions)
	actions = nil
	mu.Unlock()
	if repeatActs != 2 {
		t.Fatalf("expected only 2 executions before 3rd tripped breaker, got %d", repeatActs)
	}

	// Subtest 3: Dry-Run converts mutating action to preview_box/annotate without clicking
	mode.Store("dry_run")
	srv.Kernel.SetToggles(nil, boolPtr(true), nil, "")
	detail, _, _, err = srv.runMultiStepGUILoop(context.Background(), 1, "预览点击", false, 8)
	if err != nil || !strings.HasPrefix(detail, "dry_run_preview(") {
		t.Fatalf("expected dry_run_preview, got detail=%q err=%v", detail, err)
	}
	mu.Lock()
	dryActs := append([]string(nil), actions...)
	dryPrev := append([]string(nil), previews...)
	mu.Unlock()
	for _, a := range dryActs {
		if a == "click_id" {
			t.Fatalf("dry_run must NEVER dispatch click_id, got %v", dryActs)
		}
	}
	if len(dryPrev) == 0 {
		t.Fatalf("expected preview_box in dry_run")
	}
	client.Close()
	<-doneCh
}

func TestIntentGUIFastEmptyHotkeyFallback(t *testing.T) {
	var directorPayload atomic.Value
	directorPayload.Store(`{"intent":"gui_fast","goal":"打开备忘录","hotkey":[],"next_mode":"command"}`)

	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		msgs, _ := body["messages"].([]any)
		sysPrompt := ""
		if len(msgs) > 0 {
			if m0, ok := msgs[0].(map[string]any); ok {
				sysPrompt, _ = m0["content"].(string)
			}
		}
		out := directorPayload.Load().(string)
		if strings.Contains(sysPrompt, "Semantic Grounder") {
			userMsg := ""
			if len(msgs) > 1 {
				if m1, ok := msgs[len(msgs)-1].(map[string]any); ok {
					userMsg, _ = m1["content"].(string)
				}
			}
			// Alternate click_id then done
			if strings.Contains(userMsg, "action=click_id") {
				out = `{"action":"done","summary":"clicked_submit"}`
			} else {
				out = `{"action":"click_id","id":7}`
			}
		}
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, _ := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockLLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
	srv.SpeculativePartialEnabled = true
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	wsURL := "ws" + strings.TrimPrefix(ts.URL, "http") + "/live/v1"
	client := dialTestWS(t, wsURL)
	defer client.Close()

	var mu sync.Mutex
	var executed []map[string]any
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":          "observe_response",
					"request_id":    reqID,
					"frontmost_app": "Safari",
					"ui_elements": []map[string]any{
						{"id": 7, "role": "AXButton", "text": "提交表单", "x": 300, "y": 400, "w": 80, "h": 32},
					},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				mu.Lock()
				executed = append(executed, act)
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Case 1: gui_fast empty hotkey falls back to Fastpath ("打开备忘录" -> Notes)
	task1, err := srv.ProcessUtterance(context.Background(), "请帮我切换到笔记软件", "test", true)
	if err != nil || !strings.Contains(task1.Detail, "gui_fast->fastpath") {
		t.Fatalf("expected gui_fast->fastpath, got detail=%q err=%v", task1.Detail, err)
	}
	mu.Lock()
	if len(executed) != 1 || executed[0]["action"] != "open_app" || executed[0]["name"] != "Notes" {
		t.Fatalf("expected open_app Notes, got %v", executed)
	}
	executed = nil
	mu.Unlock()

	// Case 2: gui_fast empty hotkey falls back to runMultiStepGUILoop
	directorPayload.Store(`{"intent":"gui_fast","goal":"点击提交表单","hotkey":[],"next_mode":"command"}`)
	task2, err := srv.ProcessUtterance(context.Background(), "帮我点那个表单按钮", "test", true)
	if err != nil || !strings.Contains(task2.Detail, "gui_fast->react: clicked_submit") {
		t.Fatalf("expected gui_fast->react: clicked_submit, got detail=%q err=%v", task2.Detail, err)
	}
	mu.Lock()
	if len(executed) != 1 || executed[0]["action"] != "click_id" {
		t.Fatalf("expected click_id via ReAct fallback, got %v", executed)
	}
	mu.Unlock()
}

func TestHighRiskConfirmationGate(t *testing.T) {
	// 1. Unit check ClassifyHighRiskAction (including non-false-positive export button)
	if hr, _ := guard.ClassifyHighRiskAction(
		map[string]any{"action": "click_id", "id": 3},
		[]protocol.UIElement{{ID: 3, Text: "导出"}},
		"点击打开导出按钮",
	); hr {
		t.Fatalf("harmless export button must NOT be flagged high-risk")
	}
	if hr, _ := guard.ClassifyHighRiskAction(
		map[string]any{"action": "hotkey", "keys": []string{"cmd", "q"}},
		nil,
		"退出应用",
	); !hr {
		t.Fatalf("Cmd+Q must be flagged high-risk")
	}
	if hr, _ := guard.ClassifyHighRiskAction(
		map[string]any{"action": "click_id", "id": 9},
		[]protocol.UIElement{{ID: 9, Text: "删除项目"}},
		"确认清理",
	); !hr {
		t.Fatalf("delete button must be flagged high-risk")
	}

	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		msgs, _ := body["messages"].([]any)
		userMsg := ""
		if len(msgs) > 1 {
			if m1, ok := msgs[len(msgs)-1].(map[string]any); ok {
				userMsg, _ = m1["content"].(string)
			}
		}
		out := `{"action":"click_id","id":9,"high_risk":true,"risk_reason":"删除重要文件"}`
		if strings.Contains(userMsg, "action=click_id") {
			out = `{"action":"done","summary":"deleted_confirmed"}`
		}
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, _ := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockLLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})

	runCase := func(name string, confirmTimeout time.Duration, validTarget bool, actionReply string) (string, int, uint64) {
		t.Helper()
		srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: confirmTimeout})
		ts := httptest.NewServer(srv.Handler())
		defer ts.Close()

		client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
		defer client.Close()

		var clickCount atomic.Int32
		var sawConfirmCue atomic.Bool
		var gotValidateEpoch atomic.Uint64
		const obsEpoch uint64 = 42
		go func() {
			for {
				msg, err := client.ReadJSON(2 * time.Second)
				if err != nil {
					return
				}
				typ, _ := msg["type"].(string)
				reqID, _ := msg["request_id"].(string)
				switch typ {
				case "observe_request":
					_ = client.WriteJSON(map[string]any{
						"type":              "observe_response",
						"request_id":        reqID,
						"observation_epoch": obsEpoch,
						"frontmost_app":     "Notes",
						"frontmost_pid":     888,
						"ui_elements": []map[string]any{
							{"id": 9, "role": "AXButton", "text": "删除项目", "x": 200, "y": 200, "w": 80, "h": 30},
						},
					})
				case "hud_state":
					if pc, ok := msg["pending_confirmation"].(string); ok && pc != "" && !sawConfirmCue.Swap(true) {
						if actionReply != "" {
							go func() {
								time.Sleep(15 * time.Millisecond)
								_ = client.WriteJSON(map[string]any{"type": "asr", "text": actionReply, "is_final": true})
							}()
						}
					}
				case "validate_target":
					if epF, ok := msg["expected_epoch"].(float64); ok {
						gotValidateEpoch.Store(uint64(epF))
					}
					_ = client.WriteJSON(map[string]any{
						"type":       "rpc_response",
						"request_id": reqID,
						"result":     map[string]any{"valid": validTarget, "reason": "test_check"},
					})
				case "execute_action":
					clickCount.Add(1)
					_ = client.WriteJSON(map[string]any{
						"type":       "execute_result",
						"request_id": reqID,
						"result":     map[string]any{"ok": true},
					})
				}
			}
		}()
		for !srv.hasHostConn() {
			time.Sleep(10 * time.Millisecond)
		}
		// Session epoch is 1, while observation_epoch is 42 (C1 verifies validate_target receives 42, not 1)
		detail, _, _, err := srv.runMultiStepGUILoop(context.Background(), srv.Kernel.Epoch(), "删除当前项目", false, 6)
		if err != nil {
			t.Fatalf("%s unexpected err: %v", name, err)
		}
		return detail, int(clickCount.Load()), gotValidateEpoch.Load()
	}

	if d, clicks, ep := runCase("approve_valid", 2*time.Second, true, "确认"); d != "deleted_confirmed" || clicks != 1 || ep != 42 {
		t.Fatalf("approve_valid failed: detail=%q clicks=%d validate_epoch=%d (want 42)", d, clicks, ep)
	}
	if d, clicks, ep := runCase("approve_exact_punct", 2*time.Second, true, "好的，确认！"); d != "deleted_confirmed" || clicks != 1 || ep != 42 {
		t.Fatalf("approve_exact_punct failed: detail=%q clicks=%d validate_epoch=%d", d, clicks, ep)
	}
	if d, clicks, _ := runCase("approve_drifted", 2*time.Second, false, "确认"); d != "cancelled_high_risk" || clicks != 0 {
		t.Fatalf("approve_drifted failed: detail=%q clicks=%d", d, clicks)
	}
	// H3: Negative prefixes containing positive substrings MUST reject, never approve!
	for _, negPhrase := range []string{"取消", "不确定", "不确认", "别执行", "不可以", "别发吧", "等等"} {
		if d, clicks, _ := runCase("neg_"+negPhrase, 2*time.Second, true, negPhrase); d != "cancelled_high_risk" || clicks != 0 {
			t.Fatalf("neg phrase %q MUST cancel without clicking, got detail=%q clicks=%d", negPhrase, d, clicks)
		}
	}
	if d, clicks, _ := runCase("timeout", 80*time.Millisecond, true, ""); d != "cancelled_high_risk" || clicks != 0 {
		t.Fatalf("timeout failed: detail=%q clicks=%d", d, clicks)
	}
}

func TestGuardrailArmWaitNoSignalLossAndFailClosedRecheck(t *testing.T) {
	// H1: Resolve arriving BEFORE WaitConfirmation starts must NOT lose the signal
	g := guard.New()
	ch := g.ArmConfirmation("c1", "delete file", 100, 7, 1)
	if g.ResolveConfirmation("wrong-id", true) {
		t.Fatalf("ResolveConfirmation must reject mismatched id")
	}
	if !g.ResolveConfirmation("c1", true) {
		t.Fatalf("ResolveConfirmation with matching id must succeed before WaitConfirmation")
	}
	approved, err := g.WaitConfirmation(context.Background(), "c1", ch, time.Second)
	if err != nil || !approved {
		t.Fatalf("WaitConfirmation missed early buffered signal: approved=%v err=%v", approved, err)
	}

	// M2: RecheckConfirmTarget must fail-closed when host is connected and RPC fails/times out
	srv := NewServer(Options{DataDir: t.TempDir()})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}
	shortCtx, cancel := context.WithTimeout(context.Background(), 60*time.Millisecond)
	defer cancel()
	ok, reason := srv.RecheckConfirmTarget(shortCtx, 100, 7)
	if ok || !strings.HasPrefix(reason, "recheck_failed:") {
		t.Fatalf("expected fail-closed recheck_failed when host times out, got ok=%v reason=%q", ok, reason)
	}
}

func TestRetinaROIRetryPassesHighRiskGateAndBrowserDetail(t *testing.T) {
	// H2 + M3: 2x Retina ROI retry action passes through CheckRepeatBreaker & ClassifyHighRiskAction,
	// and browser_control preserves url/result/dom (truncated <=600 chars) in stepDetail.
	var callNum atomic.Int32
	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		var out string
		switch callNum.Add(1) {
		case 1:
			// Initial visual click fails -> triggers roi_focus
			out = `{"action":"click","x":150,"y":250}`
		case 2:
			// 2x Retina ROI retry proposes high-risk delete click -> MUST be gated & cancelled
			out = `{"action":"click_id","id":77,"high_risk":true,"risk_reason":"删除账户"}`
		case 3:
			// For browser_control M3 check
			out = `{"action":"browser_control","op":"get_dom"}`
		default:
			out = `{"action":"done","summary":"dom_checked"}`
		}
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockLLM.URL,
		ComposerModel: "Qwen3.8-27B",
		VisualURL:     mockLLM.URL,
		VisualModel:   "holo4-27b-nvfp4",
		VisualEnabled: "enabled",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 80 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var roiClickDispatched atomic.Bool
	longDOM := strings.Repeat("<div>hello</div>", 60) // > 600 chars
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 5,
					"frontmost_app":     "Google Chrome",
					"frontmost_pid":     303,
					"ui_elements": []map[string]any{
						{"id": 77, "role": "AXButton", "text": "删除账户", "x": 150, "y": 250, "w": 80, "h": 30},
					},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				if act["action"] == "click_id" {
					roiClickDispatched.Store(true)
				}
				// First click fails (ok: false) to trigger roi_focus retry
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": false, "error": "missed_target"},
				})
			case "browser_control":
				_ = client.WriteJSON(map[string]any{
					"type":       "browser_control_result",
					"request_id": reqID,
					"result": map[string]any{
						"ok":     true,
						"url":    "https://example.local/app",
						"result": "ok_eval",
						"dom":    longDOM,
					},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// H2: ROI retry returns high-risk click_id -> ConfirmTimeout expires -> must cancel without dispatching click_id
	detail, _, _, err := srv.runMultiStepGUILoop(context.Background(), 1, "点击目标", false, 4)
	if err != nil || detail != "cancelled_high_risk" || roiClickDispatched.Load() {
		t.Fatalf("expected ROI retry cancelled_high_risk without dispatching click_id, got detail=%q err=%v dispatched=%v",
			detail, err, roiClickDispatched.Load())
	}

	// M3: browser_control stepDetail preserves url, result, and truncated dom (<=600 chars) in stepHistory
	out := srv.guardAndExecuteGUIStep(context.Background(), 1, "读取页面", protocol.ObservationResponse{
		FrontmostApp: "Google Chrome",
		FrontmostPID: 303,
	}, map[string]any{"action": "browser_control", "op": "get_dom"}, 1, 4)
	if !out.stepOK || !strings.Contains(out.stepDetail, "url=https://example.local/app") || !strings.Contains(out.stepDetail, "result=ok_eval") || !strings.Contains(out.stepDetail, "dom=") {
		t.Fatalf("browser_control detail missing fields: %q", out.stepDetail)
	}
	if len([]rune(out.stepDetail)) > 720 {
		t.Fatalf("expected dom truncated around 600 chars, got total len %d", len([]rune(out.stepDetail)))
	}
}

func TestPartialASRSpeculationS0HoverS1DedupAndDivergeRollback(t *testing.T) {
	srv := NewServer(Options{DataDir: t.TempDir()})
	srv.SpeculativePartialEnabled = true
	srv.stateMu.Lock()
	srv.lastObs = &protocol.ObservationResponse{
		FrontmostApp: "Finder",
		UIElements: []protocol.UIElement{
			{ID: 42, Role: "AXButton", Text: "导出报告", X: 400, Y: 100, W: 90, H: 30},
		},
	}
	srv.stateMu.Unlock()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var mu sync.Mutex
	var events []map[string]any
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			if typ == "execute_action" || typ == "rollback_speculative" {
				mu.Lock()
				events = append(events, msg)
				mu.Unlock()
				if typ == "execute_action" {
					reqID, _ := msg["request_id"].(string)
					_ = client.WriteJSON(map[string]any{
						"type":       "execute_result",
						"request_id": reqID,
						"result":     map[string]any{"ok": true},
					})
				}
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Hello reports installed apps
	_ = client.WriteJSON(map[string]any{
		"type":           "hello",
		"installed_apps": []string{"Safari", "Notes", "WeChat"},
	})
	time.Sleep(30 * time.Millisecond)

	// 1. S0 hover + 400ms debounce
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "点击导出", "is_final": false})
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "点击导出报告", "is_final": false})
	time.Sleep(60 * time.Millisecond)
	mu.Lock()
	hoverCount := 0
	for _, ev := range events {
		if ev["type"] == "execute_action" {
			act, _ := ev["action"].(map[string]any)
			if act["action"] == "hover" && ev["spec_tier"] == duplex.TierS0 {
				hoverCount++
			}
		}
	}
	events = nil
	mu.Unlock()
	if hoverCount != 1 {
		t.Fatalf("expected exactly 1 debounced S0 hover, got %d", hoverCount)
	}

	// 2. Incomplete "打开微" must NOT trigger S1
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微", "is_final": false})
	time.Sleep(40 * time.Millisecond)
	mu.Lock()
	if len(events) != 0 {
		t.Fatalf("incomplete '打开微' must not trigger S1, got %v", events)
	}
	mu.Unlock()

	// 3. Partial S1 "打开微信" -> launches WeChat once, final "打开微信" dedups (no duplicate open_app)
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": false})
	time.Sleep(40 * time.Millisecond)
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": true})
	time.Sleep(80 * time.Millisecond)
	mu.Lock()
	openCount := 0
	for _, ev := range events {
		if ev["type"] == "execute_action" {
			act, _ := ev["action"].(map[string]any)
			if act["action"] == "open_app" && act["name"] == "WeChat" {
				openCount++
			}
		}
	}
	events = nil
	mu.Unlock()
	if openCount != 1 {
		t.Fatalf("expected exactly 1 WeChat open_app (speculative + final dedup), got %d", openCount)
	}

	// 4. Partial S1 "打开微信" -> final diverges to "打开备忘录" -> emits rollback_speculative for WeChat tx_id, then opens Notes
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": false})
	time.Sleep(40 * time.Millisecond)
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开备忘录", "is_final": true})
	time.Sleep(100 * time.Millisecond)
	mu.Lock()
	var wechatTxID, rolledBackTxID string
	var openedNotes bool
	for _, ev := range events {
		switch ev["type"] {
		case "execute_action":
			act, _ := ev["action"].(map[string]any)
			if act["action"] == "open_app" && act["name"] == "WeChat" {
				wechatTxID, _ = ev["tx_id"].(string)
			}
			if act["action"] == "open_app" && act["name"] == "Notes" {
				openedNotes = true
			}
		case "rollback_speculative":
			rolledBackTxID, _ = ev["tx_id"].(string)
		}
	}
	mu.Unlock()
	if wechatTxID == "" || rolledBackTxID != wechatTxID || !openedNotes {
		t.Fatalf("divergence rollback mismatch: wechatTx=%q rolledBack=%q openedNotes=%v", wechatTxID, rolledBackTxID, openedNotes)
	}

	// 5. M5: S0 hover on OCR elements (ID == 0) sends x/y (not id: 0) and distinct OCR items aren't falsely debounced
	srv.stateMu.Lock()
	srv.lastObs = &protocol.ObservationResponse{
		FrontmostApp: "Finder",
		OCRElements: []protocol.UIElement{
			{ID: 0, Source: "ocr", Role: "AXStaticText", Text: "保存草稿", X: 333, Y: 444, W: 60, H: 20},
			{ID: 0, Source: "ocr", Role: "AXStaticText", Text: "取消发布", X: 555, Y: 666, W: 60, H: 20},
		},
	}
	srv.stateMu.Unlock()
	mu.Lock()
	events = nil
	mu.Unlock()
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "点击保存草稿", "is_final": false})
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "点击取消发布", "is_final": false})
	time.Sleep(60 * time.Millisecond)
	mu.Lock()
	var ocrHovers []map[string]any
	for _, ev := range events {
		if ev["type"] == "execute_action" {
			act, _ := ev["action"].(map[string]any)
			if act["action"] == "hover" {
				ocrHovers = append(ocrHovers, act)
			}
		}
	}
	events = nil
	mu.Unlock()
	if len(ocrHovers) != 2 {
		t.Fatalf("expected 2 distinct OCR S0 hovers, got %d (%v)", len(ocrHovers), ocrHovers)
	}
	if _, hasID := ocrHovers[0]["id"]; hasID || ocrHovers[0]["x"] != float64(333) || ocrHovers[0]["y"] != float64(444) {
		t.Fatalf("expected OCR hover with x=333 y=444 and no id, got %v", ocrHovers[0])
	}

	// 6. M4: emergency_stop clears activePartialS1 + emits rollback, human_yield_start clears activePartialS1,
	//    and 12s TTL expires stale partial S1.
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": false})
	time.Sleep(30 * time.Millisecond)
	_ = client.WriteJSON(map[string]any{"type": "emergency_stop", "reason": "test_stop"})
	time.Sleep(40 * time.Millisecond)
	if _, active := srv.Duplex.ActivePartialApp(); active {
		t.Fatalf("expected activePartialS1 cleared on emergency_stop")
	}
	mu.Lock()
	sawStopRB := false
	for _, ev := range events {
		if ev["type"] == "rollback_speculative" {
			sawStopRB = true
		}
	}
	events = nil
	mu.Unlock()
	if !sawStopRB {
		t.Fatalf("expected rollback_speculative on emergency_stop")
	}

	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": false})
	time.Sleep(30 * time.Millisecond)
	_ = client.WriteJSON(map[string]any{"type": "human_yield_start", "reason": "mouse_move"})
	time.Sleep(30 * time.Millisecond)
	if _, active := srv.Duplex.ActivePartialApp(); active {
		t.Fatalf("expected activePartialS1 cleared on human_yield_start")
	}

	// 12s TTL expiry check
	fakeNow := time.Now()
	srv.Duplex.SetNowFunc(func() time.Time { return fakeNow })
	srv.Duplex.SetActivePartialS1(duplex.SpeculativeJournalEntry{
		TxID:      "tx_ttl",
		Tier:      duplex.TierS1,
		Action:    "open_app",
		TargetApp: "WeChat",
		CreatedAt: fakeNow.Unix(),
	})
	fakeNow = fakeNow.Add(13 * time.Second)
	if _, deduped := srv.Duplex.ConsumeMatchingPartialS1("WeChat"); deduped {
		t.Fatalf("expired partial S1 (>12s) must not dedup")
	}
	if app, ok := srv.Duplex.MatchS1PartialOpenApp("打开微信", protocol.ModeCommand, []string{"WeChat"}); !ok || app != "WeChat" {
		t.Fatalf("after 12s expiry, MatchS1PartialOpenApp should be unlocked, got ok=%v app=%q", ok, app)
	}
}

func TestDebugAXLoopbackOnly(t *testing.T) {
	srv := NewServer(Options{DataDir: t.TempDir()})
	h := srv.Handler()

	sendDebug := func(remoteAddr string) (int, map[string]any) {
		body := bytes.NewBufferString(`{"action":"ax_read_value"}`)
		req := httptest.NewRequest(http.MethodPost, "/debug/ax", body)
		req.Header.Set("Content-Type", "application/json")
		req.RemoteAddr = remoteAddr
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		var out map[string]any
		_ = json.Unmarshal(rec.Body.Bytes(), &out)
		return rec.Code, out
	}

	codeNonLoop, bodyNonLoop := sendDebug("192.168.1.50:54321")
	if codeNonLoop != http.StatusForbidden || bodyNonLoop["error"] != "loopback_only" {
		t.Fatalf("expected 403 loopback_only for non-loopback addr, got %d (%v)", codeNonLoop, bodyNonLoop)
	}

	for _, addr := range []string{"127.0.0.1:54321", "[::1]:54321"} {
		codeLoop, bodyLoop := sendDebug(addr)
		if codeLoop == http.StatusForbidden {
			t.Fatalf("expected loopback addr %s to pass loopback check, got 403 (%v)", addr, bodyLoop)
		}
		if codeLoop != http.StatusServiceUnavailable || bodyLoop["error"] != "host_not_connected" {
			t.Fatalf("expected 503 host_not_connected for %s without host, got %d (%v)", addr, codeLoop, bodyLoop)
		}
	}
}

func TestASRFinalEmitsCommitUtteranceAndRetainsCompoundS1(t *testing.T) {
	mockLLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		out := `{"intent":"gui_fast","goal":"打开计算器计算 100 - 20","next_mode":"command"}`
		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockLLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockLLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockLLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}
	srv := NewServer(Options{DataDir: t.TempDir(), Router: router})
	srv.SpeculativePartialEnabled = true
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var mu sync.Mutex
	var wsMsgs []map[string]any
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			mu.Lock()
			wsMsgs = append(wsMsgs, msg)
			mu.Unlock()
			switch typ {
			case "observe_request":
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 1,
					"frontmost_app":     "Calculator",
					"frontmost_pid":     404,
					"ui_elements": []map[string]any{
						{"id": 7, "source": "ax", "role": "button", "text": "全部清除"},
						{"id": 18, "source": "ax", "role": "button", "text": "1"},
						{"id": 19, "source": "ax", "role": "button", "text": "2"},
						{"id": 23, "source": "ax", "role": "button", "text": "0"},
						{"id": 17, "source": "ax", "role": "button", "text": "减"},
						{"id": 25, "source": "ax", "role": "button", "text": "等于"},
					},
					"ocr_elements": []map[string]any{
						{"id": 0, "source": "ax", "role": "text", "text": "80"},
					},
				})
			case "execute_action":
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	_ = client.WriteJSON(map[string]any{
		"type":           "hello",
		"installed_apps": []string{"Calculator", "Notes"},
	})
	time.Sleep(30 * time.Millisecond)

	// Partial S1 triggers Calculator launch
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开计算器", "is_final": false})
	time.Sleep(40 * time.Millisecond)

	// Final compound sentence mentions 计算器 -> must emit commit_utterance and NOT rollback_speculative
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开计算器计算 100 - 20", "is_final": true})
	time.Sleep(150 * time.Millisecond)

	mu.Lock()
	sawCommit := false
	sawOpenCalc := false
	sawRollback := false
	for _, m := range wsMsgs {
		switch m["type"] {
		case "commit_utterance":
			sawCommit = true
		case "rollback_speculative":
			sawRollback = true
		case "execute_action":
			if act, _ := m["action"].(map[string]any); act["action"] == "open_app" && act["name"] == "Calculator" {
				sawOpenCalc = true
			}
		}
	}
	mu.Unlock()

	if !sawCommit {
		t.Fatalf("expected asr is_final=true to emit commit_utterance")
	}
	if !sawOpenCalc {
		t.Fatalf("expected partial S1 to open Calculator")
	}
	if sawRollback {
		t.Fatalf("expected compound final utterance mentioning Calculator NOT to emit rollback_speculative")
	}
}

func TestCapabilityGlassesPixelVLMMultiStepVisualDiffAndFailover(t *testing.T) {
	var mu sync.Mutex
	type vlmReqRecord struct {
		Model      string
		TextPrompt string
		ImageURL   string
	}
	var recordedReqs []vlmReqRecord
	var failPrimaryWith502 atomic.Bool

	mockVLM := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var payload struct {
			Model    string `json:"model"`
			Messages []struct {
				Role    string `json:"role"`
				Content any    `json:"content"`
			} `json:"messages"`
		}
		_ = json.Unmarshal(body, &payload)

		var textPrompt, imageURL string
		if len(payload.Messages) >= 2 {
			if parts, ok := payload.Messages[1].Content.([]any); ok {
				for _, p := range parts {
					pm, _ := p.(map[string]any)
					if pm["type"] == "text" {
						textPrompt, _ = pm["text"].(string)
					} else if pm["type"] == "image_url" {
						if iu, ok := pm["image_url"].(map[string]any); ok {
							imageURL, _ = iu["url"].(string)
						}
					}
				}
			}
		}

		mu.Lock()
		recordedReqs = append(recordedReqs, vlmReqRecord{
			Model:      payload.Model,
			TextPrompt: textPrompt,
			ImageURL:   imageURL,
		})
		mu.Unlock()

		if failPrimaryWith502.Load() && payload.Model == "deepseek-v4.1-flash" {
			w.WriteHeader(http.StatusBadGateway)
			_, _ = w.Write([]byte(`{"error":"upstream 502"}`))
			return
		}

		w.Header().Set("Content-Type", "text/event-stream")
		var out string
		if strings.Contains(textPrompt, "screen_pixels_changed=true") {
			if strings.Contains(textPrompt, "100 - 20") {
				out = `{"action":"done","summary":"计算器屏幕显示 80"}`
			} else if strings.Contains(textPrompt, "100 - 50 - 20") {
				out = `{"action":"done","summary":"计算器屏幕显示 30"}`
			} else {
				out = `{"action":"done","summary":"视觉确认完成"}`
			}
		} else if strings.Contains(textPrompt, "100 - 50 - 20") {
			out = `{"action":"click_sequence","ids":[7,18,23,23,17,15,23,17,19,23,25]}`
		} else if strings.Contains(textPrompt, "100 - 20") {
			out = `{"action":"click_sequence","ids":[7,18,23,23,17,19,23,25]}`
		} else {
			out = `{"action":"click_sequence","ids":[7,11,21,12,25]}`
		}

		b, _ := json.Marshal(map[string]any{
			"choices": []map[string]any{{"delta": map[string]any{"content": out}}},
		})
		_, _ = w.Write([]byte("data: " + string(b) + "\n\n"))
		_, _ = w.Write([]byte("data: [DONE]\n\n"))
	}))
	defer mockVLM.Close()

	router, err := modelclient.NewRouter(modelclient.Config{
		Backend:       "openai",
		DirectorURL:   mockVLM.URL,
		DirectorModel: "qwen4-35b-a3b",
		ComposerURL:   mockVLM.URL,
		ComposerModel: "Qwen3.8-27B",
		APIKey:        "test-token",
	})
	if err != nil {
		t.Fatal(err)
	}
	if !router.VisualReady() || router.GetConfig().VisualModel != "deepseek-v4.1-flash" {
		t.Fatalf("expected Capability Glasses deepseek-v4.1-flash ready by default, got ready=%v cfg=%+v", router.VisualReady(), router.GetConfig())
	}

	srv := NewServer(Options{DataDir: t.TempDir(), Router: router, ConfirmTimeout: 80 * time.Millisecond})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	calcButtons := []map[string]any{
		{"id": 1, "source": "ax", "role": "button", "text": "边栏"},
		{"id": 2, "source": "ax", "role": "button", "text": "转换"},
		{"id": 3, "source": "ax", "role": "button", "text": "基本"},
		{"id": 4, "source": "ax", "role": "button", "text": "历史记录"},
		{"id": 5, "source": "ax", "role": "button", "text": "科学"},
		{"id": 6, "source": "ax", "role": "button", "text": "删除"},
		{"id": 7, "source": "ax", "role": "button", "text": "全部清除"},
		{"id": 8, "source": "ax", "role": "button", "text": "正负"},
		{"id": 9, "source": "ax", "role": "button", "text": "百分比"},
		{"id": 10, "source": "ax", "role": "button", "text": "除"},
		{"id": 11, "source": "ax", "role": "button", "text": "7"},
		{"id": 12, "source": "ax", "role": "button", "text": "8"},
		{"id": 13, "source": "ax", "role": "button", "text": "9"},
		{"id": 14, "source": "ax", "role": "button", "text": "乘"},
		{"id": 15, "source": "ax", "role": "button", "text": "5"},
		{"id": 16, "source": "ax", "role": "button", "text": "6"},
		{"id": 17, "source": "ax", "role": "button", "text": "减"},
		{"id": 18, "source": "ax", "role": "button", "text": "1"},
		{"id": 19, "source": "ax", "role": "button", "text": "2"},
		{"id": 20, "source": "ax", "role": "button", "text": "3"},
		{"id": 21, "source": "ax", "role": "button", "text": "加"},
		{"id": 22, "source": "ax", "role": "button", "text": "4"},
		{"id": 23, "source": "ax", "role": "button", "text": "0"},
		{"id": 24, "source": "ax", "role": "button", "text": "点"},
		{"id": 25, "source": "ax", "role": "button", "text": "等于"},
	}

	var dispatchedSequences [][]int
	currentDisplay := "0"
	frameB64 := base64.StdEncoding.EncodeToString([]byte("fake-jpeg-frame-0"))

	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			reqID, _ := msg["request_id"].(string)
			switch typ {
			case "observe_request":
				mu.Lock()
				disp := currentDisplay
				img := frameB64
				mu.Unlock()
				_ = client.WriteJSON(map[string]any{
					"type":              "observe_response",
					"request_id":        reqID,
					"observation_epoch": 2,
					"frontmost_app":     "计算器",
					"frontmost_pid":     505,
					"screenshot_b64":    img,
					"ui_elements":       calcButtons,
					"ocr_elements": []map[string]any{
						{"id": 0, "source": "ax", "role": "text", "text": disp},
					},
				})
			case "execute_action":
				act, _ := msg["action"].(map[string]any)
				if act["action"] == "click_sequence" {
					var gotIDs []int
					if rawIDs, ok := act["ids"].([]any); ok {
						for _, item := range rawIDs {
							if f, ok := item.(float64); ok {
								gotIDs = append(gotIDs, int(f))
							}
						}
					}
					mu.Lock()
					dispatchedSequences = append(dispatchedSequences, gotIDs)
					switch len(gotIDs) {
					case 8:
						currentDisplay = "80"
						frameB64 = base64.StdEncoding.EncodeToString([]byte("fake-jpeg-frame-80"))
					case 11:
						currentDisplay = "30"
						frameB64 = base64.StdEncoding.EncodeToString([]byte("fake-jpeg-frame-30"))
					default:
						currentDisplay = "15"
						frameB64 = base64.StdEncoding.EncodeToString([]byte("fake-jpeg-frame-15"))
					}
					mu.Unlock()
				}
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	// Case 1: 100 - 20 via Capability Glasses deepseek-v4.1-flash -> click_sequence -> visual_diff(screen_pixels_changed=true) -> done
	d1, _, m1, err1 := srv.runMultiStepGUILoop(context.Background(), 1, "100 - 20", false, 12)
	if err1 != nil || !strings.Contains(d1, "80") || m1 != "deepseek-v4.1-flash" {
		t.Fatalf("expected 100 - 20 via deepseek-v4.1-flash showing 80, got detail=%q model=%q err=%v", d1, m1, err1)
	}

	// Case 2: 100 - 50 - 20 via Capability Glasses deepseek-v4.1-flash
	d2, _, m2, err2 := srv.runMultiStepGUILoop(context.Background(), 1, "100 - 50 - 20", false, 12)
	if err2 != nil || !strings.Contains(d2, "30") || m2 != "deepseek-v4.1-flash" {
		t.Fatalf("expected 100 - 50 - 20 via deepseek-v4.1-flash showing 30, got detail=%q model=%q err=%v", d2, m2, err2)
	}

	// Case 3: 3-tier failover: when deepseek-v4.1-flash returns HTTP 502, seamlessly fails over to qwen4-35b-a3b with same image_url
	failPrimaryWith502.Store(true)
	d3, _, m3, err3 := srv.runMultiStepGUILoop(context.Background(), 1, "7 + 8", false, 12)
	if err3 != nil || m3 != "qwen4-35b-a3b" {
		t.Fatalf("expected failover to qwen4-35b-a3b on primary 502, got detail=%q model=%q err=%v", d3, m3, err3)
	}

	mu.Lock()
	seqs := append([][]int(nil), dispatchedSequences...)
	reqs := append([]vlmReqRecord(nil), recordedReqs...)
	mu.Unlock()

	want1 := []int{7, 18, 23, 23, 17, 19, 23, 25}
	want2 := []int{7, 18, 23, 23, 17, 15, 23, 17, 19, 23, 25}
	want3 := []int{7, 11, 21, 12, 25}
	if len(seqs) != 3 || !reflect.DeepEqual(seqs[0], want1) || !reflect.DeepEqual(seqs[1], want2) || !reflect.DeepEqual(seqs[2], want3) {
		t.Fatalf("dispatched sequences mismatch: got %v, want [%v, %v, %v]", seqs, want1, want2, want3)
	}
	sawVisualDiffChanged := false
	sawFailoverWithImage := false
	for _, rq := range reqs {
		if !strings.HasPrefix(rq.ImageURL, "data:image/jpeg;base64,") {
			t.Fatalf("expected multimodal data:image/jpeg;base64,... in request to %s, got %q", rq.Model, rq.ImageURL)
		}
		if strings.Contains(rq.TextPrompt, "screen_pixels_changed=true") {
			sawVisualDiffChanged = true
		}
		if rq.Model == "qwen4-35b-a3b" && strings.HasPrefix(rq.ImageURL, "data:image/jpeg;base64,") {
			sawFailoverWithImage = true
		}
	}
	if !sawVisualDiffChanged {
		t.Fatalf("expected step 2 visual_diff to include screen_pixels_changed=true")
	}
	if !sawFailoverWithImage {
		t.Fatalf("expected failover to qwen4-35b-a3b to carry same image_url")
	}

	// Verify /traces recorded pixel_vlm_step with has_image=true
	wTr := httptest.NewRecorder()
	srv.Handler().ServeHTTP(wTr, httptest.NewRequest(http.MethodGet, "/traces", nil))
	var trPayload struct {
		Traces []TraceEvent `json:"traces"`
	}
	_ = json.Unmarshal(wTr.Body.Bytes(), &trPayload)
	sawPixelTrace := false
	for _, tr := range trPayload.Traces {
		if tr.Kind == "pixel_vlm_step" {
			if hi, _ := tr.Meta["has_image"].(bool); hi {
				sawPixelTrace = true
				break
			}
		}
	}
	if !sawPixelTrace {
		t.Fatalf("expected pixel_vlm_step trace with has_image=true")
	}

	// Case 4: Calculator button elementTexts "删除" (id=6) & "清空" MUST NOT trigger high-risk confirmation,
	// while destructive goal ("删除文件"), explicit high_risk=true, or Cmd+Q MUST still trigger.
	calcUI := []protocol.UIElement{
		{ID: 6, Source: "ax", Role: "button", Text: "删除"},
		{ID: 7, Source: "ax", Role: "button", Text: "清空"},
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(map[string]any{"action": "click_id", "id": 6}, calcUI, "退格修正", "计算器"); hr {
		t.Fatalf("Calculator backspace button '删除' must not trigger high risk, got %q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(map[string]any{"action": "click_id", "id": 7}, calcUI, "归零", "Calculator"); hr {
		t.Fatalf("Calculator button '清空' must not trigger high risk, got %q", reason)
	}
	if hr, _ := guard.ClassifyHighRiskActionForApp(map[string]any{"action": "click_id", "id": 6}, calcUI, "删除文件", "计算器"); !hr {
		t.Fatalf("destructive goal '删除文件' must still trigger high risk even when Calculator is frontmost")
	}
	if hr, _ := guard.ClassifyHighRiskActionForApp(map[string]any{"action": "click_id", "id": 6, "high_risk": true}, calcUI, "退格", "Calculator"); !hr {
		t.Fatalf("explicit high_risk=true must still trigger in Calculator")
	}
	if hr, _ := guard.ClassifyHighRiskActionForApp(map[string]any{"action": "hotkey", "keys": []string{"cmd", "q"}}, calcUI, "退出", "Calculator"); !hr {
		t.Fatalf("Cmd+Q must still trigger high risk in Calculator")
	}
}

func TestPartialASRSpeculationDisabledByDefaultAndOptIn(t *testing.T) {
	t.Setenv("SKYDIVE_SPECULATIVE_PARTIAL", "")
	srv := NewServer(Options{DataDir: t.TempDir()})
	if srv.SpeculativePartialEnabled {
		t.Fatalf("expected SpeculativePartialEnabled=false by default")
	}
	srv.stateMu.Lock()
	srv.lastObs = &protocol.ObservationResponse{
		FrontmostApp: "Finder",
		UIElements: []protocol.UIElement{
			{ID: 42, Role: "AXButton", Text: "导出报告", X: 400, Y: 100, W: 90, H: 30},
		},
	}
	srv.stateMu.Unlock()

	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()
	client := dialTestWS(t, "ws"+strings.TrimPrefix(ts.URL, "http")+"/live/v1")
	defer client.Close()

	var mu sync.Mutex
	var preindexCount int
	var execActions []map[string]any
	go func() {
		for {
			msg, err := client.ReadJSON(2 * time.Second)
			if err != nil {
				return
			}
			typ, _ := msg["type"].(string)
			mu.Lock()
			switch typ {
			case "preindex_screen":
				preindexCount++
			case "execute_action":
				execActions = append(execActions, msg)
				reqID, _ := msg["request_id"].(string)
				_ = client.WriteJSON(map[string]any{
					"type":       "execute_result",
					"request_id": reqID,
					"result":     map[string]any{"ok": true},
				})
			}
			mu.Unlock()
		}
	}()
	for !srv.hasHostConn() {
		time.Sleep(10 * time.Millisecond)
	}

	_ = client.WriteJSON(map[string]any{
		"type":           "hello",
		"installed_apps": []string{"Safari", "Notes", "WeChat"},
	})
	time.Sleep(30 * time.Millisecond)

	// Default disabled: partial ASR emits preindex_screen but must NOT trigger S0 hover or S1 open_app
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "点击导出报告", "is_final": false})
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": false})
	time.Sleep(60 * time.Millisecond)

	mu.Lock()
	gotPreindex := preindexCount
	gotExec := len(execActions)
	mu.Unlock()
	if gotPreindex < 2 {
		t.Fatalf("expected preindex_screen to stay active on partial ASR, got %d", gotPreindex)
	}
	if gotExec != 0 {
		t.Fatalf("expected 0 speculative execute_action by default, got %d (%v)", gotExec, execActions)
	}

	// Opt-in via SKYDIVE_SPECULATIVE_PARTIAL=1: S0 hover & S1 open_app trigger normally
	t.Setenv("SKYDIVE_SPECULATIVE_PARTIAL", "1")
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "点击导出报告", "is_final": false})
	_ = client.WriteJSON(map[string]any{"type": "asr", "text": "打开微信", "is_final": false})
	time.Sleep(60 * time.Millisecond)

	mu.Lock()
	var sawHover, sawOpenWeChat bool
	for _, ev := range execActions {
		act, _ := ev["action"].(map[string]any)
		if act["action"] == "hover" && ev["spec_tier"] == duplex.TierS0 {
			sawHover = true
		}
		if act["action"] == "open_app" && act["name"] == "WeChat" && ev["spec_tier"] == duplex.TierS1 {
			sawOpenWeChat = true
		}
	}
	mu.Unlock()
	if !sawHover || !sawOpenWeChat {
		t.Fatalf("expected opt-in SKYDIVE_SPECULATIVE_PARTIAL=1 to trigger both S0 hover and S1 open_app, got hover=%v openWeChat=%v", sawHover, sawOpenWeChat)
	}
}

func TestHighRiskGuardExemptionsAndStatusPendingConfirm(t *testing.T) {
	// 1. Harmless navigation/wait actions must stay exempt even if model sets high_risk=true or goal contains "发送"
	exemptActions := []map[string]any{
		{"action": "open_app", "name": "Mail", "high_risk": true, "risk_reason": "goal contains 发送"},
		{"action": "open_url", "url": "https://mail.example.com", "high_risk": true},
		{"action": "wait", "seconds": 1.2, "high_risk": true},
	}
	for _, act := range exemptActions {
		if hr, reason := guard.ClassifyHighRiskActionForApp(act, nil, "打开DimAgent发送消息", "DimAgent"); hr {
			t.Fatalf("expected action %v to be exempt from high_risk, got hr=true reason=%q", act["action"], reason)
		}
	}

	// 2. Real "发送" button click must STILL be flagged high-risk
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click_id", "id": 5},
		[]protocol.UIElement{{ID: 5, Role: "AXButton", Text: "发送"}},
		"发送消息",
		"DimAgent",
	); !hr {
		t.Fatalf("expected clicking 发送 button to be flagged high-risk, got hr=false reason=%q", reason)
	}

	// 3. /status exposes pending_confirmation when armed, nil otherwise
	srv := NewServer(Options{DataDir: t.TempDir()})
	ts := httptest.NewServer(srv.Handler())
	defer ts.Close()

	readStatus := func() map[string]any {
		t.Helper()
		resp, err := http.Get(ts.URL + "/status")
		if err != nil {
			t.Fatalf("GET /status failed: %v", err)
		}
		defer resp.Body.Close()
		var out map[string]any
		if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
			t.Fatalf("decode /status failed: %v", err)
		}
		return out
	}

	st0 := readStatus()
	if val, exists := st0["pending_confirmation"]; !exists || val != nil {
		t.Fatalf("expected pending_confirmation=nil when idle, got exists=%v val=%v", exists, val)
	}

	srv.Guard.ArmConfirmation("confirm-1", "高危操作确认: 发送邮件", 123, 2, 1)
	st1 := readStatus()
	if got, _ := st1["pending_confirmation"].(string); got != "高危操作确认: 发送邮件" {
		t.Fatalf("expected pending_confirmation=%q when armed, got %v", "高危操作确认: 发送邮件", st1["pending_confirmation"])
	}

	srv.Guard.ClearPendingConfirm()
	st2 := readStatus()
	if val, exists := st2["pending_confirmation"]; !exists || val != nil {
		t.Fatalf("expected pending_confirmation=nil after ClearPendingConfirm, got exists=%v val=%v", exists, val)
	}
}

func TestAmbientFilteredDoesNotBumpOrCancelEpoch(t *testing.T) {
	srv := NewServer(Options{DataDir: t.TempDir()})
	activeCtx, activeEpoch := srv.Kernel.BeginEpochContext()
	runningGoal := "正在执行打开备忘录"
	runningStep := "第1/6步 · 执行中"
	srv.setRunning(&runningGoal, &runningStep)

	// Long verb-less chatter in command mode with non-editable focus is filtered as ambient_ignore
	ambient := "今年我是第一次尝试自己独立负责一个完整的跨端产品项目感觉收获特别大"
	task, err := srv.ProcessUtterance(context.Background(), ambient, "asr", true)
	if err != nil {
		t.Fatalf("ProcessUtterance ambient error: %v", err)
	}
	if task.Intent != protocol.IntentAmbientIgnore || task.Detail != "ambient_filtered" {
		t.Fatalf("expected ambient_ignore / ambient_filtered, got intent=%q detail=%q", task.Intent, task.Detail)
	}
	if srv.Kernel.Epoch() != activeEpoch {
		t.Fatalf("ambient_filtered must NOT bump Kernel.Epoch: want %d, got %d", activeEpoch, srv.Kernel.Epoch())
	}
	if activeCtx.Err() != nil {
		t.Fatalf("ambient_filtered must NOT cancel active epoch context, got err=%v", activeCtx.Err())
	}

	srv.stateMu.RLock()
	rt := srv.runningTask
	st := srv.stepText
	var sawAmbientTrace bool
	for _, tr := range srv.traces {
		if tr.Kind == "ambient_filtered" {
			sawAmbientTrace = true
			break
		}
	}
	srv.stateMu.RUnlock()

	if rt == nil || *rt != runningGoal || st == nil || *st != runningStep {
		t.Fatalf("ambient_filtered must NOT clobber runningTask/stepText HUD state, got rt=%v st=%v", rt, st)
	}
	if !sawAmbientTrace {
		t.Fatalf("expected ambient_filtered trace to be recorded")
	}
}

func TestHighRiskGuardGoalScoping(t *testing.T) {
	mailGoal := "打开 Mail 新建邮件发送给 anyshu@163.com"
	mailUI := []protocol.UIElement{
		{ID: 3, Source: "ax", Role: "AXButton", Text: "新建邮件"},
		{ID: 4, Source: "ax", Role: "AXTextField", Text: "收件人"},
		{ID: 5, Source: "ax", Role: "AXButton", Text: "发送"},
	}

	// Harmless prerequisite steps under a goal that mentions "发送" at the end must NOT be flagged high-risk.
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click_id", "id": 3},
		mailUI,
		mailGoal,
		"Mail",
	); hr {
		t.Fatalf("click_id('新建邮件') must not be flagged high-risk, got reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click_sequence", "ids": []int{3, 4}},
		mailUI,
		mailGoal,
		"Mail",
	); hr {
		t.Fatalf("click_sequence(['新建邮件','收件人']) must not be flagged high-risk, got reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "type_text", "text": "anyshu@163.com", "submit": false},
		mailUI,
		mailGoal,
		"Mail",
	); hr {
		t.Fatalf("type_text(submit=false) must not be flagged high-risk, got reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "type_text", "text": "请帮我发送邮件", "submit": false},
		mailUI,
		mailGoal,
		"Mail",
	); hr {
		t.Fatalf("type_text(submit=false) with keyword in draft text must not be flagged high-risk, got reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click_text", "text": "新建会话"},
		nil,
		"打开微信新建会话发送你好",
		"WeChat",
	); hr {
		t.Fatalf("click_text('新建会话') must not be flagged high-risk, got reason=%q", reason)
	}

	// Real high-risk actions and ungrounded/submit actions MUST still be flagged high-risk.
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click_id", "id": 5},
		mailUI,
		mailGoal,
		"Mail",
	); !hr {
		t.Fatalf("click_id('发送') must be flagged high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click_text", "text": "发送"},
		nil,
		"打开微信",
		"WeChat",
	); !hr {
		t.Fatalf("click_text('发送') must be flagged high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "type_text", "text": "你好", "submit": true},
		mailUI,
		mailGoal,
		"Mail",
	); !hr {
		t.Fatalf("type_text(submit=true) under high-risk goal must be flagged high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "type_text", "text": "anyshu@163.com", "submit": false, "high_risk": true},
		mailUI,
		mailGoal,
		"Mail",
	); !hr {
		t.Fatalf("type_text(submit=false, high_risk=true) must still be flagged high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click", "x": 500, "y": 500},
		mailUI,
		mailGoal,
		"Mail",
	); !hr {
		t.Fatalf("bare click(x,y) under high-risk goal must be flagged high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click_id", "id": 999},
		mailUI,
		mailGoal,
		"Mail",
	); !hr {
		t.Fatalf("unresolved click_id under high-risk goal must be flagged high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "hotkey", "keys": []string{"cmd", "enter"}},
		mailUI,
		mailGoal,
		"Mail",
	); !hr {
		t.Fatalf("hotkey under high-risk goal must be flagged high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "browser_control", "op": "exec_js", "js": "document.body.click()"},
		mailUI,
		mailGoal,
		"Safari",
	); !hr {
		t.Fatalf("browser_control under high-risk goal must be flagged high-risk, got hr=false reason=%q", reason)
	}
}

func TestHighRiskGuardCalculatorGoalExemption(t *testing.T) {
	calcGoal := "在计算器切换到科学型计算器，清空后计算 729 的平方根"

	// Calculator mode switch hotkeys (Cmd+1/2/3) and display-clear goals must not trigger high-risk interception.
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "hotkey", "keys": []string{"cmd", "2"}},
		nil,
		calcGoal,
		"计算器",
	); hr {
		t.Fatalf("Calculator hotkey cmd+2 under %q must not be flagged high-risk, got reason=%q", calcGoal, reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click", "x": 157, "y": 650},
		nil,
		calcGoal,
		"计算器",
	); hr {
		t.Fatalf("Calculator click(x,y) under %q must not be flagged high-risk, got reason=%q", calcGoal, reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "hotkey", "keys": []string{"cmd", "1"}},
		nil,
		"清空后切换基本计算器",
		"Calculator",
	); hr {
		t.Fatalf("Calculator hotkey cmd+1 must not be flagged high-risk, got reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "hotkey", "keys": []string{"cmd", "3"}},
		nil,
		"清空后切换程序员计算器",
		"Calculator",
	); hr {
		t.Fatalf("Calculator hotkey cmd+3 must not be flagged high-risk, got reason=%q", reason)
	}

	// Destructive goals, unsafe clear targets, non-Calculator apps, explicit high_risk=true, and Cmd+Q must still trigger.
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click", "x": 157, "y": 650},
		nil,
		"删除文件",
		"计算器",
	); !hr {
		t.Fatalf("Calculator click under goal '删除文件' must still trigger high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click", "x": 157, "y": 650},
		nil,
		"清空回收站",
		"计算器",
	); !hr {
		t.Fatalf("Calculator click under goal '清空回收站' must still trigger high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click", "x": 157, "y": 650},
		nil,
		"清空全部数据",
		"Calculator",
	); !hr {
		t.Fatalf("Calculator click under goal '清空全部数据' must still trigger high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "click", "x": 157, "y": 650},
		nil,
		calcGoal,
		"Finder",
	); !hr {
		t.Fatalf("non-Calculator app under goal containing '清空' must still trigger high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "hotkey", "keys": []string{"cmd", "2"}, "high_risk": true},
		nil,
		calcGoal,
		"计算器",
	); !hr {
		t.Fatalf("explicit high_risk=true on cmd+2 must still trigger high-risk, got hr=false reason=%q", reason)
	}
	if hr, reason := guard.ClassifyHighRiskActionForApp(
		map[string]any{"action": "hotkey", "keys": []string{"cmd", "q"}},
		nil,
		calcGoal,
		"计算器",
	); !hr {
		t.Fatalf("cmd+q in Calculator must still trigger high-risk, got hr=false reason=%q", reason)
	}
}
