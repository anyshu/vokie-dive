package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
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
