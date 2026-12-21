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
	calcUnsafeClearTargets = []string{
		"文件", "磁盘", "回收站", "数据", "历史", "全部", "账户", "账号", "目录",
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
	return g.CheckRepeatBreakerWithLimit(signature, 3)
}

// CheckRepeatBreakerWithLimit trips after limit identical consecutive mutating actions.
func (g *Guardrail) CheckRepeatBreakerWithLimit(signature string, limit int) (tripped bool, count int) {
	if limit <= 0 {
		limit = 3
	}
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
	return g.repeatCount >= limit, g.repeatCount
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
	return ClassifyHighRiskActionForApp(action, elements, goal, "")
}

func isCalculatorAppName(app string) bool {
	l := strings.ToLower(strings.TrimSpace(app))
	return l == "计算器" || l == "calculator" || strings.Contains(l, "calculator") || strings.Contains(l, "计算器")
}

func hasCalcUnsafeClearTarget(text string) bool {
	for _, target := range calcUnsafeClearTargets {
		if strings.Contains(text, target) {
			return true
		}
	}
	return false
}

// ClassifyHighRiskActionForApp detects irreversible or destructive GUI actions requiring explicit user confirmation,
// applying app-scoped safe exemptions (e.g., Calculator "删除"/"清空" keypad buttons).
func ClassifyHighRiskActionForApp(action map[string]any, elements []protocol.UIElement, goal, frontmostApp string) (bool, string) {
	if len(action) == 0 {
		return false, ""
	}
	actName, _ := action["action"].(string)
	switch actName {
	case "annotate", "done", "hover", "scroll", "scroll_until", "open_app", "open_url", "wait":
		return false, ""
	}

	if hr, ok := action["high_risk"].(bool); ok && hr {
		reason, _ := action["risk_reason"].(string)
		if strings.TrimSpace(reason) == "" {
			reason = "model_flagged_high_risk"
		}
		return true, reason
	}

	isCalc := isCalculatorAppName(frontmostApp)

	if actName == "hotkey" {
		keys := extractStringSlice(action["keys"])
		var hasCmd, hasShift, hasQ, hasDel, hasCalcModeKey bool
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
			case "1", "2", "3":
				hasCalcModeKey = true
			}
		}
		if hasCmd && hasQ {
			return true, "high_risk_hotkey: cmd+q"
		}
		if hasCmd && hasShift && hasDel {
			return true, "high_risk_hotkey: cmd+shift+delete"
		}
		// Calculator view-mode switching hotkeys (Cmd+1/2/3) are non-destructive unless high_risk=true.
		if isCalc && len(keys) == 2 && hasCmd && hasCalcModeKey {
			return false, ""
		}
	}

	var targetIDs []int
	if targetID, ok := extractInt(action["id"]); ok && targetID > 0 {
		targetIDs = append(targetIDs, targetID)
	}
	targetIDs = append(targetIDs, extractIntSlice(action["ids"])...)

	var elementTexts []string
	if len(targetIDs) > 0 {
		elMap := make(map[int]string, len(elements))
		for _, el := range elements {
			if strings.TrimSpace(el.Text) != "" {
				elMap[el.ID] = el.Text
			}
		}
		for _, tid := range targetIDs {
			if txt, ok := elMap[tid]; ok {
				elementTexts = append(elementTexts, txt)
			}
		}
	}

	calcExemptedElement := false
	for _, text := range elementTexts {
		for _, kw := range highRiskZHKeywords {
			if isCalc && (kw == "删除" || kw == "清空") {
				if strings.Contains(text, kw) {
					calcExemptedElement = true
				}
				continue
			}
			if strings.Contains(text, kw) {
				return true, "high_risk_keyword: " + kw
			}
		}
		if m := reHighRiskEN.FindStringSubmatch(text); len(m) >= 2 {
			matched := strings.ToLower(m[1])
			if isCalc && matched == "delete" && strings.EqualFold(strings.TrimSpace(text), "delete") {
				calcExemptedElement = true
				continue
			}
			return true, "high_risk_keyword: " + matched
		}
	}

	if actName == "type_text" {
		submit, _ := action["submit"].(bool)
		if !submit {
			return false, ""
		}
	}

	// Only fall back to scanning goal when the action lacks a clean resolved target text
	// (e.g., bare click(x,y), unresolved click_id, hotkey, browser_control, type_text(submit=true),
	// or app-exempted Calculator keypad buttons).
	includeGoal := true
	switch actName {
	case "click_id", "click_sequence":
		if len(elementTexts) > 0 && !calcExemptedElement {
			includeGoal = false
		}
	case "click_text":
		if txt, _ := action["text"].(string); strings.TrimSpace(txt) != "" {
			includeGoal = false
		}
	}

	var actionAndGoalCandidates []string
	for _, field := range []string{"text", "query", "label", "js"} {
		if s, ok := action[field].(string); ok && strings.TrimSpace(s) != "" {
			actionAndGoalCandidates = append(actionAndGoalCandidates, s)
		}
	}
	if includeGoal && strings.TrimSpace(goal) != "" {
		actionAndGoalCandidates = append(actionAndGoalCandidates, goal)
	}

	for _, text := range actionAndGoalCandidates {
		for _, kw := range highRiskZHKeywords {
			// In Calculator, "清空" (e.g. "清空后计算") refers to clearing the display rather than wiping data,
			// unless paired with filesystem/account/history targets.
			if isCalc && kw == "清空" && !hasCalcUnsafeClearTarget(text) {
				continue
			}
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

func extractIntSlice(raw any) []int {
	switch v := raw.(type) {
	case []int:
		out := make([]int, 0, len(v))
		for _, id := range v {
			if id > 0 {
				out = append(out, id)
			}
		}
		return out
	case []int32:
		out := make([]int, 0, len(v))
		for _, id := range v {
			if id > 0 {
				out = append(out, int(id))
			}
		}
		return out
	case []int64:
		out := make([]int, 0, len(v))
		for _, id := range v {
			if id > 0 {
				out = append(out, int(id))
			}
		}
		return out
	case []float64:
		out := make([]int, 0, len(v))
		for _, id := range v {
			if int(id) > 0 {
				out = append(out, int(id))
			}
		}
		return out
	case []any:
		out := make([]int, 0, len(v))
		for _, item := range v {
			if id, ok := extractInt(item); ok && id > 0 {
				out = append(out, id)
			}
		}
		return out
	default:
		return nil
	}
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
