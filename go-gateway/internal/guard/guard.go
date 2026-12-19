package guard

import (
	"fmt"
	"strings"
	"sync"
)

// Guardrail enforces Round 7 & v3 safety invariants across micro-batches and actions.
type Guardrail struct {
	mu               sync.Mutex
	lastActionSig    string
	repeatCount      int
	popupOpened      bool
	pendingConfirmID string
	pendingDesc      string
	pendingPID       int32
	pendingEpoch     uint64
}

func New() *Guardrail {
	return &Guardrail{}
}

func (g *Guardrail) NotifyPopupOpened() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.popupOpened = true
}

func (g *Guardrail) ConsumePopupAbort() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.popupOpened {
		g.popupOpened = false
		return true
	}
	return false
}

// ShouldAbortMicroBatch aborts pending queued GUI clicks on popup/menu events (even 1-3 tiles)
// or significant screen change.
func (g *Guardrail) ShouldAbortMicroBatch(changedTiles int, popupEvent bool) (bool, string) {
	if popupEvent || g.ConsumePopupAbort() {
		return true, "popup_or_menu_opened"
	}
	if changedTiles >= 6 {
		return true, fmt.Sprintf("screen_changed_%d_tiles", changedTiles)
	}
	return false, ""
}

// CheckRepeatBreaker trips after 3 identical consecutive mutating actions.
func (g *Guardrail) CheckRepeatBreaker(signature string) (tripped bool, count int) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if signature == "" {
		return false, 0
	}
	if signature == g.lastActionSig {
		g.repeatCount++
	} else {
		g.lastActionSig = signature
		g.repeatCount = 1
	}
	return g.repeatCount >= 3, g.repeatCount
}

func (g *Guardrail) ResetRepeat() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.lastActionSig = ""
	g.repeatCount = 0
}

// SanitizeAllowSecure enforces TRAP-1: dictation/append channels ALWAYS force allow_secure=false.
// Password entry only unlocks on explicit imperative login phrase + password object.
func SanitizeAllowSecure(intent, writeMode, utterance string, requested bool) bool {
	if intent == "dictate_append" || writeMode == "append" || writeMode == "replace_last" || writeMode == "replace_selection" {
		return false
	}
	if !requested {
		return false
	}
	u := strings.ToLower(utterance)
	hasImperative := strings.Contains(u, "输入密码") ||
		strings.Contains(u, "填写密码") ||
		strings.Contains(u, "填密码") ||
		strings.Contains(u, "登录密码") ||
		strings.Contains(u, "type password") ||
		strings.Contains(u, "enter password")
	return hasImperative
}

func (g *Guardrail) SetPendingConfirm(id, desc string, expectedPID int32, expectedEpoch uint64) {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.pendingConfirmID = id
	g.pendingDesc = desc
	g.pendingPID = expectedPID
	g.pendingEpoch = expectedEpoch
}

func (g *Guardrail) PendingConfirm() (id, desc string, pid int32, epoch uint64) {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.pendingConfirmID, g.pendingDesc, g.pendingPID, g.pendingEpoch
}

func (g *Guardrail) ClearPendingConfirm() {
	g.mu.Lock()
	defer g.mu.Unlock()
	g.pendingConfirmID = ""
	g.pendingDesc = ""
	g.pendingPID = 0
	g.pendingEpoch = 0
}

// ParseValidateTargetResult strictly reads nested result.valid from Round 7 rpc_response.
func ParseValidateTargetResult(msg map[string]any) (valid bool, reason string) {
	if res, ok := msg["result"].(map[string]any); ok {
		v, _ := res["valid"].(bool)
		r, _ := res["reason"].(string)
		return v, r
	}
	return false, "missing_result_object"
}
