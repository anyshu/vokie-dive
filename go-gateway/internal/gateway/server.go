package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"hash/fnv"
	"io"
	"math"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"vokie-dive/go-gateway/internal/appnotes"
	"vokie-dive/go-gateway/internal/duplex"
	"vokie-dive/go-gateway/internal/fastpath"
	"vokie-dive/go-gateway/internal/guard"
	"vokie-dive/go-gateway/internal/modelclient"
	"vokie-dive/go-gateway/internal/protocol"
	"vokie-dive/go-gateway/internal/redact"
	"vokie-dive/go-gateway/internal/session"
	"vokie-dive/go-gateway/internal/settings"
	"vokie-dive/go-gateway/internal/ws"
)

const MaxTraces = 200

var (
	reMidClauseRollback = regexp.MustCompile(`^(.*?)(?:…+|\.{2,}|,|，|\s)+(?:算了|别开|不要开|不对|换成)[^，,。!！]*?(打开.+)$`)
	reGoalNumbers       = regexp.MustCompile(`\d{2,}`)
	reGoalQuoted        = regexp.MustCompile(`《([^》]+)》`)
)

func firstNonEmptyStr(vals ...string) string {
	for _, v := range vals {
		if strings.TrimSpace(v) != "" {
			return v
		}
	}
	return ""
}

func shouldRejectZeroStepPrematureDone(rawUtterance, goal string, obs protocol.ObservationResponse) (bool, string) {
	src := firstNonEmptyStr(rawUtterance, goal)
	if src == "" {
		return false, ""
	}
	nums := reGoalNumbers.FindAllString(src, -1)
	quotedMatches := reGoalQuoted.FindAllStringSubmatch(src, -1)
	if len(nums) == 0 && len(quotedMatches) == 0 {
		return false, ""
	}

	var screenParts []string
	if t := strings.TrimSpace(obs.WindowTitle); t != "" {
		screenParts = append(screenParts, t)
	}
	if u := strings.TrimSpace(obs.ActiveURL); u != "" {
		screenParts = append(screenParts, u)
	}
	for _, el := range obs.OCRElements {
		if txt := strings.TrimSpace(el.Text); txt != "" {
			screenParts = append(screenParts, txt)
		}
	}
	for _, el := range obs.UIElements {
		if el.Role == "text" || el.Role == "input" || el.Role == "search" {
			if txt := strings.TrimSpace(el.Text); txt != "" {
				screenParts = append(screenParts, txt)
			}
		}
	}

	screenCorpus := strings.ToLower(strings.Join(screenParts, " "))
	screenCorpusNoComma := strings.ReplaceAll(screenCorpus, ",", "")

	for _, num := range nums {
		n := strings.ToLower(strings.TrimSpace(num))
		if n == "" {
			continue
		}
		if !strings.Contains(screenCorpusNoComma, n) {
			return true, num
		}
	}
	for _, qm := range quotedMatches {
		if len(qm) < 2 {
			continue
		}
		title := strings.TrimSpace(qm[1])
		titleLower := strings.ToLower(title)
		if titleLower == "" {
			continue
		}
		if !strings.Contains(screenCorpus, titleLower) {
			return true, title
		}
	}
	return false, ""
}

// requiresFreshBusinessAction reports whether the utterance or goal explicitly
// demands a mutating user action (create/send/type/clear/recalculate/adjust/play)
// rather than merely opening or viewing an app.
func requiresFreshBusinessAction(rawUtterance, goal string) bool {
	freshKeywords := []string{
		"新建", "创建", "新会话", "新对话",
		"发送", "输入", "清空", "清零",
		"重新", "拖动", "调节", "播放",
	}
	for _, kw := range freshKeywords {
		if strings.Contains(rawUtterance, kw) || strings.Contains(goal, kw) {
			return true
		}
	}
	return false
}

type TraceEvent struct {
	Timestamp int64          `json:"timestamp"`
	Kind      string         `json:"kind"`
	Epoch     uint64         `json:"epoch"`
	Summary   string         `json:"summary"`
	Meta      map[string]any `json:"meta,omitempty"`
}

type TaskRecord struct {
	ID          string `json:"id"`
	Instruction string `json:"instruction"`
	Source      string `json:"source"`
	Status      string `json:"status"` // queued|running|completed|cancelled|failed
	Intent      string `json:"intent,omitempty"`
	Detail      string `json:"detail,omitempty"`
	Model       string `json:"model,omitempty"`
	LatencyMs   int64  `json:"latency_ms,omitempty"`
	CreatedAt   int64  `json:"created_at"`
	FinishedAt  int64  `json:"finished_at,omitempty"`
}

type Server struct {
	Kernel   *session.LiveSessionKernel
	Notes    *appnotes.Store
	Fastpath *fastpath.Engine
	Duplex   *duplex.Scheduler
	Guard    *guard.Guardrail
	Router   *modelclient.Router

	jevURL     string
	httpClient *http.Client

	wsMu     sync.RWMutex
	hostConn *ws.Conn

	rpcMu   sync.Mutex
	pending map[string]chan map[string]any
	reqSeq  atomic.Uint64

	stateMu       sync.RWMutex
	runningTask   *string
	stepText      *string
	tasks         []TaskRecord
	traces        []TraceEvent
	dirLatMs      []int64
	skillHits     atomic.Int64
	openaiCalls   atomic.Int64
	totalTurns    atomic.Int64
	lastObs       *protocol.ObservationResponse
	installedApps []string

	guiPreemptMu        sync.Mutex
	guiExecMu           sync.Mutex
	activeGUICancel     context.CancelFunc
	activeGUIGoal       string
	activeGUIStartedAt  time.Time
	lastInterruptedGoal string
	lastInterruptedAt   time.Time

	ConfirmTimeout            time.Duration
	SpeculativePartialEnabled bool
}

func configuredSOMMode() string {
	switch strings.ToLower(strings.TrimSpace(os.Getenv("SKYDIVE_SOM_MODE"))) {
	case "legacy":
		return "legacy"
	case "clean":
		return "clean"
	case "", "ax_only":
		return "ax_only"
	default:
		return "ax_only"
	}
}

type Options struct {
	DataDir        string
	Router         *modelclient.Router
	JevURL         string
	TTL            time.Duration
	ConfirmTimeout time.Duration
}

func NewServer(opts Options) *Server {
	dataDir := opts.DataDir
	if dataDir == "" {
		dataDir = "."
	}
	confirmTO := opts.ConfirmTimeout
	if confirmTO <= 0 {
		confirmTO = 15 * time.Second
	}
	return &Server{
		Kernel: session.NewKernel(session.Options{
			SessionPath: filepath.Join(dataDir, ".live_session.json"),
			PrefsPath:   filepath.Join(dataDir, ".skydive_preferences.json"),
			TTL:         opts.TTL,
		}),
		Notes:          appnotes.NewStore(filepath.Join(dataDir, ".app_notes.json")),
		Fastpath:       fastpath.NewEngine(),
		Duplex:         duplex.NewScheduler(),
		Guard:          guard.New(),
		Router:         opts.Router,
		jevURL:         strings.TrimRight(opts.JevURL, "/"),
		httpClient:     &http.Client{Timeout: 4 * time.Second},
		pending:                   make(map[string]chan map[string]any),
		ConfirmTimeout:            confirmTO,
		SpeculativePartialEnabled: strings.TrimSpace(os.Getenv("SKYDIVE_SPECULATIVE_PARTIAL")) == "1",
	}
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	// Unified WebSocket endpoints (/live/v1 primary + /host legacy alias)
	mux.HandleFunc("/live/v1", s.handleWS)
	mux.HandleFunc("/host", s.handleWS)

	// Full Round 7 compatible REST endpoints
	mux.HandleFunc("/status", s.handleStatus)
	mux.HandleFunc("/enqueue", s.handleEnqueue)
	mux.HandleFunc("/stop", s.handleStop)
	mux.HandleFunc("/confirm", s.handleConfirm)
	mux.HandleFunc("/mode", s.handleMode)
	mux.HandleFunc("/metrics", s.handleMetrics)
	mux.HandleFunc("/traces", s.handleTraces)
	mux.HandleFunc("/skills", s.handleSkills)
	mux.HandleFunc("/app-notes", s.handleAppNotes)
	mux.HandleFunc("/observe", s.handleObserve)
	mux.HandleFunc("/settings", settings.Handler)
	mux.HandleFunc("/vlm-config", s.handleVLMConfig)
	mux.HandleFunc("/vlm-config/test", s.handleVLMConfigTest)
	mux.HandleFunc("/vlm-config/profiles/", s.handleVLMProfileDelete)

	// v3.0 Session & persistent global preference endpoints
	mux.HandleFunc("/session", s.handleSession)
	mux.HandleFunc("/session/reset", s.handleSessionReset)
	mux.HandleFunc("/session/mode", s.handleSessionMode)
	mux.HandleFunc("/preferences", s.handlePreferences)
	mux.HandleFunc("/debug/ax", s.handleDebugAX)
	return mux
}

func (s *Server) RecordTrace(kind, summary string, meta map[string]any) {
	cleanSummary := redact.Text(summary)
	var cleanMeta map[string]any
	if meta != nil {
		if m, ok := redact.Any(meta).(map[string]any); ok {
			cleanMeta = m
		}
	}
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	s.traces = append(s.traces, TraceEvent{
		Timestamp: time.Now().Unix(),
		Kind:      kind,
		Epoch:     s.Kernel.Epoch(),
		Summary:   cleanSummary,
		Meta:      cleanMeta,
	})
	if len(s.traces) > MaxTraces {
		s.traces = s.traces[len(s.traces)-MaxTraces:]
	}
}

func (s *Server) nextReqID(prefix string) string {
	return fmt.Sprintf("%s_%d_%d", prefix, time.Now().UnixMilli(), s.reqSeq.Add(1))
}

func (s *Server) sendWS(payload any) error {
	s.wsMu.RLock()
	conn := s.hostConn
	s.wsMu.RUnlock()
	if conn == nil {
		return errors.New("host_not_connected")
	}
	data, err := json.Marshal(payload)
	if err != nil {
		return err
	}
	return conn.WriteText(data)
}

func (s *Server) PushSessionAndHUD() {
	ss := s.Kernel.SessionStateEvent()
	_ = s.sendWS(ss)

	snap := s.Kernel.Snapshot()
	s.stateMu.RLock()
	rt := s.runningTask
	st := s.stepText
	s.stateMu.RUnlock()
	_, pendingDesc, _, _ := s.Guard.PendingConfirm()
	var pendingPtr *string
	if pendingDesc != "" {
		p := pendingDesc
		pendingPtr = &p
	}
	hud := protocol.HUDStateEvent{
		Type:                "hud_state",
		RunningTask:         rt,
		StepText:            st,
		QueuedCount:         0,
		QueuedPreview:       []string{},
		PendingConfirmation: pendingPtr,
		Cursorless:          snap.Working.Cursorless,
		DryRun:              snap.Working.DryRun,
		ContinuousExecution: snap.Working.ContinuousExecution,
		VoiceEngine:         snap.Working.VoiceEngine,
		SessionMode:         snap.Working.Mode,
		SessionBadge:        ss.Badge,
		SpeedProfile:        snap.Working.SpeedProfile,
	}
	_ = s.sendWS(hud)
}

func (s *Server) HostRPC(ctx context.Context, msg map[string]any, timeout time.Duration) (map[string]any, error) {
	reqID, _ := msg["request_id"].(string)
	if reqID == "" {
		reqID = s.nextReqID("rpc")
		msg["request_id"] = reqID
	}
	ch := make(chan map[string]any, 1)
	s.rpcMu.Lock()
	s.pending[reqID] = ch
	s.rpcMu.Unlock()
	defer func() {
		s.rpcMu.Lock()
		delete(s.pending, reqID)
		s.rpcMu.Unlock()
	}()

	if err := s.sendWS(msg); err != nil {
		return nil, err
	}
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	select {
	case resp := <-ch:
		return resp, nil
	case <-timer.C:
		return nil, errors.New("rpc_timeout")
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

func (s *Server) resolveRPC(reqID string, msg map[string]any) {
	if reqID == "" {
		return
	}
	s.rpcMu.Lock()
	ch, ok := s.pending[reqID]
	s.rpcMu.Unlock()
	if ok {
		select {
		case ch <- msg:
		default:
		}
	}
}

func (s *Server) handleWS(w http.ResponseWriter, r *http.Request) {
	conn, err := ws.Upgrade(w, r)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	s.wsMu.Lock()
	if s.hostConn != nil {
		_ = s.hostConn.Close()
	}
	s.hostConn = conn
	s.wsMu.Unlock()
	s.RecordTrace("ws_connected", r.URL.Path, nil)
	s.PushSessionAndHUD()

	defer func() {
		s.wsMu.Lock()
		if s.hostConn == conn {
			s.hostConn = nil
		}
		s.wsMu.Unlock()
		_ = conn.Close()
		s.RecordTrace("ws_disconnected", r.URL.Path, nil)
	}()

	for {
		op, payload, err := conn.ReadMessage()
		if err != nil {
			return
		}
		if op == ws.OpBinary {
			// Forward 160ms PCM frames asynchronously to optional local jev_worker.py without blocking
			if s.jevURL != "" && len(payload) > 0 {
				pcm := make([]byte, len(payload))
				copy(pcm, payload)
				go func() {
					_, _ = s.httpClient.Post(s.jevURL+"/audio/chunk", "application/octet-stream", bytes.NewReader(pcm))
				}()
			}
			continue
		}
		var msg map[string]any
		if err := json.Unmarshal(payload, &msg); err != nil {
			continue
		}
		s.handleHostMessage(msg)
	}
}

func (s *Server) handleHostMessage(msg map[string]any) {
	typ, _ := msg["type"].(string)
	switch typ {
	case "hello":
		if ve, ok := msg["voice_engine"].(string); ok && ve != "" {
			s.Kernel.SetToggles(nil, nil, nil, ve)
		}
		if rawApps, ok := msg["installed_apps"].([]any); ok {
			apps := make([]string, 0, len(rawApps))
			for _, a := range rawApps {
				if name, ok := a.(string); ok && strings.TrimSpace(name) != "" {
					apps = append(apps, strings.TrimSpace(name))
				}
			}
			s.setInstalledApps(apps)
		}
		s.RecordTrace("host_hello", "SkydiveHost connected", map[string]any{"capabilities": msg["capabilities"]})
		s.PushSessionAndHUD()

	case "context.os_state":
		raw := msg
		if nested, ok := msg["data"].(map[string]any); ok {
			raw = nested
		}
		if b, err := json.Marshal(raw); err == nil {
			var ctx protocol.OSFocusContext
			if json.Unmarshal(b, &ctx) == nil {
				s.Kernel.UpdateOSContext(ctx)
				if len(ctx.HumanCursorXY) >= 2 {
					s.Fastpath.RecordDeixis(ctx.HumanCursorXY)
				}
			}
		}

	case "desktop.event":
		kind, _ := msg["kind"].(string)
		switch kind {
		case "popup_or_menu_opened":
			s.Guard.NotifyPopupOpened()
			s.RecordTrace("desktop_event", "popup_or_menu_opened", nil)
		case "tts_speaking_state":
			active, _ := msg["active"].(bool)
			txt, _ := msg["tts_text"].(string)
			s.Duplex.SetTTSState(active, txt)
		case "active_display_changed":
			s.RecordTrace("desktop_event", "active_display_changed", map[string]any{"display_id": msg["display_id"]})
		}

	case "human_yield_start":
		reason, _ := msg["reason"].(string)
		s.cancelActiveGUILoop("human_yield:"+reason, true)
		var xy []int
		if arr, ok := msg["human_cursor_xy"].([]any); ok {
			for _, v := range arr {
				if f, ok := v.(float64); ok {
					xy = append(xy, int(f))
				}
			}
		}
		s.Kernel.BumpEpoch("human_yield:" + reason)
		s.Kernel.SetYielded(reason, xy)
		if len(xy) >= 2 {
			s.Fastpath.RecordDeixis(xy)
		}
		_, _ = s.Duplex.ClearActivePartialS1()
		s.RecordTrace("human_yield_start", reason, map[string]any{"cursor_xy": xy})
		s.PushSessionAndHUD()

	case "emergency_stop":
		reason, _ := msg["reason"].(string)
		s.cancelActiveGUILoop("emergency_stop:"+reason, true)
		s.Kernel.BumpEpoch("emergency_stop:" + reason)
		s.setRunning(nil, nil)
		s.Guard.ClearPendingConfirm()
		if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
			s.emitRollbackSpeculative(entry, "emergency_stop")
		}
		if s.hasHostConn() {
			_ = s.sendWS(map[string]any{"type": "commit_utterance"})
		}
		s.RecordTrace("emergency_stop", reason, nil)
		s.PushSessionAndHUD()

	case "instant_executed":
		txt, _ := msg["text"].(string)
		lbl, _ := msg["label"].(string)
		s.Kernel.RecordTurn("action", fmt.Sprintf("%s -> %s", txt, lbl), "instant")

	case "set_mode":
		s.applyModeMap(msg)

	case "reset_memory":
		s.cancelActiveGUILoop("ws_reset_memory", true)
		s.Kernel.ResetMemory(false)
		s.RecordTrace("session_reset", "ws reset_memory", nil)
		s.PushSessionAndHUD()

	case "user_text_turn":
		text, _ := msg["text"].(string)
		if strings.TrimSpace(text) != "" {
			go func() {
				if s.Guard.HasPendingConfirm() {
					if handled, _, _ := s.tryResolvePendingConfirm(context.Background(), text); handled {
						return
					}
				}
				_, _ = s.ProcessUtterance(context.Background(), text, "option_d", true)
			}()
		}

	case "asr":
		text, _ := msg["text"].(string)
		isFinal, _ := msg["is_final"].(bool)
		if strings.TrimSpace(text) == "" {
			return
		}
		if s.Duplex.ShouldSuppressEcho(text, false) {
			if isFinal {
				_ = s.sendWS(map[string]any{"type": "commit_utterance"})
			}
			if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
				s.emitRollbackSpeculative(entry, "echo_suppressed")
			}
			s.RecordTrace("echo_suppressed", text, nil)
			return
		}
		if !isFinal {
			// Engage Stage 1 non-destructive SoftHold on early speech + S0/S1 speculation
			s.Duplex.SoftHoldStage1(250 * time.Millisecond)
			_ = s.sendWS(map[string]any{"type": "preindex_screen", "reason": "vad_onset"})
			s.handlePartialASRSpeculation(text)
			return
		}
		_ = s.sendWS(map[string]any{"type": "commit_utterance"})
		go func() {
			if s.Guard.HasPendingConfirm() {
				if handled, _, _ := s.tryResolvePendingConfirm(context.Background(), text); handled {
					return
				}
			}
			decision := s.Duplex.EvaluateStage2(text, true)
			switch decision {
			case duplex.HoldRollbackS1:
				if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
					s.emitRollbackSpeculative(entry, "asr_correction")
				}
				s.triggerS1Rollback("asr_correction")
			case duplex.HoldInterruptAbort:
				if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
					s.emitRollbackSpeculative(entry, "asr_interrupt")
				}
				s.Kernel.BumpEpoch("asr_interrupt")
				_ = s.sendWS(map[string]any{"type": "abort_execution", "epoch": s.Kernel.Epoch()})
			default:
				s.reconcilePartialS1OnFinal(text)
			}
			_, _ = s.ProcessUtterance(context.Background(), text, "asr", true)
		}()

	case "observe_response":
		if b, err := json.Marshal(msg); err == nil {
			var obs protocol.ObservationResponse
			if json.Unmarshal(b, &obs) == nil {
				s.stateMu.Lock()
				s.lastObs = &obs
				if len(obs.InstalledApps) > 0 {
					s.installedApps = append([]string(nil), obs.InstalledApps...)
				}
				s.stateMu.Unlock()
			}
		}
		reqID, _ := msg["request_id"].(string)
		s.resolveRPC(reqID, msg)

	case "execute_result", "browser_control_result", "rpc_response":
		reqID, _ := msg["request_id"].(string)
		s.resolveRPC(reqID, msg)
	}
}

func (s *Server) setRunning(task, step *string) {
	s.stateMu.Lock()
	s.runningTask = task
	s.stepText = step
	s.stateMu.Unlock()
}

func (s *Server) setInstalledApps(apps []string) {
	s.stateMu.Lock()
	s.installedApps = append([]string(nil), apps...)
	s.stateMu.Unlock()
}

func (s *Server) getInstalledApps() []string {
	s.stateMu.RLock()
	defer s.stateMu.RUnlock()
	return append([]string(nil), s.installedApps...)
}

func (s *Server) emitRollbackSpeculative(entry duplex.SpeculativeJournalEntry, reason string) {
	s.RecordTrace("s1_rollback", fmt.Sprintf("rollback %s (%s)", entry.TxID, reason), map[string]any{"tx_id": entry.TxID, "app": entry.TargetApp})
	_ = s.sendWS(map[string]any{
		"type":       "rollback_speculative",
		"request_id": s.nextReqID("rb"),
		"tx_id":      entry.TxID,
	})
}

func (s *Server) triggerS1Rollback(reason string) bool {
	s.Kernel.BumpEpoch(reason)
	entry, ok := s.Duplex.PopLatestRollbackable()
	if !ok {
		return false
	}
	s.emitRollbackSpeculative(entry, reason)
	return true
}

func (s *Server) handlePartialASRSpeculation(partial string) {
	if !s.SpeculativePartialEnabled && strings.TrimSpace(os.Getenv("SKYDIVE_SPECULATIVE_PARTIAL")) != "1" {
		return
	}
	if s.Guard.HasPendingConfirm() {
		return
	}
	snap := s.Kernel.Snapshot()
	mode := snap.Working.Mode
	osCtx := snap.LastOSContext

	s.stateMu.RLock()
	var elements []protocol.UIElement
	if s.lastObs != nil {
		elements = append(elements, s.lastObs.UIElements...)
		elements = append(elements, s.lastObs.OCRElements...)
	}
	installed := append([]string(nil), s.installedApps...)
	s.stateMu.RUnlock()

	if el, ok := s.Duplex.MatchS0HoverTarget(partial, mode, elements); ok {
		act := map[string]any{
			"action":      "hover",
			"duration_ms": 220,
			"wait_settle": false,
		}
		if el.ID > 0 {
			act["id"] = el.ID
		} else {
			act["x"] = el.X
			act["y"] = el.Y
		}
		_ = s.sendWS(map[string]any{
			"type":       "execute_action",
			"request_id": s.nextReqID("s0"),
			"epoch":      s.Kernel.Epoch(),
			"spec_tier":  duplex.TierS0,
			"action":     act,
		})
		s.RecordTrace("partial_s0_hover", el.Text, map[string]any{"id": el.ID, "x": el.X, "y": el.Y})
	}

	if appName, ok := s.Duplex.MatchS1PartialOpenApp(partial, mode, installed); ok {
		txID := s.nextReqID("s1p")
		entry := duplex.SpeculativeJournalEntry{
			TxID:             txID,
			Tier:             duplex.TierS1,
			Action:           "open_app",
			TargetApp:        appName,
			PrevFrontmostPID: osCtx.FrontmostPID,
			CreatedAt:        time.Now().Unix(),
		}
		s.Duplex.SetActivePartialS1(entry)
		s.Duplex.RecordSpeculative(entry)
		s.Kernel.SetActiveDocCreated(appName, false)
		act := map[string]any{
			"action":      "open_app",
			"name":        appName,
			"wait_settle": true,
		}
		_ = s.sendWS(map[string]any{
			"type":       "execute_action",
			"request_id": s.nextReqID("exec"),
			"epoch":      s.Kernel.Epoch(),
			"spec_tier":  duplex.TierS1,
			"tx_id":      txID,
			"action":     act,
		})
		s.RecordTrace("partial_s1_open_app", appName, map[string]any{"tx_id": txID})
	}
}

func hasPartialCorrectionCue(text string) bool {
	for _, kw := range []string{"算了", "不对", "别开", "不要开", "不是", "取消", "换成", "改成", "撤销刚才"} {
		if strings.Contains(text, kw) {
			return true
		}
	}
	return false
}

func (s *Server) reconcilePartialS1OnFinal(finalText string) {
	activeApp, hasActive := s.Duplex.ActivePartialApp()
	if !hasActive {
		return
	}
	snap := s.Kernel.Snapshot()
	fp := s.Fastpath.Match(finalText, snap.LastOSContext.FrontmostApp, snap.Working.Mode)
	if fp.Matched {
		if actName, _ := fp.Action["action"].(string); actName == "open_app" {
			if targetApp, _ := fp.Action["name"].(string); strings.EqualFold(strings.TrimSpace(targetApp), strings.TrimSpace(activeApp)) {
				return
			}
		}
	}
	if !hasPartialCorrectionCue(finalText) && fastpath.UtteranceMentionsApp(finalText, activeApp) {
		_, _ = s.Duplex.ClearActivePartialS1()
		s.RecordTrace("partial_s1_retained_compound", finalText, map[string]any{"app": activeApp})
		return
	}
	if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
		s.Kernel.BumpEpoch("partial_s1_diverged")
		s.emitRollbackSpeculative(entry, "partial_s1_diverged")
	}
}

var confirmAffirmSet = map[string]bool{
	"确认":   true,
	"确定":   true,
	"执行":   true,
	"可以":   true,
	"发吧":   true,
	"删吧":   true,
	"好的确认": true,
	"yes":  true,
	"confirm": true,
	"ok":   true,
}

func normalizeConfirmPhrase(s string) string {
	lower := strings.ToLower(strings.TrimSpace(s))
	return strings.Map(func(r rune) rune {
		switch r {
		case ' ', '\t', '\n', '\r', '。', '！', '？', '，', '、', ',', '.', '!', '?':
			return -1
		default:
			return r
		}
	}, lower)
}

func (s *Server) tryResolvePendingConfirm(ctx context.Context, text string) (handled bool, approved bool, detail string) {
	if !s.Guard.HasPendingConfirm() {
		return false, false, ""
	}
	stripped := normalizeConfirmPhrase(text)
	if stripped == "" {
		return false, false, ""
	}
	id, _, pid, obsEpoch, sessEpoch := s.Guard.PendingConfirmFull()
	if id == "" {
		return false, false, ""
	}

	negZH := []string{"不", "别", "否", "等等", "稍等", "暂不", "取消", "算了", "不要", "停"}
	if stripped == "no" || stripped == "cancel" || stripped == "stop" || containsAnySubstr(stripped, negZH) {
		if !s.Guard.ResolveConfirmation(id, false) {
			return false, false, ""
		}
		s.RecordTrace("confirm_rejected", redact.Text(text), nil)
		s.PushSessionAndHUD()
		return true, false, "cancelled_by_user"
	}

	if !confirmAffirmSet[stripped] {
		return false, false, ""
	}

	if sessEpoch != 0 && s.Kernel.Epoch() != sessEpoch {
		_ = s.Guard.ResolveConfirmation(id, false)
		s.RecordTrace("confirm_target_drifted", "session_epoch_drifted", nil)
		s.PushSessionAndHUD()
		return true, false, "target_drifted: session_epoch_drifted"
	}

	ok, reason := s.RecheckConfirmTarget(ctx, pid, obsEpoch)
	if !ok {
		_ = s.Guard.ResolveConfirmation(id, false)
		s.RecordTrace("confirm_target_drifted", reason, nil)
		s.PushSessionAndHUD()
		return true, false, "target_drifted: " + reason
	}
	if !s.Guard.ResolveConfirmation(id, true) {
		return false, false, ""
	}
	s.RecordTrace("confirm_approved", reason, nil)
	s.PushSessionAndHUD()
	return true, true, "approved"
}

func containsAnySubstr(s string, subs []string) bool {
	for _, sub := range subs {
		if strings.Contains(s, sub) {
			return true
		}
	}
	return false
}

func formatComposedTaskModel(directorModel, composerModel string) string {
	d := strings.TrimSpace(directorModel)
	c := strings.TrimSpace(composerModel)
	if c == "" || strings.EqualFold(d, c) {
		return d
	}
	if d == "" {
		return c
	}
	return d + "+" + c
}

// ProcessUtterance runs the complete v3 Virtual Live pipeline for a user utterance.
func (s *Server) ProcessUtterance(parentCtx context.Context, rawText, source string, dispatchToHost bool) (TaskRecord, error) {
	start := time.Now()
	cleanInput := strings.TrimSpace(rawText)
	scrubbedInput := redact.Text(cleanInput)
	task := TaskRecord{
		ID:          s.nextReqID("task"),
		Instruction: scrubbedInput,
		Source:      source,
		Status:      "running",
		CreatedAt:   start.Unix(),
	}
	s.totalTurns.Add(1)
	s.RecordTrace("asr_final", scrubbedInput, map[string]any{"source": source})

	snap := s.Kernel.Snapshot()
	osCtx := snap.LastOSContext

	// Handle mid-clause self-correction rewriting before endpointing check
	// (e.g. "打开访达……算了别开访达打开备忘录")
	effectiveUtterance := cleanInput
	midClauseMatched := false
	if m := reMidClauseRollback.FindStringSubmatch(cleanInput); len(m) == 3 {
		midClauseMatched = true
		effectiveUtterance = strings.TrimSpace(m[2])
	}

	// Mode-aware endpointing: never drop natural prose inside co_writing/dictation/editable focus.
	// Must run BEFORE BeginEpochContext/setRunning so ambient noise does not cancel or clobber active tasks.
	if !duplex.ShouldProcessUtterance(effectiveUtterance, snap.Working.Mode, osCtx.IsEditable) {
		if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
			s.emitRollbackSpeculative(entry, "ambient_filtered")
		}
		s.RecordTrace("ambient_filtered", scrubbedInput, map[string]any{"source": source, "mode": snap.Working.Mode})
		task.Status = "completed"
		task.Intent = protocol.IntentAmbientIgnore
		task.Detail = "ambient_filtered"
		task.LatencyMs = time.Since(start).Milliseconds()
		task.FinishedAt = time.Now().Unix()
		s.saveTask(task)
		return task, nil
	}

	if midClauseMatched {
		s.triggerS1Rollback("mid_clause_correction")
		s.RecordTrace("mid_clause_rewrite", fmt.Sprintf("rolled back -> %s", redact.Text(effectiveUtterance)), nil)
	}

	s.setRunning(&scrubbedInput, strPtr("正在理解意图..."))
	s.PushSessionAndHUD()
	defer func() {
		summarySrc := task.Detail
		if strings.TrimSpace(summarySrc) == "" {
			summarySrc = task.Status
		}
		lowerDetail := strings.ToLower(summarySrc)
		isWarn := task.Status == "failed" ||
			strings.Contains(lowerDetail, "error") ||
			strings.Contains(lowerDetail, "repeat_breaker") ||
			strings.Contains(lowerDetail, "max_steps") ||
			strings.Contains(lowerDetail, "cancelled")
		prefix := "✅ "
		if isWarn {
			prefix = "⚠️ "
		}
		finalBadge := prefix + clipRunes(summarySrc, 42)
		s.setRunning(nil, &finalBadge)
		s.PushSessionAndHUD()
	}()

	epochCtx, epoch := s.Kernel.BeginEpochContext()
	ctx, cancel := context.WithCancel(parentCtx)
	defer cancel()
	go func(epCtx context.Context) {
		select {
		case <-epCtx.Done():
			cancel()
		case <-ctx.Done():
		}
	}(epochCtx)

	// 1. L0 Fastpath (<15ms deterministic execution)
	if fp := s.Fastpath.Match(effectiveUtterance, osCtx.FrontmostApp, snap.Working.Mode); fp.Matched {
		l0Fallthrough := false
		task.Intent = fp.Intent
		task.Detail = fp.Detail
		task.Model = "fastpath-l0"
		task.LatencyMs = time.Since(start).Milliseconds()
		if actName, _ := fp.Action["action"].(string); actName == "open_app" {
			targetApp, _ := fp.Action["name"].(string)
			if entry, deduped := s.Duplex.ConsumeMatchingPartialS1(targetApp); deduped {
				s.Kernel.SetActiveDocCreated(targetApp, false)
				task.Detail = fmt.Sprintf("deduped_partial_s1: %s (tx=%s)", targetApp, entry.TxID)
				s.RecordTrace("partial_s1_deduped", targetApp, map[string]any{"tx_id": entry.TxID})
			} else {
				if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
					s.emitRollbackSpeculative(entry, "l0_open_app_replaced")
				}
				txID := s.nextReqID("s1")
				s.Duplex.RecordSpeculative(duplex.SpeculativeJournalEntry{
					TxID:             txID,
					Tier:             duplex.TierS1,
					Action:           actName,
					TargetApp:        targetApp,
					PrevFrontmostPID: osCtx.FrontmostPID,
				})
				s.Kernel.SetActiveDocCreated(targetApp, false)
				if dispatchToHost && s.hasHostConn() {
					resp := s.dispatchExecute(ctx, epoch, txID, duplex.TierS1, fp.Action)
					if res, ok := resp["result"].(map[string]any); ok {
						if okFlag, has := res["ok"].(bool); has && !okFlag {
							l0Fallthrough = true
							s.Kernel.SetActiveDocCreated(osCtx.FrontmostApp, false)
							s.RecordTrace("l0_open_app_failed_fallthrough", targetApp, map[string]any{
								"error": res["error"],
							})
						}
					}
				} else if dispatchToHost {
					s.dispatchExecute(ctx, epoch, txID, duplex.TierS1, fp.Action)
				}
			}
		} else {
			if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
				s.emitRollbackSpeculative(entry, "l0_other_action")
			}
			if actName == "hotkey" {
				if ks, ok := fp.Action["keys"].([]string); ok && len(ks) == 2 && ks[0] == "cmd" && ks[1] == "n" {
					s.Kernel.SetActiveDocCreated(osCtx.FrontmostApp, true)
				}
			}
			if dispatchToHost {
				s.dispatchExecute(ctx, epoch, "", duplex.ClassifySpeculativeTier(fp.Action), fp.Action)
			}
		}
		if !l0Fallthrough {
			s.Kernel.RecordTurn("user", scrubbedInput, fp.Intent)
			task.Status = "completed"
			task.FinishedAt = time.Now().Unix()
			s.saveTask(task)
			return task, nil
		}
	}

	// 2. LiveDirector (A800 qwen4-35b-a3b with Qwen3.8-27B HA failover)
	if entry, ok := s.Duplex.ClearActivePartialS1(); ok {
		s.emitRollbackSpeculative(entry, "diverged_to_director")
	}
	if s.Router == nil {
		task.Status = "failed"
		task.Detail = "model_router_unconfigured"
		task.FinishedAt = time.Now().Unix()
		s.saveTask(task)
		return task, errors.New("model_router_unconfigured")
	}

	dirReq := modelclient.DirectorRequest{
		Utterance:          scrubbedInput,
		SessionMode:        snap.Working.Mode,
		ActiveApp:          snap.Working.ActiveApp,
		DocCreated:         snap.Working.DocCreated,
		DocTitle:           snap.Working.DocTitle,
		CursorStage:        snap.Working.CursorStage,
		RecentExcerpt:      snap.Working.RecentExcerpt,
		LastInsertedText:   snap.Working.LastDictationAnchor.InjectedText,
		TimelineBlock:      s.Kernel.FormatTimelineForPrompt(),
		AppNotesBlock:      s.Notes.FormatPromptBlock(osCtx.FrontmostApp),
		CustomInstructions: snap.CustomInstructions,
		OSContext:          osCtx,
	}
	dec, err := s.Router.RouteDirector(ctx, dirReq)
	if err != nil {
		task.Status = "failed"
		task.Detail = redact.Text(err.Error())
		task.FinishedAt = time.Now().Unix()
		s.saveTask(task)
		return task, err
	}
	s.recordDirectorLatency(dec.LatencyMs)
	task.Intent = dec.Intent
	task.Model = dec.SourceModel
	task.LatencyMs = dec.LatencyMs

	// Execute decision
	switch dec.Intent {
	case protocol.IntentAmbientIgnore:
		task.Detail = "ambient_ignored"

	case protocol.IntentSavePreference:
		if strings.TrimSpace(dec.TargetText) != "" {
			_, _ = s.Kernel.AddPreference(dec.TargetText)
			task.Detail = "saved_preference: " + redact.Text(dec.TargetText)
		}

	case protocol.IntentDictateAppend:
		allowSec := guard.SanitizeAllowSecure(dec.Intent, "append", cleanInput, false)
		act := map[string]any{
			"action":       "type_text",
			"text":         dec.TargetText,
			"write_mode":   "append",
			"submit":       false,
			"allow_secure": allowSec,
		}
		if dispatchToHost {
			s.dispatchExecute(ctx, epoch, "", duplex.TierS2, act)
		}
		task.Detail = "dictate_append: " + dec.TargetText

	case protocol.IntentEditText:
		expectedOld := snap.Working.LastDictationAnchor.InjectedText
		act := map[string]any{
			"action":       "type_text",
			"text":         dec.TargetText,
			"write_mode":   "replace_last",
			"expected_old": expectedOld,
			"submit":       false,
			"allow_secure": false,
		}
		if dispatchToHost {
			s.dispatchExecute(ctx, epoch, "", duplex.TierS2, act)
		}
		task.Detail = "edit_text: " + dec.TargetText

	case protocol.IntentAICompose:
		outText := dec.TargetText
		if dec.ComposeDelegate {
			prompt := fmt.Sprintf("上下文:\n%s\n\n用户指令: %s", snap.Working.RecentExcerpt, scrubbedInput)
			if composed, ms, err := s.Router.StreamCompose(ctx, prompt, nil); err == nil && composed != "" {
				outText = composed
				task.LatencyMs += ms
				task.Model = formatComposedTaskModel(dec.SourceModel, s.Router.GetConfig().ComposerModel)
			}
		}
		if outText != "" && dispatchToHost {
			s.dispatchExecute(ctx, epoch, "", duplex.TierS2, map[string]any{
				"action":       "type_text",
				"text":         outText,
				"write_mode":   "append",
				"submit":       false,
				"allow_secure": false,
			})
		}
		dec.TargetText = outText
		task.Detail = "ai_compose: " + outText

	case protocol.IntentRewriteSelection:
		srcSel := osCtx.SelectedText
		prompt := fmt.Sprintf("请根据用户要求改写以下选中文本。\n原文：%s\n要求：%s", srcSel, scrubbedInput)
		rewritten, ms, err := s.Router.StreamCompose(ctx, prompt, nil)
		if err != nil {
			task.Detail = "compose_error: " + redact.Text(err.Error())
		} else {
			task.LatencyMs += ms
			task.Model = formatComposedTaskModel(dec.SourceModel, s.Router.GetConfig().ComposerModel)
			if dispatchToHost && rewritten != "" {
				s.dispatchExecute(ctx, epoch, "", duplex.TierS2, map[string]any{
					"action":       "type_text",
					"text":         rewritten,
					"write_mode":   "replace_selection",
					"submit":       false,
					"allow_secure": false,
				})
			}
			dec.TargetText = rewritten
			task.Detail = "rewrite_selection: " + rewritten
		}

	case protocol.IntentGUIFast:
		if len(dec.Hotkey) > 0 {
			act := map[string]any{"action": "hotkey", "keys": dec.Hotkey, "wait_settle": true}
			if dispatchToHost {
				s.dispatchExecute(ctx, epoch, "", duplex.ClassifySpeculativeTier(act), act)
			}
			task.Detail = "gui_fast hotkey " + strings.Join(dec.Hotkey, "+")
		} else if strings.TrimSpace(dec.Goal) != "" {
			fpGoal := s.Fastpath.Match(dec.Goal, osCtx.FrontmostApp, protocol.ModeCommand)
			if fpGoal.Matched && !fastpath.HasCompoundClause(effectiveUtterance) {
				fp := fpGoal
				task.Detail = "gui_fast->fastpath: " + fp.Detail
				task.Model = dec.SourceModel + "+fastpath-l0"
				if actName, _ := fp.Action["action"].(string); actName == "open_app" {
					txID := s.nextReqID("s1")
					targetApp, _ := fp.Action["name"].(string)
					s.Duplex.RecordSpeculative(duplex.SpeculativeJournalEntry{
						TxID:             txID,
						Tier:             duplex.TierS1,
						Action:           actName,
						TargetApp:        targetApp,
						PrevFrontmostPID: osCtx.FrontmostPID,
					})
					s.Kernel.SetActiveDocCreated(targetApp, false)
					if dispatchToHost {
						s.dispatchExecute(ctx, epoch, txID, duplex.TierS1, fp.Action)
					}
				} else if dispatchToHost {
					s.dispatchExecute(ctx, epoch, "", duplex.ClassifySpeculativeTier(fp.Action), fp.Action)
				}
			} else if dispatchToHost {
				detail, ms, usedModel, loopErr := s.runMultiStepGUILoopWithUtterance(ctx, epoch, dec.Goal, effectiveUtterance, false, 12)
				task.LatencyMs += ms
				if usedModel != "" {
					task.Model = dec.SourceModel + "+" + usedModel
				}
				if loopErr != nil {
					task.Detail = "gui_fast_react_error: " + redact.Text(loopErr.Error())
				} else {
					task.Detail = "gui_fast->react: " + detail
				}
			} else {
				task.Detail = "gui_fast_deferred: " + dec.Goal
			}
		}

	case protocol.IntentGUIGrounding, protocol.IntentScreenGuideOrQA:
		guideOnly := dec.Intent == protocol.IntentScreenGuideOrQA
		if dispatchToHost {
			detail, ms, usedModel, loopErr := s.runMultiStepGUILoopWithUtterance(ctx, epoch, dec.Goal, effectiveUtterance, guideOnly, 20)
			task.LatencyMs += ms
			if usedModel != "" {
				task.Model = dec.SourceModel + "+" + usedModel
			}
			if loopErr != nil {
				task.Detail = "gui_loop_error: " + redact.Text(loopErr.Error())
			} else {
				task.Detail = detail
			}
		} else {
			task.Detail = "visual_deferred: " + dec.Goal
		}
	}

	s.Kernel.UpdateAfterDirector(dec, osCtx)
	s.Kernel.RecordTurn("user", scrubbedInput, dec.Intent)
	task.Status = "completed"
	task.FinishedAt = time.Now().Unix()
	s.saveTask(task)
	return task, nil
}

func (s *Server) hasHostConn() bool {
	s.wsMu.RLock()
	defer s.wsMu.RUnlock()
	return s.hostConn != nil
}

// runMultiStepGUILoop executes a bounded closed-loop ReAct cycle (observe -> plan -> guard -> execute)
// using Capability Glasses pixel VLM (deepseek-v4.1-flash -> qwen4-35b-a3b -> Qwen3.8-27B) with visual_diff self-check,
// falling back to AX+OCR Semantic Grounder when disabled or unavailable.
func (s *Server) runMultiStepGUILoop(ctx context.Context, epoch uint64, goal string, guideOnly bool, maxSteps int) (detail string, totalMs int64, modelUsed string, err error) {
	return s.runMultiStepGUILoopWithUtterance(ctx, epoch, goal, "", guideOnly, maxSteps)
}

func hashFrameB64(s string) uint64 {
	if s == "" {
		return 0
	}
	h := fnv.New64a()
	_, _ = h.Write([]byte(s))
	return h.Sum64()
}

func asString(v any) string {
	s, _ := v.(string)
	return s
}

func isCancelOrReplaceUtterance(raw string) bool {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return false
	}
	for _, kw := range []string{"算了", "别", "取消", "不用", "停", "换个", "重新开始", "改开", "改成"} {
		if strings.Contains(trimmed, kw) {
			return true
		}
	}
	return false
}

func (s *Server) cancelActiveGUILoop(reason string, clearHandoff bool) {
	s.guiPreemptMu.Lock()
	cancel := s.activeGUICancel
	s.activeGUICancel = nil
	s.activeGUIGoal = ""
	s.activeGUIStartedAt = time.Time{}
	if clearHandoff {
		s.lastInterruptedGoal = ""
		s.lastInterruptedAt = time.Time{}
	}
	s.guiPreemptMu.Unlock()

	if cancel != nil {
		cancel()
		s.RecordTrace("gui_loop_cancelled", reason, map[string]any{"clear_handoff": clearHandoff})
	}
}

func (s *Server) acquireGUILoopSlot(parentCtx context.Context, goal, rawUtterance string, guideOnly bool) (loopCtx context.Context, release func(completedCleanly bool), inheritedPriorGoal string, err error) {
	if parentCtx == nil {
		parentCtx = context.Background()
	}
	if err := parentCtx.Err(); err != nil {
		return nil, nil, "", err
	}

	var prevCancel context.CancelFunc
	var prevGoal string
	s.guiPreemptMu.Lock()
	if s.activeGUICancel != nil {
		prevCancel = s.activeGUICancel
		prevGoal = s.activeGUIGoal
		s.lastInterruptedGoal = prevGoal
		s.lastInterruptedAt = time.Now()
		s.activeGUICancel = nil
		s.activeGUIGoal = ""
		s.activeGUIStartedAt = time.Time{}
	}
	s.guiPreemptMu.Unlock()

	if prevCancel != nil {
		prevCancel()
		if s.hasHostConn() {
			_ = s.sendWS(map[string]any{"type": "abort_execution", "epoch": s.Kernel.Epoch()})
		}
		s.RecordTrace("gui_loop_preempted", prevGoal, map[string]any{"new_goal": goal})
	}

	s.guiExecMu.Lock()
	if err := parentCtx.Err(); err != nil {
		s.guiExecMu.Unlock()
		return nil, nil, "", err
	}

	var loopCancel context.CancelFunc
	loopCtx, loopCancel = context.WithCancel(parentCtx)
	startedAt := time.Now()

	s.guiPreemptMu.Lock()
	s.activeGUICancel = loopCancel
	s.activeGUIGoal = goal
	s.activeGUIStartedAt = startedAt
	if !guideOnly && s.lastInterruptedGoal != "" {
		if isCancelOrReplaceUtterance(rawUtterance) {
			s.lastInterruptedGoal = ""
			s.lastInterruptedAt = time.Time{}
		} else if time.Since(s.lastInterruptedAt) <= 25*time.Second && s.lastInterruptedGoal != goal {
			inheritedPriorGoal = s.lastInterruptedGoal
			s.lastInterruptedGoal = ""
			s.lastInterruptedAt = time.Time{}
		}
	}
	s.guiPreemptMu.Unlock()

	var once sync.Once
	release = func(completedCleanly bool) {
		once.Do(func() {
			loopCancel()
			s.guiPreemptMu.Lock()
			if s.activeGUIGoal == goal && s.activeGUIStartedAt.Equal(startedAt) {
				s.activeGUICancel = nil
				s.activeGUIGoal = ""
				s.activeGUIStartedAt = time.Time{}
			}
			if completedCleanly && !guideOnly {
				s.lastInterruptedGoal = ""
				s.lastInterruptedAt = time.Time{}
			}
			s.guiPreemptMu.Unlock()
			s.guiExecMu.Unlock()
		})
	}
	return loopCtx, release, inheritedPriorGoal, nil
}

func normalizePlannedGUIAction(act map[string]any, allEls []protocol.UIElement) (map[string]any, string, string) {
	if act == nil {
		return nil, "", "empty action"
	}
	_ = allEls
	actName := strings.TrimSpace(asString(act["action"]))
	act["action"] = actName

	switch actName {
	case "click_id":
		idVal, hasID := extractFloat(act["id"])
		if !hasID || int(idVal) <= 0 {
			for _, key := range []string{"text", "label", "name"} {
				if txt := strings.TrimSpace(asString(act[key])); txt != "" {
					act["action"] = "click_text"
					act["text"] = txt
					return act, fmt.Sprintf("healed click_id=0 with %s=%q -> click_text", key, txt), ""
				}
			}
			xVal, hasX := extractFloat(act["x"])
			yVal, hasY := extractFloat(act["y"])
			if hasX && hasY && (xVal != 500 || yVal != 500) && xVal >= 0 && xVal <= 1000 && yVal >= 0 && yVal <= 1000 {
				act["action"] = "click"
				return act, fmt.Sprintf("healed click_id=0 with (%.0f,%.0f) -> click", xVal, yVal), ""
			}
			return act, "", "invalid click_id=0: provide a positive id from ui_elements, or use click(x,y) / click_text"
		}
	case "open_url":
		u := strings.TrimSpace(asString(act["url"]))
		if u == "" {
			if txt := strings.TrimSpace(asString(act["text"])); txt != "" {
				u = txt
				act["url"] = u
			}
		}
		if u == "" {
			return act, "", "invalid open_url: missing url"
		}
	case "wait":
		// Keep clean
	case "set_slider":
		idVal, hasID := extractFloat(act["id"])
		if !hasID || int(idVal) <= 0 {
			x1Val, hasX1 := extractFloat(act["x1"])
			x2Val, hasX2 := extractFloat(act["x2"])
			yVal, hasY := extractFloat(act["y"])
			if !hasX1 || !hasX2 || !hasY || x2Val <= x1Val+10 || yVal < 0 || yVal > 1000 {
				return act, "", "invalid set_slider: provide positive slider id or valid x1 < x2-10 and y"
			}
		}
		_, hasPct := extractFloat(act["percent"])
		_, hasRatio := extractFloat(act["ratio"])
		if !hasPct && !hasRatio {
			return act, "", "invalid set_slider: missing percent or ratio"
		}
	}
	return act, "", ""
}

func clipRunes(s string, max int) string {
	trimmed := strings.TrimSpace(s)
	if max <= 0 || trimmed == "" {
		return ""
	}
	r := []rune(trimmed)
	if len(r) <= max {
		return trimmed
	}
	if max <= 1 {
		return string(r[:max])
	}
	return string(r[:max-1]) + "…"
}

func formatHumanStepStatus(step, maxSteps int, act map[string]any) string {
	obs := clipRunes(asString(act["observed"]), 18)
	badge := clipRunes(asString(act["step_badge"]), 20)
	if badge == "" {
		actName := strings.TrimSpace(asString(act["action"]))
		switch actName {
		case "open_url":
			rawURL := strings.TrimSpace(asString(act["url"]))
			host := rawURL
			if u, err := url.Parse(rawURL); err == nil && u.Host != "" {
				host = u.Host
			}
			if host != "" {
				badge = "直达网页 " + clipRunes(host, 22)
			} else {
				badge = "直达网页"
			}
		case "open_app":
			if name := clipRunes(asString(act["name"]), 14); name != "" {
				badge = "打开 " + name
			} else {
				badge = "打开应用"
			}
		case "click_id":
			if idVal, ok := extractFloat(act["id"]); ok && int(idVal) > 0 {
				badge = fmt.Sprintf("点击 #%d", int(idVal))
			} else {
				badge = "点击控件"
			}
		case "click_sequence":
			badge = "连续点击"
		case "click_text":
			if txt := clipRunes(asString(act["text"]), 12); txt != "" {
				badge = "点击 " + txt
			} else {
				badge = "点击文字"
			}
		case "click":
			badge = "点击目标"
		case "type_text":
			if txt := clipRunes(asString(act["text"]), 12); txt != "" {
				badge = "输入 " + txt
			} else {
				badge = "输入文本"
			}
		case "hotkey":
			badge = "快捷键"
		case "scroll", "scroll_until":
			badge = "滚动"
		case "set_slider":
			if pct, ok := extractFloat(act["percent"]); ok {
				badge = fmt.Sprintf("调节进度至 %.0f%%", pct)
			} else if r, ok := extractFloat(act["ratio"]); ok {
				if r <= 1.0 {
					r *= 100.0
				}
				badge = fmt.Sprintf("调节进度至 %.0f%%", r)
			} else {
				badge = "调节滑块"
			}
		case "wait":
			badge = "等待"
		case "annotate":
			badge = "屏幕标注"
		case "done":
			badge = "完成确认"
		default:
			if actName != "" {
				badge = actName
			} else {
				badge = "执行动作"
			}
		}
	}
	if obs != "" {
		return fmt.Sprintf("第%d/%d步 · %s → %s", step, maxSteps, obs, badge)
	}
	return fmt.Sprintf("第%d/%d步 · %s", step, maxSteps, badge)
}

func isMutatingReActAction(act map[string]any) bool {
	actName := strings.TrimSpace(asString(act["action"]))
	switch actName {
	case "click", "click_id", "click_text", "click_sequence", "open_app", "open_url", "hotkey", "scroll", "scroll_until", "set_slider", "window_tile", "right_click", "drag":
		return true
	case "type_text":
		sub, _ := act["submit"].(bool)
		return sub
	default:
		return false
	}
}

type coordActionRecord struct {
	action string
	x, y   float64
	step   int
}

type failedCoordZone struct {
	x, y   float64
	reason string
}

func extractCandidateCoord(act map[string]any) (float64, float64, bool) {
	actName := strings.TrimSpace(asString(act["action"]))
	switch actName {
	case "click":
		xVal, hasX := extractFloat(act["x"])
		yVal, hasY := extractFloat(act["y"])
		if hasX && hasY {
			return xVal, yVal, true
		}
	case "set_slider":
		idVal, hasID := extractFloat(act["id"])
		if !hasID || int(idVal) <= 0 {
			x1Val, hasX1 := extractFloat(act["x1"])
			x2Val, hasX2 := extractFloat(act["x2"])
			yVal, hasY := extractFloat(act["y"])
			if hasX1 && hasX2 && hasY && x2Val > x1Val+10 {
				var pct float64
				if p, ok := extractFloat(act["percent"]); ok {
					pct = p
				} else if r, ok := extractFloat(act["ratio"]); ok {
					if r <= 1.0 {
						pct = r * 100.0
					} else {
						pct = r
					}
				} else {
					return 0, 0, false
				}
				if pct < 0 {
					pct = 0
				} else if pct > 100 {
					pct = 100
				}
				return x1Val + (x2Val-x1Val)*pct/100.0, yVal, true
			}
		}
	}
	return 0, 0, false
}

func findSmallestElementAt(elements []protocol.UIElement, x, y float64) *protocol.UIElement {
	var best *protocol.UIElement
	bestArea := math.MaxFloat64
	for i := range elements {
		el := &elements[i]
		halfW := math.Max(10.0, float64(el.W)/2.0)
		halfH := math.Max(10.0, float64(el.H)/2.0)
		if math.Abs(x-float64(el.X)) <= halfW && math.Abs(y-float64(el.Y)) <= halfH {
			w := math.Max(1.0, float64(el.W))
			h := math.Max(1.0, float64(el.H))
			area := w * h
			if area < bestArea {
				bestArea = area
				best = el
			}
		}
	}
	return best
}

func (s *Server) runMultiStepGUILoopWithUtterance(parentCtx context.Context, epoch uint64, goal, rawUtterance string, guideOnly bool, maxSteps int) (detail string, totalMs int64, modelUsed string, err error) {
	if maxSteps <= 0 {
		maxSteps = 16
	}

	ctx, release, inheritedPriorGoal, slotErr := s.acquireGUILoopSlot(parentCtx, goal, rawUtterance, guideOnly)
	if slotErr != nil {
		return "cancelled", 0, "", slotErr
	}
	completedCleanly := false
	defer func() {
		release(completedCleanly)
	}()

	snap := s.Kernel.Snapshot()
	osCtx := snap.LastOSContext

	if !guideOnly {
		if sk, ok := s.Fastpath.LookupSkill(osCtx.FrontmostApp, goal); ok {
			s.skillHits.Add(1)
			if snap.Working.DryRun {
				s.sendDryRunPreview(ctx, epoch, sk.Action, nil)
				completedCleanly = true
				return "dry_run_skill: " + goal, 0, "skill-cache", nil
			}
			if s.hasHostConn() {
				resp := s.dispatchExecute(ctx, epoch, "", duplex.TierS2, sk.Action)
				if res, ok := resp["result"].(map[string]any); ok {
					if okFlag, _ := res["ok"].(bool); okFlag {
						completedCleanly = true
						return "skill_cache_hit: " + goal, 0, "skill-cache", nil
					}
				}
			} else {
				completedCleanly = true
				return "skill_cache_hit: " + goal, 0, "skill-cache", nil
			}
		}
	}

	s.Guard.ResetRepeat()
	s.Guard.ConsumePopupAbort()
	var stepHistory []string
	var executedSteps int
	var lastSingleAction map[string]any
	var lastWasHighRisk bool
	var prevFrameHash uint64
	var prevFrontApp string
	var prevActiveURL string
	unchangedStreak := 0
	lastActName := ""
	var lastCoord *coordActionRecord
	var failedZones []failedCoordZone
	var failedVerifyStreak int
	zeroStepDoneRejected := false
	businessActionExecuted := false
	openedURLs := make(map[string]int)
	repeatOpenURLNotice := ""

	for step := 1; step <= maxSteps; step++ {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return "cancelled", totalMs, modelUsed, ctxErr
		}
		if s.Guard.ConsumePopupAbort() {
			s.RecordTrace("popup_reobserve", "re-observing after popup/menu event", map[string]any{"step": step})
		}
		s.setRunning(&goal, strPtr(fmt.Sprintf("第%d/%d步 · 正在截屏观察...", step, maxSteps)))
		s.PushSessionAndHUD()

		// Observe latest screen state
		var obs protocol.ObservationResponse
		if s.hasHostConn() {
			obsReq := map[string]any{
				"type":               "observe_request",
				"epoch":              epoch,
				"som_mode":           configuredSOMMode(),
				"region_union_popup": true,
			}
			if lastCoord != nil {
				obsReq["last_action_xy"] = []float64{lastCoord.x, lastCoord.y}
				obsReq["roi_focus"] = []float64{lastCoord.x, lastCoord.y}
			}
			obsResp, obsErr := s.HostRPC(ctx, obsReq, 4*time.Second)
			if obsErr != nil && ctx.Err() != nil {
				return "cancelled", totalMs, modelUsed, ctx.Err()
			}
			if obsErr == nil {
				if b, mErr := json.Marshal(obsResp); mErr == nil {
					_ = json.Unmarshal(b, &obs)
				}
			}
		}
		if obs.FrontmostApp == "" && len(obs.UIElements) == 0 && len(obs.OCRElements) == 0 {
			s.stateMu.RLock()
			if s.lastObs != nil {
				obs = *s.lastObs
			}
			s.stateMu.RUnlock()
		}
		if obs.FrontmostApp == "" {
			obs.FrontmostApp = osCtx.FrontmostApp
		}
		if obs.WindowTitle == "" {
			obs.WindowTitle = osCtx.WindowTitle
		}
		if obs.ActiveURL == "" {
			obs.ActiveURL = osCtx.ActiveURL
		}
		if obs.FrontmostPID == 0 {
			obs.FrontmostPID = osCtx.FrontmostPID
		}

		if executedSteps > 0 && (obs.FrontmostApp != prevFrontApp || (obs.ActiveURL != "" && prevActiveURL != "" && obs.ActiveURL != prevActiveURL)) {
			lastCoord = nil
			failedZones = nil
			failedVerifyStreak = 0
		}

		if s.Router == nil {
			return "", 0, "", errors.New("model_router_unconfigured")
		}

		currHash := hashFrameB64(obs.ScreenshotB64)
		visualDiff := ""
		if executedSteps > 0 {
			var diffParts []string
			if prevFrameHash != 0 && currHash != 0 {
				changed := currHash != prevFrameHash
				if !changed && prevFrontApp == obs.FrontmostApp && lastActName != "wait" {
					unchangedStreak++
				} else {
					unchangedStreak = 0
				}
				diffParts = append(diffParts, fmt.Sprintf("screen_pixels_changed=%v, unchanged_streak=%d, prev_app=%s, curr_app=%s", changed, unchangedStreak, prevFrontApp, obs.FrontmostApp))
			} else {
				diffParts = append(diffParts, fmt.Sprintf("prev_app=%s, curr_app=%s", prevFrontApp, obs.FrontmostApp))
			}
			if failedVerifyStreak > 0 {
				diffParts = append(diffParts, fmt.Sprintf("failed_verify_streak=%d", failedVerifyStreak))
			}
			if len(failedZones) > 0 {
				var zStrs []string
				for _, fz := range failedZones {
					zStrs = append(zStrs, fmt.Sprintf("(%.0f,%.0f)", fz.x, fz.y))
				}
				diffParts = append(diffParts, "banned_failed_coords=["+strings.Join(zStrs, ",")+"]")
			}
			visualDiff = strings.Join(diffParts, ", ")
			if unchangedStreak >= 2 {
				visualDiff += " [ANTI-THRASH ALERT: 连续多步屏幕像素无变化，上一步动作未生效！严禁继续重复点击原位置！请基于当前截图改用快捷键 hotkey、open_url、带 replace+submit 的 type_text，或若页面空白加载中用 wait]"
			}
			if failedVerifyStreak == 1 {
				visualDiff += " [DEVIATION DETECTED: 上一步动作产生执行偏差(prev_ok=false)！请对照截图中红色准星⊕与2x局部放大图校准坐标偏移，严禁点击 banned_failed_coords 死区；调节视频进度条请用 set_slider(x1,x2,y,percent)，注意进度条在底部按钮行上方约18-24单位且 x1..x2 仅为播放器宽度]"
			} else if failedVerifyStreak >= 2 {
				visualDiff += " [CRITICAL DEVIATION ESCALATION: 连续多步 prev_ok=false！严禁继续盲点近似坐标！必须立即大幅修正轨道坐标或切换策略（set_slider / hover唤醒控制栏 / drag / hotkey方向键 / browser_control）]"
			}
		}
		if repeatOpenURLNotice != "" {
			if visualDiff != "" {
				visualDiff += " "
			}
			visualDiff += repeatOpenURLNotice
			repeatOpenURLNotice = ""
		}

		// Plan next step (Capability Glasses vision-first routing with AX+OCR semantic fallback)
		var act map[string]any
		var stepMs int64
		var planErr error

		cfg := s.Router.GetConfig()
		usePixelVLM := s.Router.VisualReady() && (obs.ScreenshotB64 != "" || strings.EqualFold(cfg.VisualEnabled, "enabled"))
		if usePixelVLM {
			uiSlice := obs.UIElements
			if len(uiSlice) > 80 {
				uiSlice = uiSlice[:80]
			}
			ocrSlice := obs.OCRElements
			if len(ocrSlice) > 40 {
				ocrSlice = ocrSlice[:40]
			}
			installedApps := obs.InstalledApps
			if len(installedApps) == 0 {
				installedApps = s.getInstalledApps()
			}
			var visualModel string
			act, stepMs, visualModel, planErr = s.Router.StreamVisualActionWithModel(ctx, modelclient.VisualRequest{
				Goal:          goal,
				PriorGoal:     inheritedPriorGoal,
				RawUtterance:  rawUtterance,
				FrontmostApp:  obs.FrontmostApp,
				WindowTitle:   obs.WindowTitle,
				ActiveURL:     obs.ActiveURL,
				InstalledApps: installedApps,
				ScreenshotB64: obs.ScreenshotB64,
				ROIB64:        obs.ROIB64,
				UIElements:    uiSlice,
				OCRElements:   ocrSlice,
				StepHistory:   stepHistory,
				VisualDiff:    visualDiff,
				GuideOnly:     guideOnly,
			}, nil)
			totalMs += stepMs
			if planErr == nil && act != nil {
				if visualModel != "" {
					modelUsed = visualModel
				} else {
					modelUsed = cfg.VisualModel
				}
				s.RecordTrace("pixel_vlm_step", fmt.Sprintf("step=%d model=%s action=%v", step, modelUsed, act["action"]), map[string]any{
					"step":       step,
					"model":      modelUsed,
					"latency_ms": stepMs,
					"has_image":  obs.ScreenshotB64 != "",
					"action":     act["action"],
					"observed":   act["observed"],
					"prev_ok":    act["prev_ok"],
				})
			}
		}
		if !usePixelVLM || planErr != nil || act == nil {
			if ctxErr := ctx.Err(); ctxErr != nil {
				return "cancelled", totalMs, modelUsed, ctxErr
			}
			semanticGoal := goal
			if strings.TrimSpace(rawUtterance) != "" && strings.TrimSpace(rawUtterance) != strings.TrimSpace(goal) {
				semanticGoal = fmt.Sprintf("%s (原始口述: %s)", goal, rawUtterance)
			}
			var semanticModel string
			act, stepMs, semanticModel, planErr = s.Router.RouteSemanticGUIActionWithModel(ctx, modelclient.SemanticGUIRequest{
				Goal:         semanticGoal,
				PriorGoal:    inheritedPriorGoal,
				FrontmostApp: obs.FrontmostApp,
				WindowTitle:  obs.WindowTitle,
				ActiveURL:    obs.ActiveURL,
				UIElements:   obs.UIElements,
				OCRElements:  obs.OCRElements,
				StepHistory:  stepHistory,
				VisualDiff:   visualDiff,
				GuideOnly:    guideOnly,
			})
			totalMs += stepMs
			if semanticModel != "" {
				modelUsed = semanticModel
			} else {
				modelUsed = cfg.DirectorModel
			}
			if planErr != nil {
				return "planner_error", totalMs, modelUsed, planErr
			}
		}
		if act == nil {
			return "empty_action", totalMs, modelUsed, errors.New("empty_action_from_planner")
		}

		allEls := make([]protocol.UIElement, 0, len(obs.UIElements)+len(obs.OCRElements))
		allEls = append(allEls, obs.UIElements...)
		allEls = append(allEls, obs.OCRElements...)

		var healNote, valErr string
		act, healNote, valErr = normalizePlannedGUIAction(act, allEls)
		if healNote != "" {
			s.RecordTrace("action_healed", healNote, map[string]any{"step": step})
		}
		s.setRunning(&goal, strPtr(formatHumanStepStatus(step, maxSteps, act)))
		s.PushSessionAndHUD()

		actName, _ := act["action"].(string)
		observedStr, _ := act["observed"].(string)
		if actName == "done" {
			if !businessActionExecuted && !guideOnly && !zeroStepDoneRejected {
				rejectScreen, missing := shouldRejectZeroStepPrematureDone(rawUtterance, goal, obs)
				rejectFresh := requiresFreshBusinessAction(rawUtterance, goal)
				if rejectScreen || rejectFresh {
					zeroStepDoneRejected = true
					traceReason := "requires_fresh_business_action"
					if rejectScreen {
						traceReason = fmt.Sprintf("missing_on_screen=%q", missing)
					}
					s.RecordTrace("premature_done_rejected", traceReason, map[string]any{
						"step":                     step,
						"missing_on_screen":        missing,
						"requires_fresh_action":    rejectFresh,
						"business_action_executed": businessActionExecuted,
					})
					prevFrameHash = currHash
					prevFrontApp = obs.FrontmostApp
					prevActiveURL = obs.ActiveURL
					lastActName = actName
					detailMsg := "PREMATURE_DONE_REJECTED: 本轮仅切换窗口或等待，尚未执行任何实际操作（点击/新建/输入/计算），严禁把旧界面残留状态当成本轮已完成！请立即执行实际操作！"
					if rejectScreen {
						detailMsg = fmt.Sprintf("PREMATURE_DONE_REJECTED: 本轮仅切换窗口或等待，尚未执行任何实际操作（点击/新建/输入/计算），且屏幕实际文本中未见本轮目标关键内容%q，严禁把旧界面残留状态当成本轮已完成！请立即执行实际操作！", missing)
					}
					stepHistory = append(stepHistory, fmt.Sprintf("step %d: observed=%q action=done ok=false detail=%s",
						step, observedStr, detailMsg))
					continue
				}
			}
			summary, _ := act["summary"].(string)
			if strings.TrimSpace(summary) == "" {
				summary = "done"
			}
			if executedSteps == 1 && !snap.Working.DryRun && !lastWasHighRisk && !guideOnly && lastSingleAction != nil {
				s.saveSingleStepSkill(obs.FrontmostApp, goal, lastSingleAction, osCtx.IsSecure, snap.Working.DryRun)
			}
			completedCleanly = true
			return summary, totalMs, modelUsed, nil
		}

		if guideOnly {
			act["action"] = "annotate"
			if st, _ := act["style"].(string); strings.TrimSpace(st) == "" {
				act["style"] = "arrow_callout"
			}
			if lbl, _ := act["label"].(string); strings.TrimSpace(lbl) == "" {
				act["label"] = goal
			}
			idVal, hasID := extractFloat(act["id"])
			_, hasX := extractFloat(act["x"])
			_, hasY := extractFloat(act["y"])
			if (!hasID || idVal <= 0) && (!hasX || !hasY) {
				act["x"] = 500
				act["y"] = 220
			}
			if s.hasHostConn() {
				s.dispatchExecute(ctx, epoch, "", duplex.TierS0, act)
			}
			labelStr, _ := act["label"].(string)
			summary, _ := act["summary"].(string)
			summary = strings.TrimSpace(summary)
			completedCleanly = true
			if summary != "" && summary != strings.TrimSpace(labelStr) {
				return fmt.Sprintf("annotate: %v (%s)", act["label"], summary), totalMs, modelUsed, nil
			}
			return fmt.Sprintf("annotate: %v", act["label"]), totalMs, modelUsed, nil
		}

		if valErr != "" {
			s.RecordTrace("action_validation_rejected", valErr, map[string]any{"step": step, "action": actName})
			prevFrameHash = currHash
			prevFrontApp = obs.FrontmostApp
			prevActiveURL = obs.ActiveURL
			lastActName = actName
			stepHistory = append(stepHistory, fmt.Sprintf("step %d: observed=%q action=%s id=%v ids=%v x=%v y=%v text=%v op=%v ok=false detail=%s",
				step, observedStr, actName, act["id"], act["ids"], act["x"], act["y"], act["text"], act["op"], valErr))
			continue
		}

		if prevOK, hasPrevOK := act["prev_ok"].(bool); executedSteps > 0 && hasPrevOK {
			if !prevOK {
				failedVerifyStreak++
				if lastCoord != nil {
					alreadyDead := false
					for _, fz := range failedZones {
						if math.Abs(lastCoord.x-fz.x) <= 6 && math.Abs(lastCoord.y-fz.y) <= 6 {
							alreadyDead = true
							break
						}
					}
					if !alreadyDead {
						failedZones = append(failedZones, failedCoordZone{x: lastCoord.x, y: lastCoord.y, reason: "prev_ok=false"})
					}
				}
			} else {
				failedVerifyStreak = 0
			}
		}

		candX, candY, isPureCoord := extractCandidateCoord(act)
		if isPureCoord {
			var blockedZone *failedCoordZone
			for i := range failedZones {
				if math.Abs(candX-failedZones[i].x) <= 16 && math.Abs(candY-failedZones[i].y) <= 12 {
					blockedZone = &failedZones[i]
					break
				}
			}
			if blockedZone != nil {
				s.RecordTrace("deadzone_blocked", fmt.Sprintf("blocked (%.0f,%.0f) near failed zone (%.0f,%.0f)", candX, candY, blockedZone.x, blockedZone.y), map[string]any{
					"step":   step,
					"cand_x": candX,
					"cand_y": candY,
					"fz_x":   blockedZone.x,
					"fz_y":   blockedZone.y,
				})
				lastCoord = &coordActionRecord{action: actName, x: blockedZone.x, y: blockedZone.y, step: step}
				prevFrameHash = currHash
				prevFrontApp = obs.FrontmostApp
				prevActiveURL = obs.ActiveURL
				lastActName = actName
				executedSteps++
				stepHistory = append(stepHistory, fmt.Sprintf("step %d: observed=%q action=%s x=%.0f y=%.0f ok=false detail=BLOCKED_FAILED_COORD: 坐标(%.0f,%.0f)落入已失败死区(%.0f,%.0f)附近，已拦截未发送给宿主！请对照红色准星⊕与2x局部放大图更换坐标或改用 set_slider/hover/hotkey",
					step, observedStr, actName, candX, candY, candX, candY, blockedZone.x, blockedZone.y))
				continue
			}
		}

		if blockedURL := extractActionOpenedURL(actName, act); blockedURL != "" && openedURLs[blockedURL] >= 1 {
			const repeatURLWarn = "[URL_ALREADY_OPENED_OR_REDIRECTED: 该网址已打开过且页面可能已自动跳转/重定向，严禁再次通过 open_url 或地址栏重复输入同一网址！请立即换思路：点击当前页面可见的导航/探索/榜单入口、使用站内搜索框，或直接点击页面上最热门/最靠前的目标视频]"
			s.RecordTrace("repeat_open_url_blocked", blockedURL, map[string]any{
				"step":   step,
				"action": actName,
				"url":    blockedURL,
				"count":  openedURLs[blockedURL],
			})
			repeatOpenURLNotice = repeatURLWarn
			lastCoord = nil
			prevFrameHash = currHash
			prevFrontApp = obs.FrontmostApp
			prevActiveURL = obs.ActiveURL
			lastActName = actName
			executedSteps++
			stepHistory = append(stepHistory, fmt.Sprintf("step %d: observed=%q action=%s url=%q ok=false detail=%s",
				step, observedStr, actName, blockedURL, repeatURLWarn))
			continue
		}

		outcome := s.guardAndExecuteGUIStep(ctx, epoch, goal, obs, act, step, maxSteps)
		if outcome.highRiskArmed {
			lastWasHighRisk = true
		}
		if outcome.repeatTripped {
			return "repeat_breaker_tripped: " + outcome.repeatSig, totalMs, modelUsed, nil
		}
		if outcome.dryRunPreviewed {
			completedCleanly = true
			return fmt.Sprintf("dry_run_preview(%s): %s", actName, outcome.repeatSig), totalMs, modelUsed, nil
		}
		if outcome.highRiskCancelled {
			return "cancelled_high_risk", totalMs, modelUsed, nil
		}
		if ctxErr := ctx.Err(); ctxErr != nil {
			return "cancelled", totalMs, modelUsed, ctxErr
		}

		stepOK := outcome.stepOK
		stepDetail := outcome.stepDetail

		if !stepOK && strings.Contains(stepDetail, "stale_observation") {
			stepDetail += " [WINDOW_RESIZED_OR_MOVED: 窗口尺寸或焦点已更新，下一步将直接基于新窗口尺寸重新截图观察]"
		} else if !stepOK && s.hasHostConn() && s.Router.VisualReady() {
			if rx, hasX := extractFloat(act["x"]); hasX {
				if ry, hasY := extractFloat(act["y"]); hasY {
					if roiResp, rErr := s.HostRPC(ctx, map[string]any{
						"type":               "observe_request",
						"epoch":              epoch,
						"som_mode":           configuredSOMMode(),
						"region_union_popup": true,
						"roi_focus":          []float64{rx, ry},
					}, 4*time.Second); rErr == nil {
						var roiObs protocol.ObservationResponse
						if b, mErr := json.Marshal(roiResp); mErr == nil {
							_ = json.Unmarshal(b, &roiObs)
						}
						if roiObs.FrontmostApp == "" {
							roiObs.FrontmostApp = obs.FrontmostApp
						}
						if roiObs.FrontmostPID == 0 {
							roiObs.FrontmostPID = obs.FrontmostPID
						}
						if roiObs.ObservationEpoch == 0 {
							roiObs.ObservationEpoch = obs.ObservationEpoch
						}
						mainB64 := roiObs.ScreenshotB64
						if mainB64 == "" {
							mainB64 = obs.ScreenshotB64
						}
						roiUI := roiObs.UIElements
						if len(roiUI) > 80 {
							roiUI = roiUI[:80]
						}
						roiOCR := roiObs.OCRElements
						if len(roiOCR) > 40 {
							roiOCR = roiOCR[:40]
						}
						roiApps := roiObs.InstalledApps
						if len(roiApps) == 0 {
							roiApps = obs.InstalledApps
						}
						if len(roiApps) == 0 {
							roiApps = s.getInstalledApps()
						}
						if retryAct, rvms, rModel, rerr := s.Router.StreamVisualActionWithModel(ctx, modelclient.VisualRequest{
							Goal:          goal + " (2x Retina ROI retry)",
							PriorGoal:     inheritedPriorGoal,
							RawUtterance:  rawUtterance,
							FrontmostApp:  roiObs.FrontmostApp,
							WindowTitle:   roiObs.WindowTitle,
							ActiveURL:     roiObs.ActiveURL,
							InstalledApps: roiApps,
							ScreenshotB64: mainB64,
							ROIB64:        roiObs.ROIB64,
							UIElements:    roiUI,
							OCRElements:   roiOCR,
							StepHistory:   stepHistory,
							VisualDiff:    "2x_retina_roi_retry",
							GuideOnly:     false,
						}, nil); rerr == nil && retryAct != nil {
							totalMs += rvms
							if rModel != "" {
								modelUsed = rModel
							}
							allRoiEls := make([]protocol.UIElement, 0, len(roiObs.UIElements)+len(roiObs.OCRElements))
							allRoiEls = append(allRoiEls, roiObs.UIElements...)
							allRoiEls = append(allRoiEls, roiObs.OCRElements...)
							retryAct, _, retryValErr := normalizePlannedGUIAction(retryAct, allRoiEls)
							if retryValErr != "" {
								stepDetail = retryValErr
							} else {
								retryOut := s.guardAndExecuteGUIStep(ctx, epoch, goal, roiObs, retryAct, step, maxSteps)
								if retryOut.highRiskArmed {
									lastWasHighRisk = true
								}
								if retryOut.repeatTripped {
									return "repeat_breaker_tripped: " + retryOut.repeatSig, totalMs, modelUsed, nil
								}
								if retryOut.dryRunPreviewed {
									completedCleanly = true
									return fmt.Sprintf("dry_run_preview(%v): %s", retryAct["action"], retryOut.repeatSig), totalMs, modelUsed, nil
								}
								if retryOut.highRiskCancelled {
									return "cancelled_high_risk", totalMs, modelUsed, nil
								}
								act = retryAct
								actName, _ = act["action"].(string)
								observedStr, _ = act["observed"].(string)
								stepOK = retryOut.stepOK
								stepDetail = retryOut.stepDetail
							}
						}
					}
				}
			}
		}

		prevFrameHash = currHash
		prevFrontApp = obs.FrontmostApp
		prevActiveURL = obs.ActiveURL
		lastActName = actName
		executedSteps++
		if stepOK && actName != "" && actName != "open_app" && actName != "wait" && actName != "hover" {
			businessActionExecuted = true
		}
		lastSingleAction = act
		if stepOK {
			if openedURL := extractActionOpenedURL(actName, act); openedURL != "" {
				openedURLs[openedURL]++
			}
		}
		if actName == "click" && stepOK {
			if matchedEl := findSmallestElementAt(obs.UIElements, candX, candY); matchedEl != nil {
				stepDetail += fmt.Sprintf(" [hit_ui=#%d %s %q at (%d,%d)]", matchedEl.ID, matchedEl.Role, matchedEl.Text, matchedEl.X, matchedEl.Y)
			}
		}
		if actName == "click" || actName == "set_slider" {
			lx, ly := candX, candY
			if outcome.hasExecXY {
				lx, ly = outcome.execX, outcome.execY
			}
			if isPureCoord || outcome.hasExecXY {
				lastCoord = &coordActionRecord{action: actName, x: lx, y: ly, step: step}
			}
		} else if actName == "open_url" || actName == "open_app" || actName == "hotkey" || actName == "type_text" || actName == "wait" || actName == "scroll" {
			lastCoord = nil
		}
		stepHistory = append(stepHistory, fmt.Sprintf("step %d: observed=%q action=%s id=%v ids=%v x=%v y=%v text=%v op=%v ok=%v detail=%s",
			step, observedStr, actName, act["id"], act["ids"], act["x"], act["y"], act["text"], act["op"], stepOK, stepDetail))
	}

	if executedSteps == 1 && !snap.Working.DryRun && !lastWasHighRisk && !guideOnly && lastSingleAction != nil {
		s.saveSingleStepSkill(osCtx.FrontmostApp, goal, lastSingleAction, osCtx.IsSecure, snap.Working.DryRun)
	}
	if len(stepHistory) > 0 {
		return stepHistory[len(stepHistory)-1], totalMs, modelUsed, nil
	}
	return "max_steps_reached", totalMs, modelUsed, nil
}

func normalizeOpenedURL(raw string) string {
	return strings.TrimRight(strings.TrimSpace(raw), "/")
}

func extractActionOpenedURL(actName string, act map[string]any) string {
	switch actName {
	case "open_url":
		return normalizeOpenedURL(asString(act["url"]))
	case "type_text":
		normTypedURL := normalizeOpenedURL(asString(act["text"]))
		lower := strings.ToLower(normTypedURL)
		if strings.HasPrefix(lower, "http://") || strings.HasPrefix(lower, "https://") {
			return normTypedURL
		}
	}
	return ""
}

type guardedStepOutcome struct {
	stepOK            bool
	stepDetail        string
	repeatTripped     bool
	repeatSig         string
	dryRunPreviewed   bool
	highRiskArmed     bool
	highRiskCancelled bool
	execX, execY      float64
	hasExecXY         bool
}

func (s *Server) saveSingleStepSkill(app, goal string, act map[string]any, osSecure, dryRun bool) {
	allowSec, _ := act["allow_secure"].(bool)
	s.Fastpath.SaveSkill(app, goal, act, osSecure || allowSec, dryRun)
}

func (s *Server) guardAndExecuteGUIStep(
	ctx context.Context,
	sessionEpoch uint64,
	goal string,
	obs protocol.ObservationResponse,
	act map[string]any,
	step, maxSteps int,
) guardedStepOutcome {
	snap := s.Kernel.Snapshot()
	allEls := make([]protocol.UIElement, 0, len(obs.UIElements)+len(obs.OCRElements))
	allEls = append(allEls, obs.UIElements...)
	allEls = append(allEls, obs.OCRElements...)

	actName, _ := act["action"].(string)
	sig := buildActionSignature(act)
	repeatLimit := 3
	if isSingleDigitClickID(act, allEls) {
		repeatLimit = 6
	} else if actName == "scroll" || actName == "scroll_until" {
		repeatLimit = 8
	}
	if tripped, cnt := s.Guard.CheckRepeatBreakerWithLimit(sig, repeatLimit); tripped {
		s.RecordTrace("repeat_breaker", fmt.Sprintf("tripped after %d repeats: %s", cnt, sig), nil)
		return guardedStepOutcome{repeatTripped: true, repeatSig: sig}
	}

	if snap.Working.DryRun {
		s.sendDryRunPreview(ctx, sessionEpoch, act, allEls)
		return guardedStepOutcome{dryRunPreviewed: true, repeatSig: sig}
	}

	out := guardedStepOutcome{stepOK: true, stepDetail: actName}
	if isHighRisk, riskReason := guard.ClassifyHighRiskActionForApp(act, allEls, goal, obs.FrontmostApp); isHighRisk {
		out.highRiskArmed = true
		confirmID := s.nextReqID("confirm")
		desc := fmt.Sprintf("高危操作确认: %s (%s)", goal, riskReason)
		ch := s.Guard.ArmConfirmation(confirmID, desc, obs.FrontmostPID, obs.ObservationEpoch, sessionEpoch)
		_ = s.sendWS(map[string]any{"type": "feedback_sound", "kind": "confirm"})
		_ = s.sendWS(map[string]any{"type": "voice_say", "text": "请确认是否执行：" + riskReason})
		if elMap := findPreviewElementMap(act, allEls); elMap != nil {
			_ = s.sendWS(map[string]any{
				"type":     "preview_box",
				"color":    "red",
				"duration": 10.0,
				"element":  elMap,
			})
		}
		s.PushSessionAndHUD()

		confirmTO := s.ConfirmTimeout
		if confirmTO <= 0 {
			confirmTO = 15 * time.Second
		}
		approved, awaitErr := s.Guard.WaitConfirmation(ctx, confirmID, ch, confirmTO)
		s.PushSessionAndHUD()
		if awaitErr != nil || !approved {
			s.RecordTrace("high_risk_cancelled", riskReason, map[string]any{"approved": approved, "err": fmt.Sprint(awaitErr)})
			out.highRiskCancelled = true
			out.stepOK = false
			return out
		}
	}

	s.setRunning(&goal, strPtr(formatHumanStepStatus(step, maxSteps, act)))
	s.PushSessionAndHUD()

	if actName == "browser_control" {
		if s.hasHostConn() {
			bcResp, bcErr := s.HostRPC(ctx, map[string]any{
				"type":       "browser_control",
				"request_id": s.nextReqID("bc"),
				"op":         act["op"],
				"app":        obs.FrontmostApp,
				"pid":        obs.FrontmostPID,
				"url":        act["url"],
				"js":         act["js"],
			}, 5*time.Second)
			if bcErr != nil {
				out.stepOK = false
				out.stepDetail = bcErr.Error()
			} else if res, ok := bcResp["result"].(map[string]any); ok {
				if okFlag, has := res["ok"].(bool); has {
					out.stepOK = okFlag
				}
				out.stepDetail = formatBrowserControlDetail(res, actName)
			}
		}
		return out
	}

	if s.hasHostConn() {
		if isMutatingReActAction(act) {
			if _, has := act["wait_settle"]; !has {
				act["wait_settle"] = true
			}
		}
		execResp := s.dispatchExecute(ctx, sessionEpoch, "", duplex.ClassifySpeculativeTier(act), act)
		if execResp == nil {
			out.stepOK = false
			out.stepDetail = "rpc_nil"
		} else if res, ok := execResp["result"].(map[string]any); ok {
			if okFlag, has := res["ok"].(bool); has {
				out.stepOK = okFlag
			}
			if d, _ := res["detail"].(string); d != "" {
				out.stepDetail = d
			} else if eStr, _ := res["error"].(string); eStr != "" {
				out.stepDetail = eStr
			}
			if rx, okX := extractFloat(res["x"]); okX {
				if ry, okY := extractFloat(res["y"]); okY {
					out.execX = rx
					out.execY = ry
					out.hasExecXY = true
				}
			}
		}
	}
	return out
}

func formatBrowserControlDetail(res map[string]any, fallback string) string {
	var parts []string
	if d, _ := res["detail"].(string); strings.TrimSpace(d) != "" {
		parts = append(parts, "detail="+d)
	}
	if eStr, _ := res["error"].(string); strings.TrimSpace(eStr) != "" {
		parts = append(parts, "error="+eStr)
	}
	if u, _ := res["url"].(string); strings.TrimSpace(u) != "" {
		parts = append(parts, "url="+u)
	}
	if rVal, exists := res["result"]; exists && rVal != nil {
		if rs := compactValue(rVal, 300); rs != "" {
			parts = append(parts, "result="+rs)
		}
	}
	if domVal, exists := res["dom"]; exists && domVal != nil {
		if ds := compactValue(domVal, 600); ds != "" {
			parts = append(parts, "dom="+ds)
		}
	}
	if len(parts) == 0 {
		return fallback
	}
	return strings.Join(parts, "; ")
}

func compactValue(v any, maxRunes int) string {
	var s string
	switch tv := v.(type) {
	case string:
		s = strings.TrimSpace(tv)
	default:
		if b, err := json.Marshal(tv); err == nil {
			s = string(b)
		}
	}
	if s == "" {
		return ""
	}
	r := []rune(s)
	if len(r) > maxRunes {
		return string(r[:maxRunes]) + "..."
	}
	return s
}

func (s *Server) sendDryRunPreview(ctx context.Context, epoch uint64, act map[string]any, elements []protocol.UIElement) {
	actName, _ := act["action"].(string)
	elMap := findPreviewElementMap(act, elements)
	if s.hasHostConn() {
		if elMap != nil {
			_ = s.sendWS(map[string]any{
				"type":     "preview_box",
				"color":    "cyan",
				"duration": 2.5,
				"element":  elMap,
			})
		}
		ann := map[string]any{
			"action":   "annotate",
			"label":    fmt.Sprintf("[Dry-Run] %s", actName),
			"style":    "box",
			"duration": 2.5,
		}
		if idVal, ok := act["id"]; ok {
			ann["id"] = idVal
		}
		if xVal, ok := act["x"]; ok {
			ann["x"] = xVal
		}
		if yVal, ok := act["y"]; ok {
			ann["y"] = yVal
		}
		s.dispatchExecute(ctx, epoch, "", duplex.TierS0, ann)
	}
	s.RecordTrace("dry_run_preview", actName, map[string]any{"action": act})
}

func findPreviewElementMap(act map[string]any, elements []protocol.UIElement) map[string]any {
	targetIDInt := 0
	if targetID, ok := extractFloat(act["id"]); ok && int(targetID) > 0 {
		targetIDInt = int(targetID)
	} else {
		switch ids := act["ids"].(type) {
		case []int:
			if len(ids) > 0 && ids[0] > 0 {
				targetIDInt = ids[0]
			}
		case []float64:
			if len(ids) > 0 && int(ids[0]) > 0 {
				targetIDInt = int(ids[0])
			}
		case []any:
			if len(ids) > 0 {
				if first, ok := extractFloat(ids[0]); ok && int(first) > 0 {
					targetIDInt = int(first)
				}
			}
		}
	}
	if targetIDInt > 0 {
		for _, el := range elements {
			if el.ID == targetIDInt {
				return map[string]any{
					"id":     el.ID,
					"source": el.Source,
					"role":   el.Role,
					"text":   el.Text,
					"x":      el.X,
					"y":      el.Y,
					"w":      el.W,
					"h":      el.H,
				}
			}
		}
	}
	if rx, okX := extractFloat(act["x"]); okX {
		if ry, okY := extractFloat(act["y"]); okY {
			lbl, _ := act["text"].(string)
			return map[string]any{
				"id":     0,
				"source": "semantic",
				"role":   "button",
				"text":   lbl,
				"x":      int(rx),
				"y":      int(ry),
				"w":      80,
				"h":      36,
			}
		}
	}
	return nil
}

func extractFloat(v any) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	case int32:
		return float64(n), true
	default:
		return 0, false
	}
}

func buildActionSignature(act map[string]any) string {
	return fmt.Sprintf("%v|id=%v|ids=%v|x=%v|y=%v|x1=%v|x2=%v|pct=%v|text=%v|keys=%v|op=%v|url=%v|q=%v",
		act["action"], act["id"], act["ids"], act["x"], act["y"], act["x1"], act["x2"], act["percent"], act["text"], act["keys"], act["op"], act["url"], act["query"])
}

func isSingleDigitClickID(act map[string]any, elements []protocol.UIElement) bool {
	actName, _ := act["action"].(string)
	if actName != "click_id" {
		return false
	}
	idFloat, ok := extractFloat(act["id"])
	if !ok || int(idFloat) <= 0 {
		return false
	}
	targetID := int(idFloat)
	for _, el := range elements {
		if el.ID == targetID {
			t := strings.TrimSpace(el.Text)
			return len(t) == 1 && t[0] >= '0' && t[0] <= '9'
		}
	}
	return false
}

func (s *Server) dispatchExecute(ctx context.Context, epoch uint64, txID, tier string, action map[string]any) map[string]any {
	msg := map[string]any{
		"type":       "execute_action",
		"request_id": s.nextReqID("exec"),
		"epoch":      epoch,
		"spec_tier":  tier,
		"action":     action,
	}
	if txID != "" {
		msg["tx_id"] = txID
	}
	rpcTimeout := 4 * time.Second
	if actName, _ := action["action"].(string); actName == "click_sequence" {
		rpcTimeout = 8 * time.Second
	} else if actName == "wait" {
		rpcTimeout = 6 * time.Second
	}
	resp, err := s.HostRPC(ctx, msg, rpcTimeout)
	if err != nil {
		s.RecordTrace("execute_rpc_error", err.Error(), nil)
		return nil
	}
	if res, ok := resp["result"].(map[string]any); ok {
		if errStr, _ := res["error"].(string); errStr != "" {
			s.RecordTrace("execute_error", errStr, map[string]any{"tier": tier})
		}
		if anc, ok := res["anchor"].(map[string]any); ok {
			pidF, _ := anc["pid"].(float64)
			gcF, _ := anc["grapheme_count"].(float64)
			ulF, _ := anc["utf16_len"].(float64)
			txt, _ := action["text"].(string)
			s.Kernel.SetLastAnchor(session.AnchorState{
				PID:           int32(pidF),
				InjectedText:  txt,
				GraphemeCount: int(gcF),
				UTF16Len:      int(ulF),
				Timestamp:     float64(time.Now().UnixMilli()) / 1000.0,
			})
		}
	}
	return resp
}

func (s *Server) saveTask(t TaskRecord) {
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	s.tasks = append(s.tasks, t)
	if len(s.tasks) > 50 {
		s.tasks = s.tasks[len(s.tasks)-50:]
	}
}

func (s *Server) recordDirectorLatency(ms int64) {
	if ms <= 0 {
		return
	}
	s.stateMu.Lock()
	defer s.stateMu.Unlock()
	s.dirLatMs = append(s.dirLatMs, ms)
	if len(s.dirLatMs) > 200 {
		s.dirLatMs = s.dirLatMs[len(s.dirLatMs)-200:]
	}
}

func percentile(vals []int64, p float64) int64 {
	if len(vals) == 0 {
		return 0
	}
	cp := make([]int64, len(vals))
	copy(cp, vals)
	sort.Slice(cp, func(i, j int) bool { return cp[i] < cp[j] })
	idx := int(float64(len(cp)-1) * p)
	return cp[idx]
}

func (s *Server) RecheckConfirmTarget(ctx context.Context, expectedPID int32, expectedEpoch uint64) (bool, string) {
	if !s.hasHostConn() {
		return true, "skipped"
	}
	resp, err := s.HostRPC(ctx, map[string]any{
		"type":           "validate_target",
		"expected_pid":   expectedPID,
		"expected_epoch": expectedEpoch,
	}, 2*time.Second)
	if err != nil {
		return false, "recheck_failed: " + err.Error()
	}
	valid, reason := guard.ParseValidateTargetResult(resp)
	if valid {
		return true, "ok"
	}
	return false, reason
}

// --- REST Handlers ---

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

func (s *Server) handleStatus(w http.ResponseWriter, r *http.Request) {
	snap := s.Kernel.Snapshot()
	s.stateMu.RLock()
	hist := make([]TaskRecord, len(s.tasks))
	copy(hist, s.tasks)
	rt := s.runningTask
	s.stateMu.RUnlock()
	visualStatus := "ax_ocr_semantic_standby"
	visualEnabled := "auto"
	blockedModels := modelclient.BlockedModels()
	if s.Router != nil {
		cfg := s.Router.GetConfig()
		visualStatus = s.Router.VisualModuleStatus()
		visualEnabled = cfg.VisualEnabled
		blockedModels = s.Router.BlockedModels()
	}
	var pendingConfirmation any
	if s.Guard.HasPendingConfirm() {
		_, desc, _, _ := s.Guard.PendingConfirm()
		pendingConfirmation = desc
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":                   true,
		"host_connected":       s.hasHostConn(),
		"session_id":           snap.SessionID,
		"epoch":                snap.Epoch,
		"session_mode":         snap.Working.Mode,
		"active_app":           snap.Working.ActiveApp,
		"doc_title":            snap.Working.DocTitle,
		"timeline_count":       len(snap.Timeline),
		"running_task":         rt,
		"completed_history":    hist,
		"pending_confirmation": pendingConfirmation,
		"cursorless":           snap.Working.Cursorless,
		"dry_run":              snap.Working.DryRun,
		"continuous_execution": snap.Working.ContinuousExecution,
		"speed_profile":        snap.Working.SpeedProfile,
		"voice_engine":         snap.Working.VoiceEngine,
		"visual_module_status": visualStatus,
		"visual_enabled":       visualEnabled,
		"blocked_models":       blockedModels,
	})
}

func (s *Server) handleEnqueue(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body struct {
		Instruction string `json:"instruction"`
		Source      string `json:"source"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || strings.TrimSpace(body.Instruction) == "" {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "instruction required"})
		return
	}
	if body.Source == "" {
		body.Source = "http"
	}
	task, err := s.ProcessUtterance(r.Context(), body.Instruction, body.Source, s.hasHostConn())
	if err != nil {
		writeJSON(w, http.StatusBadGateway, map[string]any{"ok": false, "error": redact.Text(err.Error()), "task": task})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "task": task})
}

func (s *Server) handleStop(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body struct {
		Reason string `json:"reason"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	if body.Reason == "" {
		body.Reason = "http_stop"
	}
	s.cancelActiveGUILoop(body.Reason, true)
	ep := s.Kernel.BumpEpoch(body.Reason)
	_ = s.sendWS(map[string]any{"type": "abort_execution", "epoch": ep})
	s.setRunning(nil, nil)
	s.Guard.ClearPendingConfirm()
	s.PushSessionAndHUD()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "epoch": ep})
}

func (s *Server) handleConfirm(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body struct {
		Approved bool `json:"approved"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	id, _, pid, obsEpoch, sessEpoch := s.Guard.PendingConfirmFull()
	if id == "" {
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "detail": "no_pending_confirmation"})
		return
	}
	if !body.Approved {
		_ = s.Guard.ResolveConfirmation(id, false)
		s.PushSessionAndHUD()
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "approved": false})
		return
	}
	if sessEpoch != 0 && s.Kernel.Epoch() != sessEpoch {
		_ = s.Guard.ResolveConfirmation(id, false)
		s.PushSessionAndHUD()
		writeJSON(w, http.StatusConflict, map[string]any{"ok": false, "error": "target_drifted: session_epoch_drifted"})
		return
	}
	ok, reason := s.RecheckConfirmTarget(r.Context(), pid, obsEpoch)
	if !ok {
		_ = s.Guard.ResolveConfirmation(id, false)
		s.PushSessionAndHUD()
		writeJSON(w, http.StatusConflict, map[string]any{"ok": false, "error": "target_drifted: " + reason})
		return
	}
	if !s.Guard.ResolveConfirmation(id, true) {
		writeJSON(w, http.StatusConflict, map[string]any{"ok": false, "error": "confirmation_already_resolved"})
		return
	}
	s.PushSessionAndHUD()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "approved": true, "recheck": reason})
}

func (s *Server) applyModeMap(m map[string]any) {
	var c, d, cont *bool
	if v, ok := m["cursorless"].(bool); ok {
		c = &v
	}
	if v, ok := m["dry_run"].(bool); ok {
		d = &v
	}
	if v, ok := m["continuous_execution"].(bool); ok {
		cont = &v
	}
	ve, _ := m["voice_engine"].(string)
	s.Kernel.SetToggles(c, d, cont, ve)
	if sp, ok := m["speed_profile"].(string); ok && sp != "" {
		s.Kernel.SetSpeedProfile(sp)
	}
	if sm, ok := m["session_mode"].(string); ok && sm != "" {
		s.Kernel.SetMode(sm)
	}
	s.PushSessionAndHUD()
}

func (s *Server) handleMode(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body map[string]any
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid json"})
		return
	}
	s.applyModeMap(body)
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "working": s.Kernel.Snapshot().Working})
}

func (s *Server) handleMetrics(w http.ResponseWriter, r *http.Request) {
	s.stateMu.RLock()
	lats := append([]int64(nil), s.dirLatMs...)
	s.stateMu.RUnlock()
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":              true,
		"director_p50_ms": percentile(lats, 0.50),
		"director_p95_ms": percentile(lats, 0.95),
		"director_count":  len(lats),
		"total_turns":     s.totalTurns.Load(),
		"skill_hits":      s.skillHits.Load(),
		"openai_calls":    s.openaiCalls.Load(),
		"epoch":           s.Kernel.Epoch(),
	})
}

func (s *Server) handleTraces(w http.ResponseWriter, r *http.Request) {
	s.stateMu.RLock()
	out := make([]TraceEvent, len(s.traces))
	copy(out, s.traces)
	s.stateMu.RUnlock()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "traces": out})
}

func (s *Server) handleSkills(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "skills": s.Fastpath.ListSkills()})
	case http.MethodPost:
		var body struct {
			App         string         `json:"app"`
			Goal        string         `json:"goal"`
			Action      map[string]any `json:"action"`
			SecureInput bool           `json:"secure_input"`
			DryRun      bool           `json:"dry_run"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid json"})
			return
		}
		saved := s.Fastpath.SaveSkill(body.App, body.Goal, body.Action, body.SecureInput, body.DryRun)
		writeJSON(w, http.StatusOK, map[string]any{"ok": saved})
	case http.MethodDelete:
		s.Fastpath.DeleteSkill(r.URL.Query().Get("app"), r.URL.Query().Get("goal"))
		writeJSON(w, http.StatusOK, map[string]any{"ok": true})
	default:
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
	}
}

func (s *Server) handleAppNotes(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "notes": s.Notes.List()})
	case http.MethodPost:
		var body struct {
			App  string `json:"app"`
			Note string `json:"note"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid json"})
			return
		}
		list, err := s.Notes.Add(body.App, body.Note)
		if err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "app": body.App, "notes": list})
	case http.MethodDelete:
		app := r.URL.Query().Get("app")
		idxStr := r.URL.Query().Get("index")
		if app == "" {
			_ = s.Notes.Clear()
			writeJSON(w, http.StatusOK, map[string]any{"ok": true, "notes": map[string][]string{}})
			return
		}
		if idxStr != "" {
			idx, err := strconv.Atoi(idxStr)
			if err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid index"})
				return
			}
			if err := s.Notes.DeleteByIndex(app, idx); err != nil {
				writeJSON(w, http.StatusBadRequest, map[string]any{"error": err.Error()})
				return
			}
		} else {
			_ = s.Notes.Delete(app, r.URL.Query().Get("note"))
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "notes": s.Notes.List()})
	default:
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
	}
}

func (s *Server) handleObserve(w http.ResponseWriter, r *http.Request) {
	incImg := r.URL.Query().Get("include_image") == "1"
	if s.hasHostConn() {
		resp, err := s.HostRPC(r.Context(), map[string]any{
			"type":     "observe_request",
			"som_mode": configuredSOMMode(),
		}, 4*time.Second)
		if err == nil {
			if !incImg {
				delete(resp, "screenshot_b64")
				delete(resp, "roi_b64")
			}
			writeJSON(w, http.StatusOK, resp)
			return
		}
	}
	s.stateMu.RLock()
	last := s.lastObs
	s.stateMu.RUnlock()
	if last == nil {
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":            true,
			"frontmost_app": s.Kernel.Snapshot().LastOSContext.FrontmostApp,
			"ui_elements":   []any{},
			"ocr_elements":  []any{},
		})
		return
	}
	cp := *last
	if !incImg {
		cp.ScreenshotB64 = ""
		cp.ROIB64 = ""
	}
	writeJSON(w, http.StatusOK, cp)
}

func isLoopbackRemoteAddr(remoteAddr string) bool {
	host, _, err := net.SplitHostPort(strings.TrimSpace(remoteAddr))
	if err != nil {
		host = strings.Trim(strings.TrimSpace(remoteAddr), "[]")
	}
	ip := net.ParseIP(host)
	return ip != nil && ip.IsLoopback()
}

func (s *Server) handleDebugAX(w http.ResponseWriter, r *http.Request) {
	if !isLoopbackRemoteAddr(r.RemoteAddr) {
		writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": "loopback_only"})
		return
	}
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body map[string]any
	if err := json.NewDecoder(io.LimitReader(r.Body, 16*1024)).Decode(&body); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "invalid json"})
		return
	}
	act, _ := body["action"].(string)
	if act != "ax_read_value" && act != "ax_select_range" {
		writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "only ax_read_value and ax_select_range are allowed"})
		return
	}
	if !s.hasHostConn() {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{"ok": false, "error": "host_not_connected"})
		return
	}
	resp, err := s.HostRPC(r.Context(), map[string]any{
		"type":       "execute_action",
		"request_id": s.nextReqID("ax"),
		"epoch":      s.Kernel.Epoch(),
		"action":     body,
	}, 4*time.Second)
	if err != nil {
		writeJSON(w, http.StatusBadGateway, map[string]any{"ok": false, "error": redact.Text(err.Error())})
		return
	}
	if res, ok := resp["result"].(map[string]any); ok {
		writeJSON(w, http.StatusOK, res)
		return
	}
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handleVLMConfig(w http.ResponseWriter, r *http.Request) {
	if s.Router == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{"error": "router not configured"})
		return
	}
	switch r.Method {
	case http.MethodGet:
		cfg := s.Router.GetConfig()
		profiles, activeID := s.Router.Profiles()
		writeJSON(w, http.StatusOK, map[string]any{
			"ok":                   true,
			"backend":              cfg.Backend,
			"url":                  cfg.DirectorURL,
			"director_url":         cfg.DirectorURL,
			"director_model":       cfg.DirectorModel,
			"composer_url":         cfg.ComposerURL,
			"composer_model":       cfg.ComposerModel,
			"visual_url":           cfg.VisualURL,
			"visual_model":         cfg.VisualModel,
			"visual_enabled":       cfg.VisualEnabled,
			"visual_explicit_url":  cfg.VisualExplicitURL,
			"visual_module_status": s.Router.VisualModuleStatus(),
			"visual_ready":         s.Router.VisualReady(),
			"blocked_models":       s.Router.BlockedModels(),
			"has_api_key":          cfg.HasAPIKey,
			"api_key_masked":       cfg.APIKeyMasked,
			"active_profile_id":    activeID,
			"profiles":             profiles,
		})
	case http.MethodPost:
		var body struct {
			Backend       string  `json:"backend"`
			URL           string  `json:"url"`
			DirectorURL   string  `json:"director_url"`
			DirectorModel string  `json:"director_model"`
			ComposerURL   string  `json:"composer_url"`
			ComposerModel string  `json:"composer_model"`
			VisualURL     *string `json:"visual_url"`
			VisualModel   string  `json:"visual_model"`
			VisualEnabled string  `json:"visual_enabled"`
			APIKey        string  `json:"api_key"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 16*1024)).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid json"})
			return
		}
		if !modelclient.IsValidVisualEnabled(body.VisualEnabled) {
			writeJSON(w, http.StatusBadRequest, map[string]any{"ok": false, "error": "invalid visual_enabled: must be auto, enabled, or disabled"})
			return
		}
		dURL := body.DirectorURL
		if dURL == "" {
			dURL = body.URL
		}
		vURL := ""
		if body.VisualURL != nil {
			vURL = strings.TrimSpace(*body.VisualURL)
		}
		next := modelclient.Config{
			Backend:       body.Backend,
			DirectorURL:   dURL,
			DirectorModel: body.DirectorModel,
			ComposerURL:   body.ComposerURL,
			ComposerModel: body.ComposerModel,
			VisualURL:     vURL,
			VisualModel:   body.VisualModel,
			VisualEnabled: body.VisualEnabled,
			APIKey:        body.APIKey,
		}
		if err := s.Router.UpdateConfig(next); err != nil {
			code := http.StatusBadRequest
			if errors.Is(err, modelclient.ErrOpenAIOfficialBlocked) {
				code = http.StatusForbidden
			}
			writeJSON(w, code, map[string]any{"ok": false, "error": redact.Text(err.Error())})
			return
		}
		if body.VisualURL != nil && strings.TrimSpace(*body.VisualURL) == "" {
			s.Router.ClearExternalVisualURL()
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "config": s.Router.GetConfig()})
	default:
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
	}
}

func (s *Server) handleVLMConfigTest(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost || s.Router == nil {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body struct {
		URL    string `json:"url"`
		Model  string `json:"model"`
		APIKey string `json:"api_key"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	if body.URL == "" {
		body.URL = s.Router.GetConfig().DirectorURL
	}
	if body.Model == "" {
		body.Model = s.Router.GetConfig().DirectorModel
	}
	res, err := s.Router.TestConnection(r.Context(), body.URL, body.Model, body.APIKey)
	if err != nil {
		code := http.StatusBadGateway
		if errors.Is(err, modelclient.ErrOpenAIOfficialBlocked) {
			code = http.StatusForbidden
		} else if errors.Is(err, modelclient.ErrUnusableVisualModel) {
			code = http.StatusBadRequest
		}
		writeJSON(w, code, map[string]any{"ok": false, "error": redact.Text(err.Error())})
		return
	}
	writeJSON(w, http.StatusOK, res)
}

func (s *Server) handleVLMProfileDelete(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodDelete || s.Router == nil {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	id := strings.TrimPrefix(r.URL.Path, "/vlm-config/profiles/")
	if id == "" || !s.Router.DeleteProfile(id) {
		writeJSON(w, http.StatusNotFound, map[string]any{"ok": false, "error": "profile not found"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "deleted": id})
}

func (s *Server) handleSession(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "session": s.Kernel.Snapshot()})
}

func (s *Server) handleSessionReset(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body struct {
		ClearPreferences bool `json:"clear_preferences"`
		ClearSkills      bool `json:"clear_skills"`
	}
	_ = json.NewDecoder(r.Body).Decode(&body)
	s.cancelActiveGUILoop("http_session_reset", true)
	s.Kernel.ResetMemory(body.ClearPreferences)
	if body.ClearSkills {
		s.Fastpath.DeleteSkill("", "")
	}
	if s.hasHostConn() {
		_ = s.sendWS(map[string]any{"type": "commit_utterance"})
	}
	s.PushSessionAndHUD()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "session": s.Kernel.Snapshot()})
}

func (s *Server) handleSessionMode(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
		return
	}
	var body struct {
		Mode string `json:"mode"`
	}
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil || body.Mode == "" {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "mode required"})
		return
	}
	s.Kernel.SetMode(body.Mode)
	s.PushSessionAndHUD()
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "mode": body.Mode})
}

func (s *Server) handlePreferences(w http.ResponseWriter, r *http.Request) {
	switch r.Method {
	case http.MethodGet:
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "custom_instructions": s.Kernel.Preferences()})
	case http.MethodPost:
		var body struct {
			Instruction string `json:"instruction"`
		}
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid json"})
			return
		}
		list, err := s.Kernel.AddPreference(body.Instruction)
		if err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": err.Error()})
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "custom_instructions": list})
	case http.MethodDelete:
		list := s.Kernel.DeletePreference(r.URL.Query().Get("instruction"))
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "custom_instructions": list})
	default:
		writeJSON(w, http.StatusMethodNotAllowed, map[string]any{"error": "method not allowed"})
	}
}

func strPtr(s string) *string { return &s }

func FindRepoEnv(startDir string) string {
	candidates := []string{
		filepath.Join(startDir, ".env"),
		filepath.Join(filepath.Dir(startDir), ".env"),
	}
	for _, c := range candidates {
		if _, err := os.Stat(c); err == nil {
			return c
		}
	}
	return filepath.Join(startDir, ".env")
}
