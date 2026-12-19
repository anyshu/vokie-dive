package duplex

import (
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"vokie-dive/go-gateway/internal/protocol"
)

// Speculative tiers matching 03-v3-architecture-and-protocol-spec.md
const (
	TierS0 = "S0" // Zero side effect: preindex, prefix cache warm, ghost cursor pre-glide
	TierS1 = "S1" // Reversible window action: open_app, hover, scroll, focus_input
	TierS2 = "S2" // Anchor-bound streaming text
	TierS3 = "S3" // Irreversible: submit=true, delete/send/pay click, Cmd+W/Q (never speculative)
)

// Ambient phrases migrated from Round 7 orchestrator.py NON_PREEMPTING_AMBIENT_PHRASES
var NonPreemptingAmbientPhrases = map[string]bool{
	"嗯": true, "嗯嗯": true, "哦": true, "哦哦": true, "啊": true, "呃": true,
	"好的": true, "好": true, "行": true, "行吧": true, "对": true, "对对": true,
	"知道了": true, "明白": true, "收到": true, "谢谢": true, "继续": true,
	"ok": true, "okay": true, "yes": true, "yeah": true, "uh": true, "um": true,
}

var (
	interruptKeywords = []string{"停", "停止", "别动", "算了", "别开", "不要开", "撤销", "取消", "等一下", "等等", "不对", "换成"}
	rollbackKeywords  = []string{"算了", "别开", "不要开", "不是这个", "换成", "不要了"}
	stopEchoAllowlist = []string{"停", "停止", "点它", "算了", "别动"}
	commandVerbs      = []string{"打开", "新建", "创建", "关闭", "保存", "点击", "点一下", "搜索", "查", "发送", "发给", "删除", "改", "替换", "润色", "翻译", "输入", "写", "居中", "加粗", "缩小", "放大", "滚动", "翻页", "在哪", "怎么", "帮我"}
)

type SpeculativeJournalEntry struct {
	TxID             string `json:"tx_id"`
	Tier             string `json:"tier"`
	Action           string `json:"action"`
	TargetApp        string `json:"target_app,omitempty"`
	PrevFrontmostPID int32  `json:"prev_frontmost_pid"`
	AppWasRunning    bool   `json:"app_was_running"`
	PrevScrollDY     int    `json:"prev_scroll_dy"`
	CreatedAt        int64  `json:"created_at"`
}

type Scheduler struct {
	mu               sync.Mutex
	softHoldActive   bool
	softHoldUntil    time.Time
	journal          []SpeculativeJournalEntry
	ttsActive        bool
	ttsText          string
	ttsEndedAt       time.Time
	nowFunc          func() time.Time
}

func NewScheduler() *Scheduler {
	return &Scheduler{
		nowFunc: time.Now,
	}
}

// SoftHoldStage1 engages a non-destructive pause (does NOT bump epoch or cancel in-flight SSE).
func (s *Scheduler) SoftHoldStage1(maxHold time.Duration) {
	if maxHold <= 0 {
		maxHold = 250 * time.Millisecond
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.softHoldActive = true
	s.softHoldUntil = s.nowFunc().Add(maxHold)
}

func (s *Scheduler) ReleaseSoftHold() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.softHoldActive = false
	s.softHoldUntil = time.Time{}
}

func (s *Scheduler) IsSoftHeld() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	if !s.softHoldActive {
		return false
	}
	if s.nowFunc().After(s.softHoldUntil) {
		s.softHoldActive = false
		return false
	}
	return true
}

// SoftHoldDecision is the outcome of Stage 2 (180-300ms after onset).
type SoftHoldDecision string

const (
	HoldReleaseContinue SoftHoldDecision = "release_continue" // cough/ambient/no tokens
	HoldAppendClause    SoftHoldDecision = "append_clause"    // new useful clause
	HoldInterruptAbort  SoftHoldDecision = "interrupt_abort"  // stop/cancel/correction -> bump epoch
	HoldRollbackS1      SoftHoldDecision = "rollback_s1"      // "算了/别开/换成" -> bump epoch + rollback S1
)

func (s *Scheduler) EvaluateStage2(asrText string, isOwner bool) SoftHoldDecision {
	t := strings.TrimSpace(strings.TrimRight(asrText, "。！？，,.!?"))
	if t == "" {
		s.ReleaseSoftHold()
		return HoldReleaseContinue
	}
	lower := strings.ToLower(t)
	if NonPreemptingAmbientPhrases[lower] {
		s.ReleaseSoftHold()
		return HoldReleaseContinue
	}
	if !isOwner {
		return HoldReleaseContinue
	}
	for _, kw := range rollbackKeywords {
		if strings.Contains(t, kw) {
			s.ReleaseSoftHold()
			return HoldRollbackS1
		}
	}
	for _, kw := range interruptKeywords {
		if strings.Contains(t, kw) {
			s.ReleaseSoftHold()
			return HoldInterruptAbort
		}
	}
	s.ReleaseSoftHold()
	return HoldAppendClause
}

// ClassifySpeculativeTier assigns S0..S3 strictly following the protocol spec.
func ClassifySpeculativeTier(action map[string]any) string {
	act, _ := action["action"].(string)
	switch act {
	case "hover":
		return TierS0
	case "open_app", "open_url", "scroll":
		return TierS1
	case "type_text":
		if submit, _ := action["submit"].(bool); submit {
			return TierS3
		}
		if allowSec, _ := action["allow_secure"].(bool); allowSec {
			return TierS3
		}
		return TierS2
	case "hotkey":
		if keys, ok := action["keys"].([]string); ok {
			var hasCmd, hasWQ bool
			for _, k := range keys {
				lk := strings.ToLower(k)
				if lk == "cmd" || lk == "command" || lk == "meta" {
					hasCmd = true
				}
				if lk == "w" || lk == "q" {
					hasWQ = true
				}
			}
			if hasCmd && hasWQ {
				return TierS3
			}
		}
		return TierS2
	default:
		return TierS3
	}
}

func (s *Scheduler) RecordSpeculative(entry SpeculativeJournalEntry) {
	if entry.TxID == "" || entry.Tier != TierS1 {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if entry.CreatedAt == 0 {
		entry.CreatedAt = s.nowFunc().Unix()
	}
	s.journal = append(s.journal, entry)
	if len(s.journal) > 16 {
		s.journal = s.journal[len(s.journal)-16:]
	}
}

func (s *Scheduler) PopLatestRollbackable() (SpeculativeJournalEntry, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.journal) == 0 {
		return SpeculativeJournalEntry{}, false
	}
	last := s.journal[len(s.journal)-1]
	// Only rollback recent S1 actions (within 12s)
	if s.nowFunc().Unix()-last.CreatedAt > 12 {
		return SpeculativeJournalEntry{}, false
	}
	s.journal = s.journal[:len(s.journal)-1]
	return last, true
}

// ShouldProcessUtterance implements mode-aware endpointing:
// disables the legacy 22-char/verb filter inside co_writing, dictation, or editable focus.
func ShouldProcessUtterance(text, sessionMode string, isEditable bool) bool {
	t := strings.TrimSpace(strings.TrimRight(text, "。！？，,.!?"))
	if t == "" {
		return false
	}
	if sessionMode == protocol.ModeCoWriting || sessionMode == protocol.ModeDictation || isEditable {
		return true
	}
	lower := strings.ToLower(t)
	if NonPreemptingAmbientPhrases[lower] {
		return false
	}
	// Bare short chatter in command mode without any verb
	if utf8.RuneCountInString(t) > 22 {
		hasVerb := false
		for _, v := range commandVerbs {
			if strings.Contains(t, v) {
				hasVerb = true
				break
			}
		}
		if !hasVerb {
			return false
		}
	}
	return true
}

func (s *Scheduler) SetTTSState(active bool, text string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.ttsActive = active
	if text != "" {
		s.ttsText = text
	}
	if !active {
		s.ttsEndedAt = s.nowFunc()
	}
}

// ShouldSuppressEcho suppresses Bluetooth A2DP TTS self-echo (overlap > 0.55 during TTS + 350ms tail)
// while always allowing short barge-in commands ("停", "点它").
func (s *Scheduler) ShouldSuppressEcho(transcript string, isOwner bool) bool {
	if isOwner {
		return false
	}
	t := strings.TrimSpace(strings.TrimRight(transcript, "。！？，,.!?"))
	if t == "" {
		return true
	}
	for _, allow := range stopEchoAllowlist {
		if t == allow || strings.HasPrefix(t, allow) {
			return false
		}
	}
	s.mu.Lock()
	active := s.ttsActive
	ttsText := s.ttsText
	endedAt := s.ttsEndedAt
	now := s.nowFunc()
	s.mu.Unlock()

	if !active && (endedAt.IsZero() || now.Sub(endedAt) > 350*time.Millisecond) {
		return false
	}
	if ttsText == "" {
		return false
	}
	return charOverlapRatio(t, ttsText) > 0.55
}

func charOverlapRatio(a, b string) float64 {
	ra := []rune(strings.ToLower(strings.ReplaceAll(a, " ", "")))
	rb := []rune(strings.ToLower(strings.ReplaceAll(b, " ", "")))
	if len(ra) == 0 || len(rb) == 0 {
		return 0
	}
	setB := make(map[rune]bool, len(rb))
	for _, r := range rb {
		setB[r] = true
	}
	hits := 0
	for _, r := range ra {
		if setB[r] {
			hits++
		}
	}
	return float64(hits) / float64(len(ra))
}
