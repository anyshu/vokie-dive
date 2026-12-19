package gateway

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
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

var reMidClauseRollback = regexp.MustCompile(`^(.*?)(?:…+|\.{2,}|,|，|\s)+(?:算了|别开|不要开|不对|换成)[^，,。!！]*?(打开.+)$`)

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

	stateMu     sync.RWMutex
	runningTask *string
	stepText    *string
	tasks       []TaskRecord
	traces      []TraceEvent
	dirLatMs    []int64
	skillHits   atomic.Int64
	openaiCalls atomic.Int64
	totalTurns  atomic.Int64
	lastObs     *protocol.ObservationResponse
}

type Options struct {
	DataDir string
	Router  *modelclient.Router
	JevURL  string
	TTL     time.Duration
}

func NewServer(opts Options) *Server {
	dataDir := opts.DataDir
	if dataDir == "" {
		dataDir = "."
	}
	return &Server{
		Kernel: session.NewKernel(session.Options{
			SessionPath: filepath.Join(dataDir, ".live_session.json"),
			PrefsPath:   filepath.Join(dataDir, ".skydive_preferences.json"),
			TTL:         opts.TTL,
		}),
		Notes:      appnotes.NewStore(filepath.Join(dataDir, ".app_notes.json")),
		Fastpath:   fastpath.NewEngine(),
		Duplex:     duplex.NewScheduler(),
		Guard:      guard.New(),
		Router:     opts.Router,
		jevURL:     strings.TrimRight(opts.JevURL, "/"),
		httpClient: &http.Client{Timeout: 4 * time.Second},
		pending:    make(map[string]chan map[string]any),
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
		s.RecordTrace("human_yield_start", reason, map[string]any{"cursor_xy": xy})
		s.PushSessionAndHUD()

	case "emergency_stop":
		reason, _ := msg["reason"].(string)
		s.Kernel.BumpEpoch("emergency_stop:" + reason)
		s.setRunning(nil, nil)
		s.Guard.ClearPendingConfirm()
		s.RecordTrace("emergency_stop", reason, nil)
		s.PushSessionAndHUD()

	case "instant_executed":
		txt, _ := msg["text"].(string)
		lbl, _ := msg["label"].(string)
		s.Kernel.RecordTurn("action", fmt.Sprintf("%s -> %s", txt, lbl), "instant")

	case "set_mode":
		s.applyModeMap(msg)

	case "reset_memory":
		s.Kernel.ResetMemory(false)
		s.RecordTrace("session_reset", "ws reset_memory", nil)
		s.PushSessionAndHUD()

	case "user_text_turn":
		text, _ := msg["text"].(string)
		if strings.TrimSpace(text) != "" {
			go func() {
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
			s.RecordTrace("echo_suppressed", text, nil)
			return
		}
		if !isFinal {
			// Engage Stage 1 non-destructive SoftHold on early speech
			s.Duplex.SoftHoldStage1(250 * time.Millisecond)
			_ = s.sendWS(map[string]any{"type": "preindex_screen", "reason": "vad_onset"})
			return
		}
		decision := s.Duplex.EvaluateStage2(text, true)
		switch decision {
		case duplex.HoldRollbackS1:
			s.triggerS1Rollback("asr_correction")
		case duplex.HoldInterruptAbort:
			s.Kernel.BumpEpoch("asr_interrupt")
			_ = s.sendWS(map[string]any{"type": "abort_execution", "epoch": s.Kernel.Epoch()})
		}
		go func() {
			_, _ = s.ProcessUtterance(context.Background(), text, "asr", true)
		}()

	case "observe_response":
		if b, err := json.Marshal(msg); err == nil {
			var obs protocol.ObservationResponse
			if json.Unmarshal(b, &obs) == nil {
				s.stateMu.Lock()
				s.lastObs = &obs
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

func (s *Server) triggerS1Rollback(reason string) bool {
	s.Kernel.BumpEpoch(reason)
	entry, ok := s.Duplex.PopLatestRollbackable()
	if !ok {
		return false
	}
	s.RecordTrace("s1_rollback", fmt.Sprintf("rollback %s (%s)", entry.TxID, reason), map[string]any{"tx_id": entry.TxID, "app": entry.TargetApp})
	_ = s.sendWS(map[string]any{
		"type":       "rollback_speculative",
		"request_id": s.nextReqID("rb"),
		"tx_id":      entry.TxID,
	})
	return true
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
	s.setRunning(&scrubbedInput, strPtr("routing"))
	s.PushSessionAndHUD()
	defer func() {
		s.setRunning(nil, nil)
		s.PushSessionAndHUD()
	}()

	epochCtx, epoch := s.Kernel.BeginEpochContext()
	ctx, cancel := context.WithCancel(parentCtx)
	defer cancel()
	go func() {
		select {
		case <-epochCtx.Done():
			cancel()
		case <-ctx.Done():
		}
	}()

	snap := s.Kernel.Snapshot()
	osCtx := snap.LastOSContext

	// Handle mid-clause self-correction + S1 rollback (e.g. "打开访达……算了别开访达打开备忘录")
	effectiveUtterance := cleanInput
	if m := reMidClauseRollback.FindStringSubmatch(cleanInput); len(m) == 3 {
		s.triggerS1Rollback("mid_clause_correction")
		effectiveUtterance = strings.TrimSpace(m[2])
		s.RecordTrace("mid_clause_rewrite", fmt.Sprintf("rolled back -> %s", redact.Text(effectiveUtterance)), nil)
		// Re-grab epoch after bump
		epochCtx, epoch = s.Kernel.BeginEpochContext()
		_ = epochCtx
	}

	// Mode-aware endpointing: never drop natural prose inside co_writing/dictation/editable focus
	if !duplex.ShouldProcessUtterance(effectiveUtterance, snap.Working.Mode, osCtx.IsEditable) {
		task.Status = "completed"
		task.Intent = protocol.IntentAmbientIgnore
		task.Detail = "ambient_filtered"
		task.LatencyMs = time.Since(start).Milliseconds()
		task.FinishedAt = time.Now().Unix()
		s.saveTask(task)
		return task, nil
	}

	// 1. L0 Fastpath (<15ms deterministic execution)
	if fp := s.Fastpath.Match(effectiveUtterance, osCtx.FrontmostApp, snap.Working.Mode); fp.Matched {
		task.Intent = fp.Intent
		task.Detail = fp.Detail
		task.Model = "fastpath-l0"
		task.LatencyMs = time.Since(start).Milliseconds()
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
		} else {
			if actName == "hotkey" {
				if ks, ok := fp.Action["keys"].([]string); ok && len(ks) == 2 && ks[0] == "cmd" && ks[1] == "n" {
					s.Kernel.SetActiveDocCreated(osCtx.FrontmostApp, true)
				}
			}
			if dispatchToHost {
				s.dispatchExecute(ctx, epoch, "", duplex.ClassifySpeculativeTier(fp.Action), fp.Action)
			}
		}
		s.Kernel.RecordTurn("user", scrubbedInput, fp.Intent)
		task.Status = "completed"
		task.FinishedAt = time.Now().Unix()
		s.saveTask(task)
		return task, nil
	}

	// 2. LiveDirector (A800 qwen4-35b-a3b with Qwen3.8-27B HA failover)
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
				task.Model = dec.SourceModel + "+Qwen3.8-27B"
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
			task.Model = dec.SourceModel + "+Qwen3.8-27B"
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
		} else if dec.Goal != "" {
			task.Detail = "gui_fast: " + dec.Goal
		}

	case protocol.IntentGUIGrounding, protocol.IntentScreenGuideOrQA:
		guideOnly := dec.Intent == protocol.IntentScreenGuideOrQA
		if sk, ok := s.Fastpath.LookupSkill(osCtx.FrontmostApp, dec.Goal); ok && !guideOnly {
			s.skillHits.Add(1)
			if dispatchToHost {
				s.dispatchExecute(ctx, epoch, "", duplex.TierS2, sk.Action)
			}
			task.Detail = "skill_cache_hit: " + dec.Goal
		} else if dispatchToHost && s.hasHostConn() {
			obsResp, err := s.HostRPC(ctx, map[string]any{
				"type":               "observe_request",
				"epoch":              epoch,
				"som_mode":           "clean",
				"region_union_popup": true,
			}, 4*time.Second)
			if err == nil {
				b64, _ := obsResp["screenshot_b64"].(string)
				elJSON, _ := json.Marshal(obsResp["ui_elements"])
				act, vms, err := s.Router.StreamVisualAction(ctx, modelclient.VisualRequest{
					Goal:          dec.Goal,
					ScreenshotB64: b64,
					ElementsJSON:  string(elJSON),
					GuideOnly:     guideOnly,
				}, nil)
				task.LatencyMs += vms
				if err == nil && act != nil {
					if guideOnly {
						act["action"] = "annotate"
						if _, ok := act["style"]; !ok {
							act["style"] = "arrow_callout"
						}
					}
					execResp := s.dispatchExecute(ctx, epoch, "", duplex.ClassifySpeculativeTier(act), act)
					if execResp != nil {
						if res, ok := execResp["result"].(map[string]any); ok {
							if okFlag, _ := res["ok"].(bool); !okFlag && !guideOnly {
								// Second-pass 2x Retina ROI zoom retry when initial grounding fails
								if rx, hasX := act["x"].(float64); hasX {
									if ry, hasY := act["y"].(float64); hasY {
										if roiObs, err := s.HostRPC(ctx, map[string]any{
											"type":               "observe_request",
											"epoch":              epoch,
											"som_mode":           "clean",
											"region_union_popup": true,
											"roi_focus":          []float64{rx, ry},
										}, 4*time.Second); err == nil {
											roiB64, _ := roiObs["roi_b64"].(string)
											if roiB64 == "" {
												roiB64, _ = roiObs["screenshot_b64"].(string)
											}
											roiEls, _ := json.Marshal(roiObs["ui_elements"])
											if retryAct, rvms, rerr := s.Router.StreamVisualAction(ctx, modelclient.VisualRequest{
												Goal:          dec.Goal + " (2x Retina ROI retry)",
												ScreenshotB64: roiB64,
												ElementsJSON:  string(roiEls),
												GuideOnly:     false,
											}, nil); rerr == nil && retryAct != nil {
												task.LatencyMs += rvms
												s.dispatchExecute(ctx, epoch, "", duplex.ClassifySpeculativeTier(retryAct), retryAct)
												act = retryAct
											}
										}
									}
								}
							}
						}
					}
					if !guideOnly && !snap.Working.DryRun {
						s.Fastpath.SaveSkill(osCtx.FrontmostApp, dec.Goal, act, false, snap.Working.DryRun)
					}
					task.Detail = fmt.Sprintf("visual(%s): %v", dec.Intent, act["action"])
				}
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
	resp, err := s.HostRPC(ctx, msg, 4*time.Second)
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
		return true, "unavailable: " + err.Error()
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
		"cursorless":           snap.Working.Cursorless,
		"dry_run":              snap.Working.DryRun,
		"continuous_execution": snap.Working.ContinuousExecution,
		"speed_profile":        snap.Working.SpeedProfile,
		"voice_engine":         snap.Working.VoiceEngine,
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
	id, _, pid, ep := s.Guard.PendingConfirm()
	if id == "" {
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "detail": "no_pending_confirmation"})
		return
	}
	defer s.Guard.ClearPendingConfirm()
	if !body.Approved {
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "approved": false})
		return
	}
	ok, reason := s.RecheckConfirmTarget(r.Context(), pid, ep)
	if !ok {
		writeJSON(w, http.StatusConflict, map[string]any{"ok": false, "error": "target_drifted: " + reason})
		return
	}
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
			"som_mode": "clean",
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
			"ok":                true,
			"backend":           cfg.Backend,
			"url":               cfg.DirectorURL,
			"director_url":      cfg.DirectorURL,
			"director_model":    cfg.DirectorModel,
			"composer_url":      cfg.ComposerURL,
			"composer_model":    cfg.ComposerModel,
			"visual_url":        cfg.VisualURL,
			"visual_model":      cfg.VisualModel,
			"has_api_key":       cfg.HasAPIKey,
			"api_key_masked":    cfg.APIKeyMasked,
			"active_profile_id": activeID,
			"profiles":          profiles,
		})
	case http.MethodPost:
		var body struct {
			Backend       string `json:"backend"`
			URL           string `json:"url"`
			DirectorURL   string `json:"director_url"`
			DirectorModel string `json:"director_model"`
			ComposerURL   string `json:"composer_url"`
			ComposerModel string `json:"composer_model"`
			VisualURL     string `json:"visual_url"`
			VisualModel   string `json:"visual_model"`
			APIKey        string `json:"api_key"`
		}
		if err := json.NewDecoder(io.LimitReader(r.Body, 16*1024)).Decode(&body); err != nil {
			writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid json"})
			return
		}
		dURL := body.DirectorURL
		if dURL == "" {
			dURL = body.URL
		}
		next := modelclient.Config{
			Backend:       body.Backend,
			DirectorURL:   dURL,
			DirectorModel: body.DirectorModel,
			ComposerURL:   body.ComposerURL,
			ComposerModel: body.ComposerModel,
			VisualURL:     body.VisualURL,
			VisualModel:   body.VisualModel,
			APIKey:        body.APIKey,
		}
		if err := s.Router.UpdateConfig(next); err != nil {
			writeJSON(w, http.StatusForbidden, map[string]any{"ok": false, "error": err.Error()})
			return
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
	s.Kernel.ResetMemory(body.ClearPreferences)
	if body.ClearSkills {
		s.Fastpath.DeleteSkill("", "")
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
