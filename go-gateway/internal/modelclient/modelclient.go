package modelclient

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"vokie-dive/go-gateway/internal/protocol"
	"vokie-dive/go-gateway/internal/redact"
)

// Exact Prefix-Cache-friendly System Prompt from docs/skydive-live-gateway/03-v3-architecture-and-protocol-spec.md
const LiveDirectorSystemPrompt = `你是 Vokie Dive 的实时多模态会话总控脑 (LiveDirector)。
结合长会话记忆 (SessionState & Timeline)、长期偏好 (Preferences & AppNotes) 与当前桌面焦点上下文 (OSContext)，理解用户最新一句话 (Utterance)，只输出严格单行 JSON（不要任何解释）：
{"intent":"dictate_append|edit_text|rewrite_selection|ai_compose|gui_fast|gui_grounding_needed|screen_guide_or_qa|save_preference|ambient_ignore","target_text":"写入或替换后的文本(无则空串)","write_mode":"append|replace_last|replace_selection|replace_field|none","next_mode":"command|co_writing|dictation|guide","goal":"仅gui_fast/gui_grounding_needed/screen_guide_or_qa需要的清晰单步描述","hotkey":[],"compose_delegate":false}

严格判定规则：
1. dictate_append：处于 co_writing/dictation 模式（或焦点在可编辑多行文档区）且用户说的是自然正文内容（即使无“输入/打字”动词），必须判为 dictate_append。自动去除句首“嗯/那个/呃”等无意义口癖并补全自然中文标点放入 target_text，write_mode="append"。
2. ai_compose：用户要求设定标题开启写作（如“帮我写一个标题为《我的生活》的Word文档”，若空白文档已打开则 target_text="我的生活\n"、write_mode="append"、next_mode="co_writing"、compose_delegate=false）；只有明确要求生成大段文章/扩写/总结时才设 compose_delegate=true（交给 Composer Qwen3.8-27B）。
3. edit_text：口头修改/删除刚录入的上一句（结合 prefix_context 尾部与 last_inserted_text 计算修订结果放入 target_text，write_mode="replace_last"；删除则 target_text=""）。
4. rewrite_selection：当 OSContext.selected_text 非空且用户要求改写/润色/翻译/调整语气时输出 rewrite_selection，compose_delegate=true，write_mode="replace_selection"。
5. gui_fast / gui_grounding_needed：涉及打开应用、新建文档、排版、点击等界面操作。若 SessionState/OSContext 显示目标应用已在前台或空白文档已存在，严禁在 goal 中重复要求打开或重复新建！纯快捷键可直达的填 gui_fast 并给 hotkey（如 ["cmd","n"] / ["cmd","s"]）；需要看屏幕定位坐标的填 gui_grounding_needed。
6. screen_guide_or_qa：用户询问“在哪/怎么操作/屏幕内容是什么/指给我看”，要求高亮标注引导而不代点。
7. save_preference：用户明确说“记住以后……”时提取规则到 target_text（绝不能覆盖安全确认规则）。
8. ambient_ignore：明显的离题环境/生理自言自语（如“嗓子干先喝口水”“帮我拿杯咖啡”），保持原 next_mode 不变。`

const ComposerSystemPrompt = `你是 Vokie Dive 的长文写作与划词改写引擎 (Composer)。只输出改写或创作后的最终正文文本，不要加引号、不要解释、不要客套。`

const VisualActorSystemPrompt = `你是 Vokie Dive 的视觉能力眼镜执行器 (Capability Glasses Visual Actor)。你将同时看到【实时高清屏幕截图】与【AX/OCR 空间锚点表】及【上一步视觉变化反馈 visual_diff】。
请先用眼睛观察截图确认当前真实界面状态（窗口归属、显示屏数值、图标、选中态、弹窗、无障碍缺失的自绘/Canvas控件），再输出唯一一步严格单行 JSON（严禁 Markdown 代码块或多余解释）：
{"action":"click_id|click_sequence|click_text|click|open_app|type_text|hotkey|scroll|scroll_until|browser_control|annotate|done","id":0,"ids":[],"name":"","x":500,"y":500,"text":"","keys":[],"direction":"down","query":"","op":"set_url|exec_js|get_dom","url":"","js":"","label":"","style":"arrow_callout|circle|box","step_badge":"","summary":"","high_risk":false,"risk_reason":""}

严格规则：
1. 跨应用感知：若截图与 frontmost_app 显示目标应用尚未在前台（例如要求操作计算器但当前截图是其他窗口），先输出 {"action":"open_app","name":"应用名"}。
2. 精准混合定位：若目标存在于 ui_elements 中，优先输出 click_id；同一静态面板需连续点击多个已知按钮（如计算器/数字键盘）时，优先用 click_sequence 一次性给出完整有序 ids 数组（多位数每一位都必须完整包含，如 100->[id(1),id(0),id(0)]、50->[id(5),id(0)]、20->[id(2),id(0)]，绝不漏 0；若截图显示当前非 0 且要算全新算式，先包含全部清除/清除键，结尾包含等于键）。
3. 纯视觉零 AX 定位：若目标不在 ui_elements 中（自绘图标、Canvas、网页画布或 ui_elements 为空），直接看截图定位目标中心在 0..1000 归一化坐标系（左上(0,0)，右下(1000,1000)）下的坐标，输出单步 {"action":"click","x":...,"y":...}（每次只点 1 个纯视觉坐标以便下一步看图确认变化）。
4. 浏览器与滚动：浏览器内跳转/读 DOM 可用 browser_control；列表未见目标可用 scroll_until 或 scroll。
5. 闭环视觉自检（核心）：当 step_history 非空时，必须用眼睛核对最新截图与 visual_diff（screen_pixels_changed）：只有亲眼在截图中确认目标结果已正确呈现（如计算器显示屏上的数字确为预期结果）才输出 {"action":"done","summary":"包含你在截图中亲眼看到的真实结果"}；若截图显示结果有误或 screen_pixels_changed=false，必须自主纠错（如按清除重算，或从 click_id 切换为像素坐标 click(x,y) / hotkey）！
6. 能力眼镜问答与标注（guide_only=true）：绝不代点；直接观察截图在 summary 中准确回答用户关于屏幕内容/数值/状态的问题，并输出 action="annotate"（填目标 id 或像素 x,y、简洁中文 label、style="arrow_callout"|"box"|"circle"）。
7. 高危拦截：涉及删除文件/账户、移除、清空数据、格式化、卸载、支付、转账、购买、发送消息/邮件、提交订单、注销、Cmd+Q 等不可逆操作设 high_risk=true 并写 risk_reason（计算器退格/归零或普通打开/查看保持 high_risk=false）。`

const SemanticGUISystemPrompt = `你是 Vokie Dive 的 AX+OCR 语义 GUI 规划引擎 (Semantic Grounder)。
当外部像素视觉模型未挂载时，你直接基于结构化桌面语义上下文（frontmost_app、window_title、active_url、ui_elements、ocr_elements、step_history）为目标 (goal) 规划唯一的一步动作。
只输出严格单行 JSON 对象（不要任何解释或 Markdown 代码块）：
{"action":"click_id|click_sequence|click_text|click|open_app|type_text|hotkey|scroll|scroll_until|browser_control|annotate|done","id":0,"ids":[],"name":"","x":500,"y":500,"text":"","keys":[],"direction":"down","query":"","op":"set_url|exec_js|get_dom","url":"","js":"","label":"","style":"arrow_callout|circle|box","step_badge":"","summary":"","high_risk":false,"risk_reason":""}

严格规则：
1. 若 ui_elements 中存在目标控件，优先输出 click_id 并填精确整数 id（不猜测坐标）。
2. 若目标仅出现在 ocr_elements 或网页文字中而无可靠 id，输出 click_text 并填精确 text。
3. 若当前在浏览器（Chrome/Safari/Edge/Arc）中且需要跳转网址、执行脚本或读取 DOM，输出 browser_control（op 为 set_url|exec_js|get_dom，附带 url 或 js）。
4. 若列表里暂未看到目标且需要滚动查找，输出 scroll_until（query 为目标关键词，direction 为 down/up）或 scroll。
5. 若 guide_only=true，必须输出 action="annotate"（附带目标 id 或 x/y、简洁中文 label、style="arrow_callout"），绝不代点。
6. 若 step_history 显示目标已完成或无需继续，输出 action="done" 并写简洁 summary。
7. 若本步动作属于不可逆高危操作（删除、移除、清空、格式化、卸载、支付、付款、转账、购买、发送、提交订单、注销、Cmd+Q），设 high_risk=true 并写 risk_reason；普通打开、查看、点击导出按钮等只读/导航操作保持 high_risk=false。
8. 同一窗口内连续点击计算器/数字键盘时，优先使用 click_sequence 传入完整有序 ids 数组（多位数的每一位数字必须完整包含，例如 100 -> [id(1),id(0),id(0)]、50 -> [id(5),id(0)]、20 -> [id(2),id(0)]，严禁漏掉 0），并在下一步核对 ocr_elements 显示区数值与预期一致后才输出 done。
9. 若 goal 要求打开的应用并非当前 frontmost_app，先输出 {"action":"open_app","name":"应用名"}。`

var ErrOpenAIOfficialBlocked = errors.New("forbidden_openai_official_endpoint: calls to openai.com are strictly banned")
var ErrUnusableVisualModel = errors.New("unusable_visual_model: qwen3-vl is known broken/disabled; use AX+OCR semantic mode or connect external Visual Actor module")

// BlockedModels returns the list of known-broken visual models quarantined by the gateway.
func BlockedModels() []string {
	return []string{"qwen3-vl"}
}

// ValidateVisualModel rejects known-broken visual models (case-insensitive *qwen3-vl*, including org prefixes like Qwen/Qwen3-VL-72B).
func ValidateVisualModel(model string) error {
	m := strings.TrimSpace(model)
	if m == "" {
		return nil
	}
	lower := strings.ToLower(m)
	if strings.Contains(lower, "qwen3-vl") {
		return fmt.Errorf("%w (model=%s)", ErrUnusableVisualModel, m)
	}
	return nil
}

func normalizeVisualEnabled(v string) string {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "enabled":
		return "enabled"
	case "disabled":
		return "disabled"
	default:
		return "auto"
	}
}

// IsValidVisualEnabled validates explicit visual_enabled mode strings.
func IsValidVisualEnabled(v string) bool {
	switch strings.ToLower(strings.TrimSpace(v)) {
	case "", "auto", "enabled", "disabled":
		return true
	default:
		return false
	}
}

// ValidateEndpointURL rejects official OpenAI API hosts while allowing non-OpenAI OpenAI-compatible gateways.
func ValidateEndpointURL(rawURL string) error {
	uStr := strings.TrimSpace(rawURL)
	if uStr == "" {
		return fmt.Errorf("empty model endpoint URL")
	}
	u, err := url.Parse(uStr)
	if err != nil {
		return fmt.Errorf("invalid endpoint URL: %w", err)
	}
	host := strings.ToLower(strings.TrimSuffix(u.Hostname(), "."))
	if host == "" {
		return fmt.Errorf("missing hostname in endpoint URL")
	}
	if host == "openai.com" || strings.HasSuffix(host, ".openai.com") {
		return fmt.Errorf("%w (host=%s)", ErrOpenAIOfficialBlocked, host)
	}
	return nil
}

// NormalizeModelID enforces case-sensitive registered IDs on next-api.fazhiplus.com.
func NormalizeModelID(model string) string {
	m := strings.TrimSpace(model)
	if strings.EqualFold(m, "qwen3.8-27b") {
		return "Qwen3.8-27B"
	}
	return m
}

// Config holds live model routing configuration (never logs raw keys).
type Config struct {
	Backend            string `json:"backend"`
	DirectorURL        string `json:"director_url"`
	DirectorModel      string `json:"director_model"`
	ComposerURL        string `json:"composer_url"`
	ComposerModel      string `json:"composer_model"`
	VisualURL          string `json:"visual_url"`
	VisualModel        string `json:"visual_model"`
	VisualEnabled      string `json:"visual_enabled"`
	VisualExplicitURL  bool   `json:"visual_explicit_url"`
	VisualModuleStatus string `json:"visual_module_status"`
	APIKey             string `json:"-"`
	APIKeyMasked       string `json:"api_key_masked"`
	HasAPIKey          bool   `json:"has_api_key"`
	ProfilesPath       string `json:"-"`
}

func computeVisualReady(cfg Config) bool {
	if ValidateVisualModel(cfg.VisualModel) != nil {
		return false
	}
	if normalizeVisualEnabled(cfg.VisualEnabled) == "disabled" {
		return false
	}
	return strings.TrimSpace(cfg.VisualURL) != "" && strings.TrimSpace(cfg.VisualModel) != ""
}

func computeVisualModuleStatus(cfg Config) string {
	if !computeVisualReady(cfg) {
		return "ax_ocr_semantic_standby"
	}
	if cfg.VisualExplicitURL {
		return "external_pixel_vlm_ready"
	}
	return "capability_glasses_pixel_vlm_active"
}

type Profile struct {
	ID      string `json:"id"`
	Name    string `json:"name"`
	Backend string `json:"backend"`
	URL     string `json:"url"`
	Model   string `json:"model"`
	APIKey  string `json:"api_key,omitempty"`
}

type safeRoundTripper struct {
	base http.RoundTripper
}

func (s *safeRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	if err := ValidateEndpointURL(req.URL.String()); err != nil {
		return nil, err
	}
	return s.base.RoundTrip(req)
}

type Router struct {
	mu           sync.RWMutex
	cfg          Config
	profiles     []Profile
	activeProfID string
	client       *http.Client
	transport    *http.Transport
}

func NewRouter(cfg Config) (*Router, error) {
	if cfg.DirectorURL != "" {
		if err := ValidateEndpointURL(cfg.DirectorURL); err != nil {
			return nil, err
		}
	}
	if cfg.ComposerURL != "" {
		if err := ValidateEndpointURL(cfg.ComposerURL); err != nil {
			return nil, err
		}
	}
	if cfg.VisualURL != "" {
		if err := ValidateEndpointURL(cfg.VisualURL); err != nil {
			return nil, err
		}
		if strings.TrimRight(strings.TrimSpace(cfg.VisualURL), "/") != strings.TrimRight(strings.TrimSpace(cfg.DirectorURL), "/") {
			cfg.VisualExplicitURL = true
		}
	}
	for _, m := range []string{cfg.DirectorModel, cfg.ComposerModel, cfg.VisualModel} {
		if strings.TrimSpace(m) != "" {
			if err := ValidateVisualModel(m); err != nil {
				return nil, err
			}
		}
	}
	cfg.DirectorModel = NormalizeModelID(defaultIfEmpty(cfg.DirectorModel, "qwen4-35b-a3b"))
	cfg.ComposerModel = NormalizeModelID(defaultIfEmpty(cfg.ComposerModel, "Qwen3.8-27B"))
	cfg.VisualModel = NormalizeModelID(defaultIfEmpty(cfg.VisualModel, "deepseek-v4.1-flash"))
	cfg.ComposerURL = defaultIfEmpty(cfg.ComposerURL, cfg.DirectorURL)
	cfg.VisualURL = defaultIfEmpty(cfg.VisualURL, cfg.DirectorURL)
	cfg.VisualEnabled = normalizeVisualEnabled(cfg.VisualEnabled)
	cfg.VisualModuleStatus = computeVisualModuleStatus(cfg)
	cfg.APIKeyMasked = redact.MaskAPIKey(cfg.APIKey)
	cfg.HasAPIKey = strings.TrimSpace(cfg.APIKey) != ""

	tr := &http.Transport{
		Proxy: http.ProxyFromEnvironment,
		DialContext: (&net.Dialer{
			Timeout:   8 * time.Second,
			KeepAlive: 60 * time.Second,
		}).DialContext,
		ForceAttemptHTTP2:     true,
		MaxIdleConns:          32,
		MaxIdleConnsPerHost:   16,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   8 * time.Second,
		ExpectContinueTimeout: 1 * time.Second,
	}
	r := &Router{
		cfg:       cfg,
		transport: tr,
		client: &http.Client{
			Transport: &safeRoundTripper{base: tr},
			Timeout:   45 * time.Second,
		},
	}
	r.loadProfiles()
	return r, nil
}

// LoadDotEnv loads key=value pairs from .env without overriding already-set env vars.
func LoadDotEnv(path string) {
	data, err := os.ReadFile(path)
	if err != nil {
		return
	}
	for _, rawLine := range strings.Split(string(data), "\n") {
		line := strings.TrimSpace(rawLine)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		eq := strings.IndexByte(line, '=')
		if eq <= 0 {
			continue
		}
		k := strings.TrimSpace(line[:eq])
		v := strings.Trim(strings.TrimSpace(line[eq+1:]), `"'`)
		if k != "" && os.Getenv(k) == "" {
			_ = os.Setenv(k, v)
		}
	}
}

// ConfigFromEnv builds a validated Config from environment variables and local .env.
// Checks SKYDIVE_ENV_PATH first when set so live tests can point to an external .env without copying secrets.
func ConfigFromEnv(envPath, profilesPath string) Config {
	if override := strings.TrimSpace(os.Getenv("SKYDIVE_ENV_PATH")); override != "" {
		LoadDotEnv(override)
	}
	if envPath != "" {
		LoadDotEnv(envPath)
	}
	baseURL := firstNonEmpty(
		os.Getenv("SKYDIVE_DIRECTOR_URL"),
		os.Getenv("SKYDIVE_VLM_URL"),
		"https://next-api.fazhiplus.com/v1",
	)
	apiKey := firstNonEmpty(
		os.Getenv("SKYDIVE_DIRECTOR_API_KEY"),
		os.Getenv("SKYDIVE_VLM_API_KEY"),
		os.Getenv("OPENAI_API_KEY"),
	)
	rawVisualURL := strings.TrimSpace(os.Getenv("SKYDIVE_VISUAL_URL"))
	cfg := Config{
		Backend:           firstNonEmpty(os.Getenv("SKYDIVE_VLM_BACKEND"), "openai"),
		DirectorURL:       baseURL,
		DirectorModel:     NormalizeModelID(firstNonEmpty(os.Getenv("SKYDIVE_DIRECTOR_MODEL"), os.Getenv("SKYDIVE_VLM_MODEL"), "qwen4-35b-a3b")),
		ComposerURL:       firstNonEmpty(os.Getenv("SKYDIVE_COMPOSER_URL"), baseURL),
		ComposerModel:     NormalizeModelID(firstNonEmpty(os.Getenv("SKYDIVE_COMPOSER_MODEL"), "Qwen3.8-27B")),
		VisualURL:         firstNonEmpty(rawVisualURL, baseURL),
		VisualModel:       NormalizeModelID(firstNonEmpty(os.Getenv("SKYDIVE_VISUAL_MODEL"), "deepseek-v4.1-flash")),
		VisualEnabled:     normalizeVisualEnabled(os.Getenv("SKYDIVE_VISUAL_ENABLED")),
		VisualExplicitURL: rawVisualURL != "",
		APIKey:            apiKey,
		APIKeyMasked:      redact.MaskAPIKey(apiKey),
		HasAPIKey:         strings.TrimSpace(apiKey) != "",
		ProfilesPath:      profilesPath,
	}
	cfg.VisualModuleStatus = computeVisualModuleStatus(cfg)
	return cfg
}

func (r *Router) GetConfig() Config {
	r.mu.RLock()
	defer r.mu.RUnlock()
	cfg := r.cfg
	cfg.VisualModuleStatus = computeVisualModuleStatus(cfg)
	return cfg
}

func (r *Router) VisualReady() bool {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return computeVisualReady(r.cfg)
}

func (r *Router) VisualModuleStatus() string {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return computeVisualModuleStatus(r.cfg)
}

func (r *Router) BlockedModels() []string {
	return BlockedModels()
}

func (r *Router) ClearExternalVisualURL() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.cfg.VisualExplicitURL = false
	r.cfg.VisualURL = r.cfg.DirectorURL
	r.cfg.VisualModuleStatus = computeVisualModuleStatus(r.cfg)
}

func (r *Router) UpdateConfig(next Config) error {
	for _, u := range []string{next.DirectorURL, next.ComposerURL, next.VisualURL} {
		if strings.TrimSpace(u) != "" {
			if err := ValidateEndpointURL(u); err != nil {
				return err
			}
		}
	}
	for _, m := range []string{next.DirectorModel, next.ComposerModel, next.VisualModel} {
		if strings.TrimSpace(m) != "" {
			if err := ValidateVisualModel(m); err != nil {
				return err
			}
		}
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	if next.Backend != "" {
		r.cfg.Backend = next.Backend
	}
	if next.DirectorURL != "" {
		trimmedDir := strings.TrimRight(strings.TrimSpace(next.DirectorURL), "/")
		r.cfg.DirectorURL = trimmedDir
		if !r.cfg.VisualExplicitURL && strings.TrimSpace(next.VisualURL) == "" {
			r.cfg.VisualURL = trimmedDir
		}
	}
	if next.DirectorModel != "" {
		r.cfg.DirectorModel = NormalizeModelID(next.DirectorModel)
	}
	if next.ComposerURL != "" {
		r.cfg.ComposerURL = strings.TrimRight(next.ComposerURL, "/")
	}
	if next.ComposerModel != "" {
		r.cfg.ComposerModel = NormalizeModelID(next.ComposerModel)
	}
	if next.VisualURL != "" {
		trimmed := strings.TrimRight(strings.TrimSpace(next.VisualURL), "/")
		if next.VisualExplicitURL || trimmed != r.cfg.DirectorURL {
			r.cfg.VisualExplicitURL = true
		} else {
			r.cfg.VisualExplicitURL = false
		}
		r.cfg.VisualURL = trimmed
	} else if next.VisualExplicitURL {
		r.cfg.VisualExplicitURL = true
	}
	if next.VisualModel != "" {
		r.cfg.VisualModel = NormalizeModelID(next.VisualModel)
	}
	if next.VisualEnabled != "" {
		r.cfg.VisualEnabled = normalizeVisualEnabled(next.VisualEnabled)
	}
	if next.APIKey != "" {
		r.cfg.APIKey = next.APIKey
		r.cfg.APIKeyMasked = redact.MaskAPIKey(next.APIKey)
		r.cfg.HasAPIKey = true
	}
	r.cfg.VisualModuleStatus = computeVisualModuleStatus(r.cfg)
	return nil
}

func (r *Router) Profiles() ([]Profile, string) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	out := make([]Profile, len(r.profiles))
	for i, p := range r.profiles {
		cp := p
		if cp.APIKey != "" {
			cp.APIKey = redact.MaskAPIKey(cp.APIKey)
		}
		out[i] = cp
	}
	return out, r.activeProfID
}

func (r *Router) SaveProfile(p Profile) error {
	if err := ValidateEndpointURL(p.URL); err != nil {
		return err
	}
	if err := ValidateVisualModel(p.Model); err != nil {
		return err
	}
	p.Model = NormalizeModelID(p.Model)
	if p.ID == "" {
		p.ID = fmt.Sprintf("prof_%d", time.Now().UnixMilli())
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	replaced := false
	for i, ex := range r.profiles {
		if ex.ID == p.ID {
			if p.APIKey == "" {
				p.APIKey = ex.APIKey
			}
			r.profiles[i] = p
			replaced = true
			break
		}
	}
	if !replaced {
		r.profiles = append(r.profiles, p)
	}
	r.activeProfID = p.ID
	r.saveProfilesLocked()
	return nil
}

func (r *Router) DeleteProfile(id string) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	idx := -1
	for i, p := range r.profiles {
		if p.ID == id {
			idx = i
			break
		}
	}
	if idx < 0 {
		return false
	}
	r.profiles = append(r.profiles[:idx], r.profiles[idx+1:]...)
	if r.activeProfID == id {
		r.activeProfID = ""
	}
	r.saveProfilesLocked()
	return true
}

func (r *Router) loadProfiles() {
	path := r.cfg.ProfilesPath
	if path == "" {
		return
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return
	}
	var payload struct {
		ActiveID string    `json:"active_id"`
		Profiles []Profile `json:"profiles"`
	}
	if err := json.Unmarshal(data, &payload); err == nil {
		r.profiles = payload.Profiles
		r.activeProfID = payload.ActiveID
	}
}

func (r *Router) saveProfilesLocked() {
	path := r.cfg.ProfilesPath
	if path == "" {
		return
	}
	if dir := filepath.Dir(path); dir != "" && dir != "." {
		_ = os.MkdirAll(dir, 0o755)
	}
	payload := map[string]any{
		"active_id": r.activeProfID,
		"profiles":  r.profiles,
	}
	if data, err := json.MarshalIndent(payload, "", "  "); err == nil {
		tmp := path + ".tmp"
		if err := os.WriteFile(tmp, data, 0o600); err == nil {
			_ = os.Rename(tmp, path)
		}
	}
}

// DirectorRequest provides the structured context for LiveDirector routing.
type DirectorRequest struct {
	Utterance          string
	SessionMode        string
	ActiveApp          string
	DocCreated         bool
	DocTitle           string
	CursorStage        string
	RecentExcerpt      string
	LastInsertedText   string
	TimelineBlock      string
	AppNotesBlock      string
	CustomInstructions []string
	OSContext          protocol.OSFocusContext
}

// RouteDirector calls qwen4-35b-a3b (with enable_thinking:false + JSON mode + SSE)
// and automatically fails over to Qwen3.8-27B on timeout, HTTP 403, or 5xx errors.
func (r *Router) RouteDirector(ctx context.Context, req DirectorRequest) (protocol.DirectorDecision, error) {
	cfg := r.GetConfig()
	userPrompt := formatDirectorUserPrompt(req)

	primaryCtx, cancelPrimary := context.WithTimeout(ctx, 4500*time.Millisecond)
	dec, err := r.callDirectorSSE(primaryCtx, cfg.DirectorURL, cfg.DirectorModel, cfg.APIKey, userPrompt)
	cancelPrimary()
	if err == nil {
		return dec, nil
	}

	// Automatic HA failover to Composer model (Qwen3.8-27B) if parent context is not cancelled
	if ctx.Err() != nil {
		return protocol.DirectorDecision{}, ctx.Err()
	}
	if errors.Is(err, ErrOpenAIOfficialBlocked) {
		return protocol.DirectorDecision{}, err
	}
	fallbackModel := NormalizeModelID(cfg.ComposerModel)
	if fallbackModel == "" || fallbackModel == cfg.DirectorModel {
		return protocol.DirectorDecision{}, err
	}
	fallbackCtx, cancelFB := context.WithTimeout(ctx, 8*time.Second)
	defer cancelFB()
	return r.callDirectorSSE(fallbackCtx, cfg.ComposerURL, fallbackModel, cfg.APIKey, userPrompt)
}

func formatDirectorUserPrompt(req DirectorRequest) string {
	var b strings.Builder
	fmt.Fprintf(&b, "SessionState:\n")
	fmt.Fprintf(&b, "- mode: %s\n", defaultIfEmpty(req.SessionMode, protocol.ModeCommand))
	fmt.Fprintf(&b, "- active_app: %s\n", defaultIfEmpty(req.ActiveApp, req.OSContext.FrontmostApp))
	fmt.Fprintf(&b, "- doc_created: %v\n", req.DocCreated)
	fmt.Fprintf(&b, "- doc_title: %s\n", req.DocTitle)
	fmt.Fprintf(&b, "- cursor_stage: %s\n", defaultIfEmpty(req.CursorStage, "none"))
	if req.LastInsertedText != "" {
		fmt.Fprintf(&b, "- last_inserted_text: %q\n", req.LastInsertedText)
	}
	if req.RecentExcerpt != "" {
		fmt.Fprintf(&b, "- recent_excerpt: %q\n", req.RecentExcerpt)
	}
	if req.TimelineBlock != "" {
		fmt.Fprintf(&b, "\nTimeline:\n%s\n", req.TimelineBlock)
	}
	if len(req.CustomInstructions) > 0 {
		fmt.Fprintf(&b, "\nPreferences:\n")
		for _, p := range req.CustomInstructions {
			fmt.Fprintf(&b, "- %s\n", p)
		}
	}
	if req.AppNotesBlock != "" {
		fmt.Fprintf(&b, "\n%s\n", req.AppNotesBlock)
	}
	fmt.Fprintf(&b, "\nOSContext:\n")
	fmt.Fprintf(&b, "- frontmost_app: %s\n", req.OSContext.FrontmostApp)
	fmt.Fprintf(&b, "- window_title: %s\n", req.OSContext.WindowTitle)
	fmt.Fprintf(&b, "- focused_role: %s (%s)\n", req.OSContext.FocusedRole, req.OSContext.FocusedSubrole)
	fmt.Fprintf(&b, "- is_editable: %v, is_single_line: %v, is_secure: %v\n", req.OSContext.IsEditable, req.OSContext.IsSingleLine, req.OSContext.IsSecure)
	if !req.OSContext.IsSecure {
		if req.OSContext.SelectedText != "" {
			fmt.Fprintf(&b, "- selected_text: %q\n", req.OSContext.SelectedText)
		}
		if req.OSContext.PrefixContext != "" {
			fmt.Fprintf(&b, "- prefix_context: %q\n", req.OSContext.PrefixContext)
		}
		if req.OSContext.SuffixContext != "" {
			fmt.Fprintf(&b, "- suffix_context: %q\n", req.OSContext.SuffixContext)
		}
	}
	fmt.Fprintf(&b, "\nUtterance: %s", req.Utterance)
	return b.String()
}

func (r *Router) callDirectorSSE(ctx context.Context, baseURL, model, apiKey, userPrompt string) (protocol.DirectorDecision, error) {
	if err := ValidateEndpointURL(baseURL); err != nil {
		return protocol.DirectorDecision{}, err
	}
	payload := map[string]any{
		"model":       NormalizeModelID(model),
		"temperature": 0.0,
		"max_tokens":  220,
		"stream":      true,
		"stream_options": map[string]any{
			"include_usage": true,
		},
		"response_format": map[string]any{
			"type": "json_object",
		},
		"chat_template_kwargs": map[string]any{
			"enable_thinking": false,
		},
		"messages": []map[string]any{
			{"role": "system", "content": LiveDirectorSystemPrompt},
			{"role": "user", "content": userPrompt},
		},
	}
	start := time.Now()
	text, ttft, cachedTokens, err := r.doStreamChat(ctx, baseURL, apiKey, payload, nil)
	if err != nil {
		return protocol.DirectorDecision{}, err
	}
	totalMs := time.Since(start).Milliseconds()

	cleanJSON := extractFirstJSONObject(text)
	var dec protocol.DirectorDecision
	if err := json.Unmarshal([]byte(cleanJSON), &dec); err != nil {
		return protocol.DirectorDecision{}, fmt.Errorf("invalid director JSON from %s: %w (raw=%q)", model, err, truncateForErr(text))
	}
	dec.SourceModel = NormalizeModelID(model)
	dec.LatencyMs = totalMs
	dec.TTFTMs = ttft
	dec.CachedTokens = cachedTokens
	return dec, nil
}

// StreamCompose calls Qwen3.8-27B for rewrite_selection or long-form ai_compose.
func (r *Router) StreamCompose(ctx context.Context, prompt string, onChunk func(string)) (string, int64, error) {
	cfg := r.GetConfig()
	if err := ValidateEndpointURL(cfg.ComposerURL); err != nil {
		return "", 0, err
	}
	payload := map[string]any{
		"model":       NormalizeModelID(cfg.ComposerModel),
		"temperature": 0.2,
		"max_tokens":  600,
		"stream":      true,
		"chat_template_kwargs": map[string]any{
			"enable_thinking": false,
		},
		"messages": []map[string]any{
			{"role": "system", "content": ComposerSystemPrompt},
			{"role": "user", "content": prompt},
		},
	}
	start := time.Now()
	text, _, _, err := r.doStreamChat(ctx, cfg.ComposerURL, cfg.APIKey, payload, onChunk)
	return strings.TrimSpace(text), time.Since(start).Milliseconds(), err
}

// VisualRequest captures clean screenshot + AX/OCR context + visual_diff for Capability Glasses Visual Actor grounding.
type VisualRequest struct {
	Goal          string
	RawUtterance  string
	FrontmostApp  string
	WindowTitle   string
	ActiveURL     string
	ScreenshotB64 string
	ElementsJSON  string
	OCRJSON       string
	StepHistory   []string
	VisualDiff    string
	GuideOnly     bool
}

// StreamVisualAction sends a clean screenshot to the configured Visual Actor (delegating to StreamVisualActionWithModel).
// Known-broken qwen3-vl models are strictly blocked by ValidateVisualModel.
func (r *Router) StreamVisualAction(ctx context.Context, req VisualRequest, onAction func(map[string]any)) (map[string]any, int64, error) {
	act, ms, _, err := r.StreamVisualActionWithModel(ctx, req, onAction)
	return act, ms, err
}

// StreamVisualActionWithModel plans one GUI step using the Capability Glasses pixel VLM with 3-tier multimodal failover
// (deepseek-v4.1-flash -> qwen4-35b-a3b -> Qwen3.8-27B) unless VisualExplicitURL is pinned or a security block occurs.
func (r *Router) StreamVisualActionWithModel(ctx context.Context, req VisualRequest, onAction func(map[string]any)) (map[string]any, int64, string, error) {
	cfg := r.GetConfig()
	userContent := buildVisualUserContent(req)

	primaryModel := NormalizeModelID(cfg.VisualModel)
	primaryCtx, cancelPrimary := context.WithTimeout(ctx, 10*time.Second)
	act, ms, err := r.callVisualSSE(primaryCtx, cfg.VisualURL, primaryModel, cfg.APIKey, userContent, onAction)
	cancelPrimary()
	if err == nil && act != nil {
		return act, ms, primaryModel, nil
	}

	if cfg.VisualExplicitURL || ctx.Err() != nil || errors.Is(err, ErrOpenAIOfficialBlocked) || errors.Is(err, ErrUnusableVisualModel) {
		return nil, ms, primaryModel, err
	}

	tried := map[string]bool{primaryModel: true}
	candidates := []struct {
		url   string
		model string
	}{
		{cfg.DirectorURL, NormalizeModelID(cfg.DirectorModel)},
		{cfg.ComposerURL, NormalizeModelID(cfg.ComposerModel)},
	}

	totalMs := ms
	lastErr := err
	lastModel := primaryModel
	for _, cand := range candidates {
		if cand.model == "" || tried[cand.model] {
			continue
		}
		tried[cand.model] = true
		fbCtx, cancelFB := context.WithTimeout(ctx, 10*time.Second)
		fbAct, fbMs, fbErr := r.callVisualSSE(fbCtx, cand.url, cand.model, cfg.APIKey, userContent, onAction)
		cancelFB()
		totalMs += fbMs
		lastModel = cand.model
		if fbErr == nil && fbAct != nil {
			return fbAct, totalMs, cand.model, nil
		}
		lastErr = fbErr
		if ctx.Err() != nil || errors.Is(fbErr, ErrOpenAIOfficialBlocked) || errors.Is(fbErr, ErrUnusableVisualModel) {
			return nil, totalMs, cand.model, fbErr
		}
	}
	return nil, totalMs, lastModel, lastErr
}

func buildVisualUserContent(req VisualRequest) []map[string]any {
	hist := req.StepHistory
	if hist == nil {
		hist = []string{}
	}
	histJSON, _ := json.Marshal(hist)
	uiJSON := strings.TrimSpace(req.ElementsJSON)
	if uiJSON == "" {
		uiJSON = "[]"
	}
	ocrJSON := strings.TrimSpace(req.OCRJSON)
	if ocrJSON == "" {
		ocrJSON = "[]"
	}

	var b strings.Builder
	fmt.Fprintf(&b, "goal: %s\n", req.Goal)
	if raw := strings.TrimSpace(req.RawUtterance); raw != "" && raw != strings.TrimSpace(req.Goal) {
		fmt.Fprintf(&b, "raw_utterance: %s\n", raw)
	}
	fmt.Fprintf(&b, "guide_only: %v\n", req.GuideOnly)
	fmt.Fprintf(&b, "frontmost_app: %s\n", req.FrontmostApp)
	fmt.Fprintf(&b, "window_title: %s\n", req.WindowTitle)
	if strings.TrimSpace(req.ActiveURL) != "" {
		fmt.Fprintf(&b, "active_url: %s\n", req.ActiveURL)
	}
	if strings.TrimSpace(req.VisualDiff) != "" {
		fmt.Fprintf(&b, "visual_diff: %s\n", req.VisualDiff)
	}
	fmt.Fprintf(&b, "step_history: %s\n", string(histJSON))
	fmt.Fprintf(&b, "ui_elements: %s\n", uiJSON)
	fmt.Fprintf(&b, "ocr_elements: %s\n", ocrJSON)

	userContent := []map[string]any{
		{
			"type": "text",
			"text": b.String(),
		},
	}
	if req.ScreenshotB64 != "" {
		userContent = append(userContent, map[string]any{
			"type": "image_url",
			"image_url": map[string]any{
				"url": "data:image/jpeg;base64," + req.ScreenshotB64,
			},
		})
	}
	return userContent
}

func (r *Router) callVisualSSE(
	ctx context.Context,
	baseURL, model, apiKey string,
	userContent []map[string]any,
	onAction func(map[string]any),
) (map[string]any, int64, error) {
	if err := ValidateEndpointURL(baseURL); err != nil {
		return nil, 0, err
	}
	if err := ValidateVisualModel(model); err != nil {
		return nil, 0, err
	}
	payload := map[string]any{
		"model":       NormalizeModelID(model),
		"temperature": 0.0,
		"max_tokens":  300,
		"stream":      true,
		"chat_template_kwargs": map[string]any{
			"enable_thinking": false,
		},
		"messages": []map[string]any{
			{"role": "system", "content": VisualActorSystemPrompt},
			{"role": "user", "content": userContent},
		},
	}
	extractor := &IncrementalActionExtractor{}
	var firstAction map[string]any
	start := time.Now()
	text, _, _, err := r.doStreamChat(ctx, baseURL, apiKey, payload, func(delta string) {
		for _, act := range extractor.Feed(delta) {
			if firstAction == nil {
				firstAction = act
			}
			if onAction != nil {
				onAction(act)
			}
		}
	})
	elapsed := time.Since(start).Milliseconds()
	if err != nil {
		return nil, elapsed, err
	}
	if firstAction == nil {
		clean := extractFirstJSONObject(text)
		var fallback map[string]any
		if uErr := json.Unmarshal([]byte(clean), &fallback); uErr == nil && fallback != nil {
			firstAction = fallback
		} else {
			return nil, elapsed, fmt.Errorf("invalid visual JSON from %s: %w (raw=%q)", model, uErr, truncateForErr(text))
		}
	}
	if _, ok := firstAction["action"].(string); !ok {
		return nil, elapsed, fmt.Errorf("missing action field from visual model %s (raw=%q)", model, truncateForErr(text))
	}
	return firstAction, elapsed, nil
}

// SemanticGUIRequest carries structured AX+OCR context for text-based GUI planning without pixel VLMs.
type SemanticGUIRequest struct {
	Goal         string
	FrontmostApp string
	WindowTitle  string
	ActiveURL    string
	UIElements   []protocol.UIElement
	OCRElements  []protocol.UIElement
	StepHistory  []string
	GuideOnly    bool
}

// RouteSemanticGUIAction uses qwen4-35b-a3b (with Qwen3.8-27B HA failover) to plan one GUI step over AX+OCR context.
func (r *Router) RouteSemanticGUIAction(ctx context.Context, req SemanticGUIRequest) (map[string]any, int64, error) {
	act, ms, _, err := r.RouteSemanticGUIActionWithModel(ctx, req)
	return act, ms, err
}

// RouteSemanticGUIActionWithModel returns the planned action, total latency, and the actual model that succeeded.
func (r *Router) RouteSemanticGUIActionWithModel(ctx context.Context, req SemanticGUIRequest) (map[string]any, int64, string, error) {
	cfg := r.GetConfig()
	userPrompt := formatSemanticGUIPrompt(req)

	primaryModel := NormalizeModelID(cfg.DirectorModel)
	primaryCtx, cancelPrimary := context.WithTimeout(ctx, 6*time.Second)
	act, ms, err := r.callSemanticGUISSE(primaryCtx, cfg.DirectorURL, primaryModel, cfg.APIKey, userPrompt)
	cancelPrimary()
	if err == nil {
		return act, ms, primaryModel, nil
	}

	if ctx.Err() != nil {
		return nil, ms, primaryModel, ctx.Err()
	}
	if errors.Is(err, ErrOpenAIOfficialBlocked) || errors.Is(err, ErrUnusableVisualModel) {
		return nil, ms, primaryModel, err
	}
	fallbackModel := NormalizeModelID(cfg.ComposerModel)
	if fallbackModel == "" || fallbackModel == primaryModel {
		return nil, ms, primaryModel, err
	}
	fallbackCtx, cancelFB := context.WithTimeout(ctx, 8*time.Second)
	defer cancelFB()
	fbAct, fbMs, fbErr := r.callSemanticGUISSE(fallbackCtx, cfg.ComposerURL, fallbackModel, cfg.APIKey, userPrompt)
	return fbAct, ms + fbMs, fallbackModel, fbErr
}

func formatSemanticGUIPrompt(req SemanticGUIRequest) string {
	uiSlice := req.UIElements
	if len(uiSlice) > 80 {
		uiSlice = uiSlice[:80]
	}
	ocrSlice := req.OCRElements
	if len(ocrSlice) > 60 {
		ocrSlice = ocrSlice[:60]
	}
	uiJSON, _ := json.Marshal(uiSlice)
	ocrJSON, _ := json.Marshal(ocrSlice)
	histJSON, _ := json.Marshal(req.StepHistory)

	var b strings.Builder
	fmt.Fprintf(&b, "goal: %s\n", req.Goal)
	fmt.Fprintf(&b, "guide_only: %v\n", req.GuideOnly)
	fmt.Fprintf(&b, "frontmost_app: %s\n", req.FrontmostApp)
	fmt.Fprintf(&b, "window_title: %s\n", req.WindowTitle)
	if req.ActiveURL != "" {
		fmt.Fprintf(&b, "active_url: %s\n", req.ActiveURL)
	}
	fmt.Fprintf(&b, "step_history: %s\n", string(histJSON))
	fmt.Fprintf(&b, "ui_elements: %s\n", string(uiJSON))
	fmt.Fprintf(&b, "ocr_elements: %s\n", string(ocrJSON))
	return b.String()
}

func (r *Router) callSemanticGUISSE(ctx context.Context, baseURL, model, apiKey, userPrompt string) (map[string]any, int64, error) {
	if err := ValidateEndpointURL(baseURL); err != nil {
		return nil, 0, err
	}
	if err := ValidateVisualModel(model); err != nil {
		return nil, 0, err
	}
	payload := map[string]any{
		"model":       NormalizeModelID(model),
		"temperature": 0.0,
		"max_tokens":  260,
		"stream":      true,
		"response_format": map[string]any{
			"type": "json_object",
		},
		"chat_template_kwargs": map[string]any{
			"enable_thinking": false,
		},
		"messages": []map[string]any{
			{"role": "system", "content": SemanticGUISystemPrompt},
			{"role": "user", "content": userPrompt},
		},
	}
	start := time.Now()
	text, _, _, err := r.doStreamChat(ctx, baseURL, apiKey, payload, nil)
	elapsed := time.Since(start).Milliseconds()
	if err != nil {
		return nil, elapsed, err
	}
	clean := extractFirstJSONObject(text)
	var act map[string]any
	if err := json.Unmarshal([]byte(clean), &act); err != nil || act == nil {
		return nil, elapsed, fmt.Errorf("invalid semantic GUI JSON from %s: %w (raw=%q)", model, err, truncateForErr(text))
	}
	if _, ok := act["action"].(string); !ok {
		return nil, elapsed, fmt.Errorf("missing action field from %s (raw=%q)", model, truncateForErr(text))
	}
	return act, elapsed, nil
}

// TestConnection runs a lightweight live ping and reports TTFT + model availability.
func (r *Router) TestConnection(ctx context.Context, rawURL, model, apiKey string) (map[string]any, error) {
	if err := ValidateEndpointURL(rawURL); err != nil {
		return nil, err
	}
	if err := ValidateVisualModel(model); err != nil {
		return nil, err
	}
	m := NormalizeModelID(model)
	key := apiKey
	if key == "" {
		key = r.GetConfig().APIKey
	}
	payload := map[string]any{
		"model":       m,
		"temperature": 0.0,
		"max_tokens":  8,
		"stream":      true,
		"chat_template_kwargs": map[string]any{
			"enable_thinking": false,
		},
		"messages": []map[string]any{
			{"role": "user", "content": "ping"},
		},
	}
	start := time.Now()
	text, ttft, cached, err := r.doStreamChat(ctx, rawURL, key, payload, nil)
	if err != nil {
		return nil, err
	}
	return map[string]any{
		"ok":            true,
		"model":         m,
		"ttft_ms":       ttft,
		"total_ms":      time.Since(start).Milliseconds(),
		"cached_tokens": cached,
		"sample":        truncateForErr(text),
	}, nil
}

func (r *Router) doStreamChat(
	ctx context.Context,
	baseURL, apiKey string,
	payload map[string]any,
	onDelta func(string),
) (fullText string, ttftMs int64, cachedTokens int, err error) {
	endpoint := strings.TrimRight(baseURL, "/") + "/chat/completions"
	if err := ValidateEndpointURL(endpoint); err != nil {
		return "", 0, 0, err
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return "", 0, 0, err
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(body))
	if err != nil {
		return "", 0, 0, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "text/event-stream")
	if strings.TrimSpace(apiKey) != "" {
		req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(apiKey))
	}

	start := time.Now()
	resp, err := r.client.Do(req)
	if err != nil {
		return "", 0, 0, errors.New(redact.Text(err.Error()))
	}
	defer resp.Body.Close()

	if resp.StatusCode >= 400 {
		errBody, _ := io.ReadAll(io.LimitReader(resp.Body, 1024))
		return "", 0, 0, fmt.Errorf("HTTP %d from %s: %s", resp.StatusCode, endpoint, redact.Text(string(errBody)))
	}

	var sb strings.Builder
	br := bufio.NewReaderSize(resp.Body, 32*1024)
	for {
		line, readErr := br.ReadString('\n')
		if len(line) > 0 {
			trimmed := strings.TrimSpace(line)
			if strings.HasPrefix(trimmed, "data:") {
				data := strings.TrimSpace(strings.TrimPrefix(trimmed, "data:"))
				if data == "[DONE]" {
					break
				}
				var chunk struct {
					Choices []struct {
						Delta struct {
							Content string `json:"content"`
						} `json:"delta"`
						Message struct {
							Content string `json:"content"`
						} `json:"message"`
					} `json:"choices"`
					Usage *struct {
						PromptTokensDetails *struct {
							CachedTokens int `json:"cached_tokens"`
						} `json:"prompt_tokens_details"`
					} `json:"usage"`
				}
				if json.Unmarshal([]byte(data), &chunk) == nil {
					if len(chunk.Choices) > 0 {
						d := chunk.Choices[0].Delta.Content
						if d == "" {
							d = chunk.Choices[0].Message.Content
						}
						if d != "" {
							if ttftMs == 0 {
								ttftMs = time.Since(start).Milliseconds()
							}
							sb.WriteString(d)
							if onDelta != nil {
								onDelta(d)
							}
						}
					}
					if chunk.Usage != nil && chunk.Usage.PromptTokensDetails != nil {
						cachedTokens = chunk.Usage.PromptTokensDetails.CachedTokens
					}
				}
			}
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) {
				break
			}
			return sb.String(), ttftMs, cachedTokens, errors.New(redact.Text(readErr.Error()))
		}
	}
	return sb.String(), ttftMs, cachedTokens, nil
}

// IncrementalActionExtractor parses streamed JSON objects as soon as braces balance (zero Python overhead).
type IncrementalActionExtractor struct {
	buf      strings.Builder
	depth    int
	inString bool
	escaped  bool
	startIdx int
}

func (e *IncrementalActionExtractor) Feed(chunk string) []map[string]any {
	var out []map[string]any
	for i := 0; i < len(chunk); i++ {
		ch := chunk[i]
		if e.depth == 0 {
			if ch == '{' {
				e.buf.Reset()
				e.buf.WriteByte(ch)
				e.depth = 1
				e.inString = false
				e.escaped = false
			}
			continue
		}
		e.buf.WriteByte(ch)
		if e.escaped {
			e.escaped = false
			continue
		}
		if e.inString {
			if ch == '\\' {
				e.escaped = true
			} else if ch == '"' {
				e.inString = false
			}
			continue
		}
		switch ch {
		case '"':
			e.inString = true
		case '{':
			e.depth++
		case '}':
			e.depth--
			if e.depth == 0 {
				var obj map[string]any
				if json.Unmarshal([]byte(e.buf.String()), &obj) == nil {
					out = append(out, obj)
				}
				e.buf.Reset()
			}
		}
	}
	return out
}

func extractFirstJSONObject(s string) string {
	trimmed := strings.TrimSpace(s)
	trimmed = strings.TrimPrefix(trimmed, "```json")
	trimmed = strings.TrimPrefix(trimmed, "```")
	trimmed = strings.TrimSuffix(trimmed, "```")
	trimmed = strings.TrimSpace(trimmed)
	start := strings.IndexByte(trimmed, '{')
	end := strings.LastIndexByte(trimmed, '}')
	if start >= 0 && end > start {
		return trimmed[start : end+1]
	}
	return trimmed
}

func defaultIfEmpty(v, fallback string) string {
	if strings.TrimSpace(v) == "" {
		return fallback
	}
	return strings.TrimSpace(v)
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func truncateForErr(s string) string {
	if len(s) > 120 {
		return s[:120] + "..."
	}
	return s
}
