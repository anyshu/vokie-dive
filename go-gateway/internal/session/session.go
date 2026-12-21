package session

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"vokie-dive/go-gateway/internal/protocol"
	"vokie-dive/go-gateway/internal/redact"
)

const (
	DefaultTTL         = 30 * time.Minute
	MaxTimelineEntries = 20
	MaxExcerptRunes    = 600
	MaxPreferences     = 30
)

type AnchorState struct {
	PID           int32   `json:"pid"`
	ElementHash   uint64  `json:"element_hash"`
	InjectedText  string  `json:"injected_text"`
	GraphemeCount int     `json:"grapheme_count"`
	UTF16Len      int     `json:"utf16_len"`
	Timestamp     float64 `json:"timestamp"`
}

type WorkingState struct {
	Mode                string      `json:"mode"`
	ActiveApp           string      `json:"active_app"`
	DocCreated          bool        `json:"doc_created"`
	DocTitle            string      `json:"doc_title"`
	CursorStage         string      `json:"cursor_stage"` // none|empty_doc|title|body
	LastDictationAnchor AnchorState `json:"last_dictation_anchor"`
	RecentExcerpt       string      `json:"recent_excerpt"`
	SpeedProfile        string      `json:"speed_profile"` // default|fastest
	Cursorless          bool        `json:"cursorless"`
	DryRun              bool        `json:"dry_run"`
	ContinuousExecution bool        `json:"continuous_execution"`
	VoiceEngine         string      `json:"voice_engine"`
	YieldReason         string      `json:"yield_reason,omitempty"`
}

type TimelineEntry struct {
	Role       string `json:"role"` // user|assistant|action|system
	Text       string `json:"text"`
	Intent     string `json:"intent,omitempty"`
	IdleGapSec int64  `json:"idle_gap_sec"`
	Timestamp  int64  `json:"timestamp"`
}

type Snapshot struct {
	SessionID          string                  `json:"session_id"`
	Epoch              uint64                  `json:"epoch"`
	CreatedAt          int64                   `json:"created_at"`
	LastActivityAt     int64                   `json:"last_activity_at"`
	TTLSec             int64                   `json:"ttl_sec"`
	Working            WorkingState            `json:"working"`
	Timeline           []TimelineEntry         `json:"timeline"`
	LastOSContext      protocol.OSFocusContext `json:"last_os_context"`
	CustomInstructions []string                `json:"custom_instructions"`
}

type LiveSessionKernel struct {
	mu            sync.RWMutex
	sessionID     string
	epoch         atomic.Uint64
	ttl           time.Duration
	createdAt     time.Time
	lastActivity  time.Time
	working       WorkingState
	timeline      []TimelineEntry
	lastOSContext protocol.OSFocusContext
	preferences   []string
	sessionPath   string
	prefsPath     string

	cancelMu sync.Mutex
	epochCtx context.Context
	cancelFn context.CancelCauseFunc
	nowFunc  func() time.Time
}

type Options struct {
	SessionPath string
	PrefsPath   string
	TTL         time.Duration
	NowFunc     func() time.Time
}

func NewKernel(opts Options) *LiveSessionKernel {
	ttl := opts.TTL
	if ttl <= 0 {
		ttl = DefaultTTL
	}
	nowFn := opts.NowFunc
	if nowFn == nil {
		nowFn = time.Now
	}
	now := nowFn()
	ctx, cancel := context.WithCancelCause(context.Background())
	k := &LiveSessionKernel{
		sessionID:    genID("sess"),
		ttl:          ttl,
		createdAt:    now,
		lastActivity: now,
		working: WorkingState{
			Mode:                protocol.ModeCommand,
			CursorStage:         "none",
			SpeedProfile:        "default",
			ContinuousExecution: true,
			VoiceEngine:         "vokie",
		},
		sessionPath: opts.SessionPath,
		prefsPath:   opts.PrefsPath,
		epochCtx:    ctx,
		cancelFn:    cancel,
		nowFunc:     nowFn,
	}
	k.epoch.Store(1)
	k.loadPreferences()
	k.loadSession()
	return k
}

func genID(prefix string) string {
	var b [6]byte
	_, _ = rand.Read(b[:])
	return fmt.Sprintf("%s_%s", prefix, hex.EncodeToString(b[:]))
}

func (k *LiveSessionKernel) Epoch() uint64 {
	return k.epoch.Load()
}

// BeginEpochContext returns the current cancellable epoch context and epoch number.
func (k *LiveSessionKernel) BeginEpochContext() (context.Context, uint64) {
	k.cancelMu.Lock()
	defer k.cancelMu.Unlock()
	return k.epochCtx, k.epoch.Load()
}

// BumpEpoch atomically increments epoch and cancels all in-flight HTTP/2 SSE streams (<1ms).
func (k *LiveSessionKernel) BumpEpoch(reason string) uint64 {
	k.cancelMu.Lock()
	defer k.cancelMu.Unlock()
	oldCancel := k.cancelFn
	next := k.epoch.Add(1)
	k.epochCtx, k.cancelFn = context.WithCancelCause(context.Background())
	if oldCancel != nil {
		oldCancel(fmt.Errorf("epoch_bumped:%s", reason))
	}
	return next
}

func (k *LiveSessionKernel) ensureFreshLocked(now time.Time) {
	if now.Sub(k.lastActivity) > k.ttl {
		k.sessionID = genID("sess")
		k.createdAt = now
		k.working.Mode = protocol.ModeCommand
		k.working.DocCreated = false
		k.working.DocTitle = ""
		k.working.CursorStage = "none"
		k.working.LastDictationAnchor = AnchorState{}
		k.working.RecentExcerpt = ""
		k.working.YieldReason = ""
		k.timeline = nil
	}
}

func (k *LiveSessionKernel) Touch() {
	k.mu.Lock()
	defer k.mu.Unlock()
	now := k.nowFunc()
	k.ensureFreshLocked(now)
	k.lastActivity = now
}

func (k *LiveSessionKernel) UpdateOSContext(ctx protocol.OSFocusContext) {
	k.mu.Lock()
	defer k.mu.Unlock()
	now := k.nowFunc()
	k.ensureFreshLocked(now)
	// Never persist raw text when focused field is secure
	if ctx.IsSecure {
		ctx.SelectedText = ""
		ctx.PrefixContext = ""
		ctx.SuffixContext = ""
	}
	k.lastOSContext = ctx
	if ctx.FrontmostApp != "" {
		k.working.ActiveApp = ctx.FrontmostApp
	}
}

func (k *LiveSessionKernel) RecordTurn(role, text, intent string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	now := k.nowFunc()
	k.ensureFreshLocked(now)
	var gap int64
	if len(k.timeline) > 0 {
		gap = max(int64(0), now.Unix()-k.timeline[len(k.timeline)-1].Timestamp)
	}
	clean := redact.Text(strings.TrimSpace(text))
	entry := TimelineEntry{
		Role:       role,
		Text:       clean,
		Intent:     intent,
		IdleGapSec: gap,
		Timestamp:  now.Unix(),
	}
	k.timeline = append(k.timeline, entry)
	if len(k.timeline) > MaxTimelineEntries {
		k.timeline = k.timeline[len(k.timeline)-MaxTimelineEntries:]
	}
	k.lastActivity = now
	k.saveSessionLocked()
}

func (k *LiveSessionKernel) UpdateAfterDirector(d protocol.DirectorDecision, osCtx protocol.OSFocusContext) {
	k.mu.Lock()
	defer k.mu.Unlock()
	now := k.nowFunc()
	k.ensureFreshLocked(now)
	prevMode := k.working.Mode
	if d.NextMode != "" {
		if prevMode == protocol.ModeCommand &&
			!k.working.DocCreated &&
			d.Intent == protocol.IntentDictateAppend &&
			(d.NextMode == protocol.ModeDictation || d.NextMode == protocol.ModeCoWriting) {
			k.working.Mode = protocol.ModeCommand
		} else {
			k.working.Mode = d.NextMode
		}
	}
	if osCtx.FrontmostApp != "" {
		k.working.ActiveApp = osCtx.FrontmostApp
	}
	switch d.Intent {
	case protocol.IntentAICompose:
		k.working.DocCreated = true
		if k.working.CursorStage == "none" || k.working.CursorStage == "empty_doc" {
			k.working.CursorStage = "title"
		}
		if title := strings.TrimSpace(d.TargetText); title != "" && len([]rune(title)) <= 60 {
			k.working.DocTitle = title
		}
		k.appendExcerptLocked(d.TargetText)
	case protocol.IntentDictateAppend:
		k.working.CursorStage = "body"
		k.appendExcerptLocked(d.TargetText)
		if d.TargetText != "" {
			k.working.LastDictationAnchor = AnchorState{
				PID:           osCtx.FrontmostPID,
				ElementHash:   osCtx.FocusedElementHash,
				InjectedText:  d.TargetText,
				GraphemeCount: len([]rune(d.TargetText)),
				UTF16Len:      len(d.TargetText),
				Timestamp:     float64(now.UnixMilli()) / 1000.0,
			}
		}
	case protocol.IntentEditText:
		if d.TargetText != "" {
			k.working.LastDictationAnchor.InjectedText = d.TargetText
			k.working.LastDictationAnchor.GraphemeCount = len([]rune(d.TargetText))
			k.working.LastDictationAnchor.Timestamp = float64(now.UnixMilli()) / 1000.0
		}
	case protocol.IntentGUIFast:
		if containsHotkey(d.Hotkey, "cmd", "n") {
			k.working.DocCreated = true
			k.working.CursorStage = "empty_doc"
		}
	}
	k.working.YieldReason = ""
	k.lastActivity = now
	k.saveSessionLocked()
}

func containsHotkey(keys []string, want ...string) bool {
	if len(keys) < len(want) {
		return false
	}
	set := make(map[string]bool, len(keys))
	for _, k := range keys {
		set[strings.ToLower(strings.TrimSpace(k))] = true
	}
	for _, w := range want {
		if !set[strings.ToLower(w)] {
			return false
		}
	}
	return true
}

func (k *LiveSessionKernel) appendExcerptLocked(addition string) {
	a := strings.TrimSpace(redact.Text(addition))
	if a == "" {
		return
	}
	combined := a
	if k.working.RecentExcerpt != "" {
		combined = k.working.RecentExcerpt + "\n" + a
	}
	r := []rune(combined)
	if len(r) > MaxExcerptRunes {
		combined = string(r[len(r)-MaxExcerptRunes:])
	}
	k.working.RecentExcerpt = combined
}

func (k *LiveSessionKernel) SetMode(mode string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if mode == "" {
		return
	}
	k.working.Mode = mode
	k.lastActivity = k.nowFunc()
	k.saveSessionLocked()
}

func (k *LiveSessionKernel) SetYielded(reason string, cursorXY []int) {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.working.Mode = protocol.ModeYielded
	k.working.YieldReason = reason
	if len(cursorXY) >= 2 {
		k.lastOSContext.HumanCursorXY = []int{cursorXY[0], cursorXY[1]}
	}
	k.lastActivity = k.nowFunc()
	k.saveSessionLocked()
}

func (k *LiveSessionKernel) SetSpeedProfile(profile string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if strings.EqualFold(profile, "fastest") {
		k.working.SpeedProfile = "fastest"
	} else {
		k.working.SpeedProfile = "default"
	}
	k.saveSessionLocked()
}

func (k *LiveSessionKernel) SetToggles(cursorless, dryRun, continuous *bool, voiceEngine string) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if cursorless != nil {
		k.working.Cursorless = *cursorless
	}
	if dryRun != nil {
		k.working.DryRun = *dryRun
	}
	if continuous != nil {
		k.working.ContinuousExecution = *continuous
	}
	if voiceEngine != "" {
		k.working.VoiceEngine = voiceEngine
	}
	k.saveSessionLocked()
}

func (k *LiveSessionKernel) SetActiveDocCreated(app string, created bool) {
	k.mu.Lock()
	defer k.mu.Unlock()
	if app != "" {
		k.working.ActiveApp = app
	}
	k.working.DocCreated = created
	if created && k.working.CursorStage == "none" {
		k.working.CursorStage = "empty_doc"
	}
	k.lastActivity = k.nowFunc()
	k.saveSessionLocked()
}

func (k *LiveSessionKernel) SetLastAnchor(a AnchorState) {
	k.mu.Lock()
	defer k.mu.Unlock()
	k.working.LastDictationAnchor = a
	k.saveSessionLocked()
}

// ResetMemory clears short-term session state (preserving persistent preferences unless clearPrefs=true).
func (k *LiveSessionKernel) ResetMemory(clearPrefs bool) {
	k.BumpEpoch("reset_memory")
	k.mu.Lock()
	defer k.mu.Unlock()
	now := k.nowFunc()
	k.sessionID = genID("sess")
	k.createdAt = now
	k.lastActivity = now
	k.working.Mode = protocol.ModeCommand
	k.working.ActiveApp = ""
	k.working.DocCreated = false
	k.working.DocTitle = ""
	k.working.CursorStage = "none"
	k.working.LastDictationAnchor = AnchorState{}
	k.working.RecentExcerpt = ""
	k.working.YieldReason = ""
	k.timeline = nil
	if clearPrefs {
		k.preferences = nil
		k.savePreferencesLocked()
	}
	k.saveSessionLocked()
}

func (k *LiveSessionKernel) AddPreference(pref string) ([]string, error) {
	p := strings.TrimSpace(redact.Text(pref))
	if p == "" {
		return nil, fmt.Errorf("preference cannot be empty")
	}
	k.mu.Lock()
	defer k.mu.Unlock()
	for _, existing := range k.preferences {
		if existing == p {
			cp := make([]string, len(k.preferences))
			copy(cp, k.preferences)
			return cp, nil
		}
	}
	if len(k.preferences) >= MaxPreferences {
		k.preferences = append(k.preferences[1:], p)
	} else {
		k.preferences = append(k.preferences, p)
	}
	k.savePreferencesLocked()
	cp := make([]string, len(k.preferences))
	copy(cp, k.preferences)
	return cp, nil
}

func (k *LiveSessionKernel) DeletePreference(pref string) []string {
	k.mu.Lock()
	defer k.mu.Unlock()
	target := strings.TrimSpace(pref)
	if target == "" {
		k.preferences = nil
	} else {
		kept := make([]string, 0, len(k.preferences))
		for _, item := range k.preferences {
			if item != target {
				kept = append(kept, item)
			}
		}
		k.preferences = kept
	}
	k.savePreferencesLocked()
	cp := make([]string, len(k.preferences))
	copy(cp, k.preferences)
	return cp
}

func (k *LiveSessionKernel) Preferences() []string {
	k.mu.RLock()
	defer k.mu.RUnlock()
	cp := make([]string, len(k.preferences))
	copy(cp, k.preferences)
	return cp
}

func (k *LiveSessionKernel) Snapshot() Snapshot {
	k.mu.RLock()
	defer k.mu.RUnlock()
	tl := make([]TimelineEntry, len(k.timeline))
	copy(tl, k.timeline)
	prefs := make([]string, len(k.preferences))
	copy(prefs, k.preferences)
	return Snapshot{
		SessionID:          k.sessionID,
		Epoch:              k.epoch.Load(),
		CreatedAt:          k.createdAt.Unix(),
		LastActivityAt:     k.lastActivity.Unix(),
		TTLSec:             int64(k.ttl.Seconds()),
		Working:            k.working,
		Timeline:           tl,
		LastOSContext:      k.lastOSContext,
		CustomInstructions: prefs,
	}
}

func (k *LiveSessionKernel) SessionStateEvent() protocol.SessionStateEvent {
	s := k.Snapshot()
	badge := buildBadge(s.Working.Mode, s.Working.ActiveApp, s.Working.DocTitle)
	suppress := s.Working.Mode == protocol.ModeCoWriting ||
		s.Working.Mode == protocol.ModeDictation ||
		s.Working.Mode == protocol.ModeGuide
	return protocol.SessionStateEvent{
		Type:                 "session.state",
		Epoch:                s.Epoch,
		SessionID:            s.SessionID,
		Mode:                 s.Working.Mode,
		Badge:                badge,
		ActiveApp:            s.Working.ActiveApp,
		DocTitle:             s.Working.DocTitle,
		SpeedProfile:         s.Working.SpeedProfile,
		SuppressLocalInstant: suppress,
		SoftHoldMs:           250,
	}
}

func buildBadge(mode, app, docTitle string) string {
	switch mode {
	case protocol.ModeCoWriting:
		if docTitle != "" {
			return fmt.Sprintf("✍️ 续写·《%s》", truncateRunes(docTitle, 8))
		}
		if app != "" {
			return fmt.Sprintf("✍️ 续写·%s", truncateRunes(app, 8))
		}
		return "✍️ 续写中"
	case protocol.ModeDictation:
		return "🎙 口述中"
	case protocol.ModeGuide:
		return "🎓 指引"
	case protocol.ModeYielded:
		return "✋ 已让权"
	default:
		return "指令"
	}
}

func truncateRunes(s string, maxLen int) string {
	r := []rune(s)
	if len(r) <= maxLen {
		return s
	}
	return string(r[:maxLen])
}

// FormatTimelineForPrompt renders recent turns with explicit [+XmYs idle] pause markers.
func (k *LiveSessionKernel) FormatTimelineForPrompt() string {
	k.mu.RLock()
	defer k.mu.RUnlock()
	if len(k.timeline) == 0 {
		return "(none)"
	}
	start := 0
	if len(k.timeline) > 10 {
		start = len(k.timeline) - 10
	}
	var b strings.Builder
	for i := start; i < len(k.timeline); i++ {
		e := k.timeline[i]
		if e.IdleGapSec >= 10 {
			m := e.IdleGapSec / 60
			s := e.IdleGapSec % 60
			if m > 0 {
				fmt.Fprintf(&b, "[+%dm%02ds idle] ", m, s)
			} else {
				fmt.Fprintf(&b, "[+%ds idle] ", s)
			}
		}
		if e.Intent != "" {
			fmt.Fprintf(&b, "%s(%s): %s\n", e.Role, e.Intent, e.Text)
		} else {
			fmt.Fprintf(&b, "%s: %s\n", e.Role, e.Text)
		}
	}
	return strings.TrimRight(b.String(), "\n")
}

func (k *LiveSessionKernel) loadPreferences() {
	if k.prefsPath == "" {
		return
	}
	data, err := os.ReadFile(k.prefsPath)
	if err != nil {
		return
	}
	var payload struct {
		CustomInstructions []string `json:"custom_instructions"`
	}
	if err := json.Unmarshal(data, &payload); err == nil {
		k.preferences = payload.CustomInstructions
	}
}

func (k *LiveSessionKernel) savePreferencesLocked() {
	if k.prefsPath == "" {
		return
	}
	if dir := filepath.Dir(k.prefsPath); dir != "" && dir != "." {
		_ = os.MkdirAll(dir, 0o755)
	}
	payload := map[string]any{
		"custom_instructions": k.preferences,
		"updated_at":          k.nowFunc().Unix(),
	}
	if data, err := json.MarshalIndent(payload, "", "  "); err == nil {
		tmp := k.prefsPath + ".tmp"
		if err := os.WriteFile(tmp, data, 0o600); err == nil {
			_ = os.Rename(tmp, k.prefsPath)
		}
	}
}

func (k *LiveSessionKernel) loadSession() {
	if k.sessionPath == "" {
		return
	}
	data, err := os.ReadFile(k.sessionPath)
	if err != nil {
		return
	}
	var snap Snapshot
	if err := json.Unmarshal(data, &snap); err != nil {
		return
	}
	now := k.nowFunc()
	last := time.Unix(snap.LastActivityAt, 0)
	if now.Sub(last) > k.ttl {
		return
	}
	if snap.SessionID != "" {
		k.sessionID = snap.SessionID
	}
	k.createdAt = time.Unix(snap.CreatedAt, 0)
	k.lastActivity = last
	k.working = snap.Working
	if !k.working.DocCreated && (k.working.Mode == protocol.ModeDictation || k.working.Mode == protocol.ModeCoWriting) {
		k.working.Mode = protocol.ModeCommand
	}
	k.timeline = snap.Timeline
	k.lastOSContext = snap.LastOSContext
}

func (k *LiveSessionKernel) saveSessionLocked() {
	if k.sessionPath == "" {
		return
	}
	if dir := filepath.Dir(k.sessionPath); dir != "" && dir != "." {
		_ = os.MkdirAll(dir, 0o755)
	}
	snap := Snapshot{
		SessionID:          k.sessionID,
		Epoch:              k.epoch.Load(),
		CreatedAt:          k.createdAt.Unix(),
		LastActivityAt:     k.lastActivity.Unix(),
		TTLSec:             int64(k.ttl.Seconds()),
		Working:            k.working,
		Timeline:           k.timeline,
		LastOSContext:      k.lastOSContext,
		CustomInstructions: k.preferences,
	}
	if data, err := json.MarshalIndent(snap, "", "  "); err == nil {
		tmp := k.sessionPath + ".tmp"
		if err := os.WriteFile(tmp, data, 0o600); err == nil {
			_ = os.Rename(tmp, k.sessionPath)
		}
	}
}
