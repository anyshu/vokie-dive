package guard

import (
	"context"
	"errors"
	"fmt"
	"regexp"
	"strings"
	"sync"
	"time"

	"vokie-dive/go-gateway/internal/protocol"
)

var (
	highRiskZHKeywords = []string{
		"删除", "移除", "清空", "格式化", "卸载",
		"支付", "付款", "转账", "购买", "发送", "提交订单", "注销",
	}
	reHighRiskEN = regexp.MustCompile(`(?i)(?:^|[^a-z0-9])(delete|remove|pay|transfer|send|submit[\s_]+order)(?:[^a-z0-9]|$)`)
)

// Guardrail enforces Round 7 & v3 safety invariants across micro-batches and actions.
type Guardrail struct {
	mu                  sync.Mutex
	lastActionSig       string
	repeatCount         int
	popupOpened         bool
	pendingConfirmID    string
	pendingDesc         string
	pendingPID          int32
	pendingEpoch        uint64
	pendingSessionEpoch uint64
	confirmCh           chan bool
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

// ArmConfirmation atomically arms a confirmation gate and returns the bound channel
// so callers can push HUD events and wait without racing or re-arming.
func (g *Guardrail) ArmConfirmation(id, desc string, obsPID int32, obsEpoch, sessionEpoch uint64) <-chan bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.confirmCh != nil {
		select {
		case g.confirmCh <- false:
		default:
		}
	}
	ch := make(chan bool, 1)
	g.pendingConfirmID = id
	g.pendingDesc = desc
	g.pendingPID = obsPID
	g.pendingEpoch = obsEpoch
	g.pendingSessionEpoch = sessionEpoch
	g.confirmCh = ch
	return ch
}

func (g *Guardrail) SetPendingConfirm(id, desc string, expectedPID int32, expectedEpoch uint64) <-chan bool {
	return g.ArmConfirmation(id, desc, expectedPID, expectedEpoch, 0)
}

func (g *Guardrail) HasPendingConfirm() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.pendingConfirmID != ""
}

func (g *Guardrail) PendingConfirm() (id, desc string, pid int32, epoch uint64) {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.pendingConfirmID, g.pendingDesc, g.pendingPID, g.pendingEpoch
}

func (g *Guardrail) PendingConfirmFull() (id, desc string, pid int32, obsEpoch, sessionEpoch uint64) {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.pendingConfirmID, g.pendingDesc, g.pendingPID, g.pendingEpoch, g.pendingSessionEpoch
}

// WaitConfirmation blocks on an already-armed confirmation channel until resolved, cancelled, or timed out.
func (g *Guardrail) WaitConfirmation(ctx context.Context, id string, ch <-chan bool, timeout time.Duration) (bool, error) {
	if ch == nil {
		return false, errors.New("nil_confirm_channel")
	}
	if timeout <= 0 {
		timeout = 15 * time.Second
	}
	timer := time.NewTimer(timeout)
	defer timer.Stop()

	select {
	case approved := <-ch:
		return approved, nil
	case <-timer.C:
		g.mu.Lock()
		if g.pendingConfirmID == id {
			g.clearPendingLocked()
		}
		g.mu.Unlock()
		return false, errors.New("confirm_timeout")
	case <-ctx.Done():
		g.mu.Lock()
		if g.pendingConfirmID == id {
			g.clearPendingLocked()
		}
		g.mu.Unlock()
		return false, ctx.Err()
	}
}

// AwaitConfirmation arms and waits on a confirmation gate in a single call.
func (g *Guardrail) AwaitConfirmation(ctx context.Context, id, desc string, pid int32, epoch uint64, timeout time.Duration) (bool, error) {
	ch := g.ArmConfirmation(id, desc, pid, epoch, 0)
	return g.WaitConfirmation(ctx, id, ch, timeout)
}

// ResolveConfirmation wakes an active confirmation waiter when id matches (or id == "") and channel is non-nil.
func (g *Guardrail) ResolveConfirmation(id string, approved bool) bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.pendingConfirmID == "" || g.confirmCh == nil {
		return false
	}
	if id != "" && g.pendingConfirmID != id {
		return false
	}
	select {
	case g.confirmCh <- approved:
	default:
		return false
	}
	g.clearPendingLocked()
	return true
}

func (g *Guardrail) ClearPendingConfirm() {
	g.mu.Lock()
	defer g.mu.Unlock()
	if g.confirmCh != nil {
		select {
		case g.confirmCh <- false:
		default:
		}
	}
	g.clearPendingLocked()
}

func (g *Guardrail) clearPendingLocked() {
	g.pendingConfirmID = ""
	g.pendingDesc = ""
	g.pendingPID = 0
	g.pendingEpoch = 0
	g.pendingSessionEpoch = 0
	g.confirmCh = nil
}

// ClassifyHighRiskAction detects irreversible or destructive GUI actions requiring explicit user confirmation.
func ClassifyHighRiskAction(action map[string]any, elements []protocol.UIElement, goal string) (bool, string) {
	if len(action) == 0 {
		return false, ""
	}
	actName, _ := action["action"].(string)
	switch actName {
	case "annotate", "done", "hover", "scroll", "scroll_until":
		return false, ""
	}

	if hr, ok := action["high_risk"].(bool); ok && hr {
		reason, _ := action["risk_reason"].(string)
		if strings.TrimSpace(reason) == "" {
			reason = "model_flagged_high_risk"
		}
		return true, reason
	}

	if actName == "hotkey" {
		keys := extractStringSlice(action["keys"])
		var hasCmd, hasShift, hasQ, hasDel bool
		for _, k := range keys {
			switch strings.ToLower(strings.TrimSpace(k)) {
			case "cmd", "command", "meta":
				hasCmd = true
			case "shift":
				hasShift = true
			case "q":
				hasQ = true
			case "delete", "backspace", "del":
				hasDel = true
			}
		}
		if hasCmd && hasQ {
			return true, "high_risk_hotkey: cmd+q"
		}
		if hasCmd && hasShift && hasDel {
			return true, "high_risk_hotkey: cmd+shift+delete"
		}
	}

	var candidates []string
	if targetID, ok := extractInt(action["id"]); ok && targetID > 0 {
		for _, el := range elements {
			if el.ID == targetID && strings.TrimSpace(el.Text) != "" {
				candidates = append(candidates, el.Text)
			}
		}
	}
	for _, field := range []string{"text", "query", "label", "js"} {
		if s, ok := action[field].(string); ok && strings.TrimSpace(s) != "" {
			candidates = append(candidates, s)
		}
	}
	if strings.TrimSpace(goal) != "" {
		candidates = append(candidates, goal)
	}

	for _, text := range candidates {
		for _, kw := range highRiskZHKeywords {
			if strings.Contains(text, kw) {
				return true, "high_risk_keyword: " + kw
			}
		}
		if m := reHighRiskEN.FindStringSubmatch(text); len(m) >= 2 {
			return true, "high_risk_keyword: " + strings.ToLower(m[1])
		}
	}
	return false, ""
}

func extractStringSlice(raw any) []string {
	switch v := raw.(type) {
	case []string:
		return v
	case []any:
		out := make([]string, 0, len(v))
		for _, item := range v {
			if s, ok := item.(string); ok {
				out = append(out, s)
			}
		}
		return out
	default:
		return nil
	}
}

func extractInt(raw any) (int, bool) {
	switch v := raw.(type) {
	case int:
		return v, true
	case int32:
		return int(v), true
	case int64:
		return int(v), true
	case float64:
		return int(v), true
	default:
		return 0, false
	}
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
