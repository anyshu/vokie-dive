package fastpath

import (
	"regexp"
	"strings"
	"sync"
	"time"
)

// RuleResult represents a zero-VLM L0 fast-path execution plan.
type RuleResult struct {
	Matched bool
	Intent  string
	Action  map[string]any
	Detail  string
}

var (
	reOpenApp       = regexp.MustCompile(`^(?:请|帮我|麻烦)?(?:打开|启动|切到|切换到)\s*([A-Za-z0-9\p{Han} ._-]{1,30}?)(?:吧|一下|应用|软件)?$`)
	reNewDoc        = regexp.MustCompile(`^(?:请|帮我|麻烦)?(?:新建|创建|再建)(?:一个|一份)?(?:空白)?(?:文档|文件|笔记|页面)(?:吧|一下)?$`)
	reSaveDoc       = regexp.MustCompile(`^(?:请|帮我|麻烦)?(?:保存|存一下)(?:当前)?(?:文档|文件)?(?:吧)?$`)
	reUndo          = regexp.MustCompile(`^(?:撤销|撤回|回退)(?:一步|刚才那步)?$`)
	reScrollMore    = regexp.MustCompile(`^(?:再|继续)?(?:往下|向上|往上|向下)?(?:滚|滑|翻)(?:一下|一点|一页|一段)?$`)
	reDeixisClick   = regexp.MustCompile(`^(?:点它|点这里|点这个|点击这里|打开这个)$`)
	reVolUp         = regexp.MustCompile(`^(?:声音大点|音量调大|调高音量|大声点)$`)
	reVolDown       = regexp.MustCompile(`^(?:声音小点|音量调小|调低音量|小声点)$`)
	reVolMute       = regexp.MustCompile(`^(?:静音|系统静音|关掉声音)$`)
	reTileMax       = regexp.MustCompile(`^(?:最大化|全屏窗口|铺满屏幕)$`)
	reTileLeft      = regexp.MustCompile(`^(?:窗口靠左|左半屏)$`)
	reTileRight     = regexp.MustCompile(`^(?:窗口靠右|右半屏)$`)
	reSelfCorrected = regexp.MustCompile(`(?:算了|别开|不要开|不对|换成|改成|撤销刚才)`)
)

// AppAliases normalizes common Chinese/English app names.
var AppAliases = map[string]string{
	"word":   "Microsoft Word",
	"微软word": "Microsoft Word",
	"excel":  "Microsoft Excel",
	"ppt":    "Microsoft PowerPoint",
	"访达":     "Finder",
	"备忘录":    "Notes",
	"计算器":    "Calculator",
	"浏览器":    "Google Chrome",
	"终端":     "Terminal",
	"微信":     "WeChat",
	"飞书":     "Lark",
}

type Engine struct {
	mu              sync.RWMutex
	lastScrollDY    int
	lastScrollAt    time.Time
	lastDeixisXY    []int
	lastDeixisAt    time.Time
	skills          map[string]SkillEntry
	nowFunc         func() time.Time
	scrollWindow    time.Duration
	deixisWindow    time.Duration
}

type SkillEntry struct {
	Goal      string         `json:"goal"`
	App       string         `json:"app"`
	Action    map[string]any `json:"action"`
	HitCount  int            `json:"hit_count"`
	UpdatedAt int64          `json:"updated_at"`
}

func NewEngine() *Engine {
	return &Engine{
		skills:       make(map[string]SkillEntry),
		nowFunc:      time.Now,
		scrollWindow: 15 * time.Second,
		deixisWindow: 60 * time.Second,
	}
}

func (e *Engine) RecordScroll(dy int) {
	e.mu.Lock()
	defer e.mu.Unlock()
	e.lastScrollDY = dy
	e.lastScrollAt = e.nowFunc()
}

func (e *Engine) RecordDeixis(xy []int) {
	if len(xy) < 2 {
		return
	}
	e.mu.Lock()
	defer e.mu.Unlock()
	e.lastDeixisXY = []int{xy[0], xy[1]}
	e.lastDeixisAt = e.nowFunc()
}

var compoundActionTokens = []string{
	"播放", "搜索", "搜", "查找", "找", "看", "观看", "输入", "写", "计算", "算",
	"点击", "点", "选择", "选", "跳转到", "跳转", "进入", "访问", "然后", "并且",
	"并", "再", "接着", "去", "在", "里面", "第", "集", "视频", "网页", "网站",
	"网址", "文档", "标题", "这个", "链接", "《", "》", "，", ",", "、", ":", "：",
}

// HasCompoundClause reports whether s contains compound action or clause tokens beyond a pure app-open request.
func HasCompoundClause(s string) bool {
	u := strings.TrimSpace(strings.TrimRight(s, "。！？，,.!?"))
	if u == "" {
		return false
	}
	if m := reOpenApp.FindStringSubmatch(u); len(m) == 2 && isPureAppTarget(strings.TrimSpace(m[1])) {
		return false
	}
	for _, tok := range compoundActionTokens {
		if strings.Contains(u, tok) {
			return true
		}
	}
	return false
}

func isPureAppTarget(raw string) bool {
	if raw == "" {
		return false
	}
	runes := []rune(raw)
	if len(runes) > 18 {
		return false
	}
	hasNonASCII := false
	for _, r := range runes {
		if r > 0x7F {
			hasNonASCII = true
			break
		}
	}
	if hasNonASCII && len(runes) < 2 {
		return false
	}
	if _, isKnownAlias := AppAliases[strings.ToLower(raw)]; isKnownAlias {
		return true
	}
	for _, tok := range compoundActionTokens {
		if strings.Contains(raw, tok) {
			return false
		}
	}
	return true
}

// Match attempts deterministic L0 routing before calling any LLM/VLM.
func (e *Engine) Match(utterance, frontmostApp, sessionMode string) RuleResult {
	u := strings.TrimSpace(strings.TrimRight(utterance, "。！？，,.!?"))
	if u == "" || reSelfCorrected.MatchString(u) {
		return RuleResult{}
	}

	// Don't hijack free-form dictation prose as commands except explicit open/new/save/deixis
	inWriting := sessionMode == "co_writing" || sessionMode == "dictation"

	if m := reOpenApp.FindStringSubmatch(u); len(m) == 2 && !inWriting {
		raw := strings.TrimSpace(m[1])
		if isPureAppTarget(raw) {
			appName := raw
			if alias, ok := AppAliases[strings.ToLower(raw)]; ok {
				appName = alias
			}
			return RuleResult{
				Matched: true,
				Intent:  "gui_fast",
				Action:  map[string]any{"action": "open_app", "name": appName, "wait_settle": true},
				Detail:  "L0 open_app(" + appName + ")",
			}
		}
	}

	if reNewDoc.MatchString(u) && isEditorApp(frontmostApp) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "hotkey", "keys": []string{"cmd", "n"}, "wait_settle": true},
			Detail:  "L0 Cmd+N new doc in " + frontmostApp,
		}
	}

	if reSaveDoc.MatchString(u) && isEditorApp(frontmostApp) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "hotkey", "keys": []string{"cmd", "s"}, "wait_settle": false},
			Detail:  "L0 Cmd+S save in " + frontmostApp,
		}
	}

	if !inWriting && reUndo.MatchString(u) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "hotkey", "keys": []string{"cmd", "z"}, "wait_settle": false},
			Detail:  "L0 Cmd+Z undo",
		}
	}

	if reVolUp.MatchString(u) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "system_volume", "delta": 12},
			Detail:  "L0 volume up",
		}
	}
	if reVolDown.MatchString(u) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "system_volume", "delta": -12},
			Detail:  "L0 volume down",
		}
	}
	if reVolMute.MatchString(u) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "system_volume", "mute": true},
			Detail:  "L0 mute",
		}
	}

	if !inWriting && reTileMax.MatchString(u) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "window_tile", "layout": "maximize"},
			Detail:  "L0 window maximize",
		}
	}
	if !inWriting && reTileLeft.MatchString(u) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "window_tile", "layout": "left_half"},
			Detail:  "L0 window left_half",
		}
	}
	if !inWriting && reTileRight.MatchString(u) {
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "window_tile", "layout": "right_half"},
			Detail:  "L0 window right_half",
		}
	}

	// 15s scroll continuation
	if !inWriting && reScrollMore.MatchString(u) {
		dy := -420
		if strings.Contains(u, "上") {
			dy = 420
		} else {
			e.mu.RLock()
			if e.nowFunc().Sub(e.lastScrollAt) <= e.scrollWindow && e.lastScrollDY != 0 {
				dy = e.lastScrollDY
			}
			e.mu.RUnlock()
		}
		e.RecordScroll(dy)
		return RuleResult{
			Matched: true,
			Intent:  "gui_fast",
			Action:  map[string]any{"action": "scroll", "dy": dy},
			Detail:  "L0 scroll continuation",
		}
	}

	// 60s deixis direct click at human pointer
	if reDeixisClick.MatchString(u) {
		e.mu.RLock()
		xy := e.lastDeixisXY
		age := e.nowFunc().Sub(e.lastDeixisAt)
		e.mu.RUnlock()
		if len(xy) >= 2 && age <= e.deixisWindow {
			return RuleResult{
				Matched: true,
				Intent:  "gui_fast",
				Action:  map[string]any{"action": "click", "x": xy[0], "y": xy[1], "count": 1},
				Detail:  "L0 deixis click",
			}
		}
	}

	return RuleResult{}
}

func isEditorApp(app string) bool {
	l := strings.ToLower(app)
	for _, kw := range []string{"word", "notes", "备忘录", "pages", "notion", "obsidian", "typora", "textedit", "文本编辑", "wps", "docs", "code", "cursor"} {
		if strings.Contains(l, kw) {
			return true
		}
	}
	return false
}

// SaveSkill caches a verified deterministic action, strictly excluding secure_input and dry_run.
func (e *Engine) SaveSkill(app, goal string, action map[string]any, secureInput, dryRun bool) bool {
	if secureInput || dryRun || strings.TrimSpace(goal) == "" || len(action) == 0 {
		return false
	}
	key := skillKey(app, goal)
	e.mu.Lock()
	defer e.mu.Unlock()
	cp := make(map[string]any, len(action))
	for k, v := range action {
		cp[k] = v
	}
	e.skills[key] = SkillEntry{
		Goal:      strings.TrimSpace(goal),
		App:       strings.TrimSpace(app),
		Action:    cp,
		HitCount:  1,
		UpdatedAt: e.nowFunc().Unix(),
	}
	return true
}

func (e *Engine) LookupSkill(app, goal string) (SkillEntry, bool) {
	key := skillKey(app, goal)
	e.mu.Lock()
	defer e.mu.Unlock()
	entry, ok := e.skills[key]
	if ok {
		entry.HitCount++
		e.skills[key] = entry
	}
	return entry, ok
}

func (e *Engine) ListSkills() []SkillEntry {
	e.mu.RLock()
	defer e.mu.RUnlock()
	out := make([]SkillEntry, 0, len(e.skills))
	for _, v := range e.skills {
		out = append(out, v)
	}
	return out
}

func (e *Engine) DeleteSkill(app, goal string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if app == "" && goal == "" {
		e.skills = make(map[string]SkillEntry)
		return
	}
	delete(e.skills, skillKey(app, goal))
}

// UtteranceMentionsApp reports whether utterance mentions canonicalApp or any of its aliases (case-insensitive).
func UtteranceMentionsApp(utterance, canonicalApp string) bool {
	u := strings.ToLower(strings.TrimSpace(utterance))
	canon := strings.ToLower(strings.TrimSpace(canonicalApp))
	if u == "" || canon == "" {
		return false
	}
	if strings.Contains(u, canon) {
		return true
	}
	for alias, mapped := range AppAliases {
		if strings.EqualFold(mapped, canonicalApp) && strings.Contains(u, strings.ToLower(alias)) {
			return true
		}
	}
	return false
}

func skillKey(app, goal string) string {
	return strings.ToLower(strings.TrimSpace(app)) + "::" + strings.ToLower(strings.TrimSpace(goal))
}
