# 03 · Vokie Dive v3.0 虚拟端到端 Live 网关架构与协议规范

---

## 一、v3.0 进程拓扑与数据流

采用 **2 个核心原生常驻进程 + 1 个可选本机 MLX 协处理器**（彻底移除多余的 `python/model_worker.py` 转发层）：

```text
┌──────────────────────────────────────────────────────────────────────────────┐
│ 1. macos-host (100% Swift 原生客户端 · 感知 / 叠加视觉 / 安全原子执行)         │
│  • Audio: CoreAudio 16kHz (<10ms 本地 SoftHold) + Vokie QUIC+Opus / LocalASR │
│  • Focus: AXObserver -> OSFocusContext (可编辑性、光标前500后200字、选中文本)   │
│  • Vision: 动态多屏 12fps SCStream + Round 7 增量 OCR + 弹窗事件 + Clean 原图   │
│  • Actuation: 锚点校验 TextMutationEngine (append/replace_last/rewrite_sel)  │
│               + S1 回滚日志 + PasteboardVault + 幽灵光标双速档 + Soft Yield    │
│               + Option+D 混输还焦 + 多样式教学标注 + TTS 自回声抑制            │
└──────────────────────────────────────┬───────────────────────────────────────┘
                                       │ 统一双向 WebSocket `/live/v1` (别名 `/host`)
                                       ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 2. go-gateway (Go 1.24 单二进制 · 唯一状态真源 & 直连模型路由 · 随时可上云)    │
│  • LiveSessionKernel: 30m TTL + 停顿时间轴 + 全局偏好 + Round 7 .app_notes    │
│  • Duplex Scheduler: 两阶段 SoftHold + S0~S3 可回滚抢跑 + 分模式自适应断句     │
│  • Fastpath & Guards: L0 快路径 + SkillCache + 弹窗/漂移/高危护栏 + 全链路脱敏 │
│  • Native HTTP/2 + SSE Model Router (硬禁 api.openai.com，<1ms epoch 断流):  │
│     ├─► A800 `qwen4-35b-a3b`  (LiveDirector: 意图/去口癖标点/AX规划, ~205ms) │
│     ├─► A800 `Qwen3.8-27B`    (Composer: 划词改写/长文共创/Director 热备)     │
│     └─► 5090 `holo4-27b-nvfp4` (Clean 图 GUI 定位 + 2× Retina ROI 重试)       │
│  • 配套 CLI: `skydive-mcp` (7 个 MCP 工具) + `skydive-doctor` (脱敏体检)       │
└──────────────────────────────────────┬───────────────────────────────────────┘
                                       │ (仅在本机启用 Apple Silicon MLX 时按需连接)
                                       ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 3. python/jev_worker.py (:18761 · 仅执行本地 MLX 模型张量推理)                 │
│  • Qwen-Audio-3.1-Jev-Tiny 声纹校验 / 话轮结束打分（内存数组流化，无盘写阻塞）  │
│  • 可选挂载本地 MLX Qwen3-VL-4B `/v1/chat/completions` 断网离线兜底端点       │
└──────────────────────────────────────────────────────────────────────────────┘
```

---

## 二、统一 `/live/v1` WebSocket 协议规范（兼容 `/host`）

### 2.1 上行事件（Swift `SkydiveHost` → Go `go-gateway`）

| `type` | 载荷关键字段 | 说明 |
| :--- | :--- | :--- |
| **`hello`** | `installed_apps`, `capabilities` (含 `"os_focus_context"`, `"anchor_write"`, `"soft_yield"`, `"desktop_events"`, `"browser_control"`, `"scroll_until"`, `"voice_engine_switch"`), `voice_engine` | 建连握手与能力声明 |
| **Binary Frame** | 16kHz int16 mono 160ms PCM | 透传至可选 `jev_worker.py` 做声纹/话轮评估 |
| **`asr`** | `text`, `is_final`, `engine` (`"vokie"`\|`"local_duplex"`), `endpoint_final`, `vad_onset_ms` | 流式转写增量与定稿 |
| **`user_text_turn`** | `text`, `mode` (`"steer_or_append"`\|`"command"`), `return_focus_pid` | `Option+D` 浮层键盘混输，并入同一 `LiveSessionKernel` |
| **`context.os_state`** | 见第三节 `OSFocusContext` 完整字段（`<1.5KB`，密码框自动脱敏置空） | 事件驱动上报焦点/光标/选区变更（静默无变化 0 流量） |
| **`desktop.event`** | `kind` (`"popup_or_menu_opened"`\|`"visual_transition_state"`\|`"active_display_changed"`\|`"tts_speaking_state"`), `bounds`, `state`, `display_id`, `tts_text` | 主动视觉/音频事件触发（无需持续上传视频帧） |
| **`human_yield_start`** | `reason` (`"mouse_move"`\|`"mouse_click"`\|`"user_typing_hud"`), `human_cursor_xy: [x, y]`, `frontmost_pid` | 软让权（暂停执行但不销毁会话）并携带鼠标激光指针坐标 |
| **`emergency_stop`** | `reason` (`"esc_double"`\|`"hud_stop"`), `clear_queue`, `pause_listening` | 硬终止并递增 `epoch` |
| **`instant_executed`** | `text`, `label`, `elapsed_ms` | 前端本地快捷键回写会话时间轴 |
| **`observe_response`** | 单次 `Codable` 编码的 `ObservationEnvelope`（内含 `type`, `request_id`, `screenshot_b64`, `roi_b64`, `ui_elements`, `ocr_elements`, `observation_epoch`, `frontmost_pid`, `active_url`） | 消除双重序列化 |
| **`execute_result`** | `request_id`, `epoch`, `result`（含 `ok`, `error`, `secure_field`, `active_tiles`, `frontmost_app`, `anchor`, `tx_id`） | 动作执行回执 |
| **`browser_control_result`** | `request_id`, `result` | 浏览器原生桥接回执 |
| **`rpc_response`** | `request_id`, `result`（如 `validate_target` 返回 `{"valid": bool, "reason": string}`） | 保留 Round 7 通用 RPC 响应路由 |

### 2.2 下行事件（Go `go-gateway` → Swift `SkydiveHost`）

| `type` | 载荷关键字段 | 说明 |
| :--- | :--- | :--- |
| **`session.state`** | `epoch`, `session_id`, `mode` (`"command"`\|`"co_writing"`\|`"dictation"`\|`"guide"`\|`"yielded"`), `badge`, `active_app`, `doc_title`, `speed_profile` (`"default"`\|`"fastest"`), `suppress_local_instant`, `soft_hold_ms` | 同步会话主状态；`suppress_local_instant=true` 禁止 `LocalDuplexSpeech` 短令误抢 |
| **`hud_state`** | 完整保留现网字段（`speech_prob`, `in_speech`, `running_task`, `step_text`, `queued_count`, `pending_confirmation`, `cursorless`, `dry_run`, `continuous_execution`, `voice_engine`）+ `session_mode`, `session_badge`, `speed_profile` | 100% 向下兼容驱动 `setPreindexSuppressed` 与 UI 更新 |
| **`preindex_screen`** | `reason` (`"vad_onset"`\|`"app_switch"`) | Round 7 预索引触发 |
| **`validate_target`** | `request_id`, `expected_pid`, `expected_epoch` | Round 7 高危确认后二次防漂移核验 |
| **`observe_request`** | `request_id`, `epoch`, `som_mode` (`"clean"`\|`"ax_only"`), `roi_focus: [x,y]`, `region_union_popup: bool` | 按需拉帧（默认 `clean` 原图 + 可选 2× Retina ROI / 弹窗联合裁剪） |
| **`execute_action`** | `request_id`, `epoch`, `tx_id`（可选 S1 事务 ID）, `spec_tier` (`"S0"`..`"S3"`), `action`（含 `write_mode`, `expected_old`, `allow_secure`, `speed_profile`, `annotate_style`） | 下发原子动作或幽灵光标预滑行 |
| **`rollback_speculative`** | `request_id`, `tx_id` | 撤回 S1 投机窗口切换（恢复 `prev_frontmost_pid` 并按需隐藏临时打开的 App） |
| **`browser_control`** | `request_id`, `op`, `app`, `pid`, `url`/`js` | 浏览器原生控制 |
| **`abort_execution`** | `epoch` | 原子取消在途滑鼠/键盘/拖动并释放按键 |
| **`voice_say` / `voice_stop`** | `text` | 极短可打断语音回执 |
| **`feedback_sound`** | `kind` (`"enqueued"`\|`"done"`\|`"confirm"`\|`"stopped"`\|`"yielded"`) | 原生音效微反馈 |
| **`preview_box` / `clear_annotations`** | `element`, `color`, `style`, `step_badge`, `duration` | 多样式屏幕导师标注控制 |

---

## 三、Swift 端核心子系统设计

### 3.1 `OSFocusContext` 光标邻域感知（`ScreenObserver.swift`）

```swift
struct OSFocusContext: Codable, Equatable, Sendable {
    let frontmost_app: String
    let frontmost_pid: Int32
    let window_title: String
    let focused_role: String          // e.g. AXTextArea, AXTextField, AXLayoutArea
    let focused_subrole: String       // e.g. AXSearchField, AXSecureTextField
    let focused_element_hash: UInt64  // 供安全态与锚点缓存使用
    let is_editable: Bool             // 联合 role / AXEditable / AXSelectedTextRange / AXInsertionPointLineNumber 判定
    let is_single_line: Bool          // 严格守卫 Cmd+A：仅 AXSearchField 或单行 AXTextField 为 true
    let is_secure: Bool               // 经 isElementOrAncestorSecure 祖先链判定，缓存 1.5s
    let selected_range_loc: Int?      // UTF-16 offset
    let selected_range_len: Int?      // UTF-16 length
    let selected_text: String         // 上限 2000 chars（is_secure 时强制为空）
    let prefix_context: String        // 光标前 500 chars（O(1) kAXStringForRangeParameterizedAttribute）
    let suffix_context: String        // 光标后 200 chars（is_secure 时强制为空）
    let active_url: String
    let human_cursor_xy: [Int]?       // 软让权/开口时归一化 [0..1000] 坐标，支撑“指哪打哪”
}
```

- **主动激活无障碍**：在 `NSWorkspace.didActivateApplicationNotification` 时即对 Electron/Chromium/Word 设置 `AXManualAccessibility = true` 与 `AXEnhancedUserInterface = true`，确保无需等待截图就能读取焦点与选区。
- **Canvas 应用划词兜底**：仅当 AX 返回 `selected_text == ""` 且话语含显式选区指代（「选中的」「这段话」「改得更…」「润色」「翻译这段」）时，执行 `50ms` 无损 `Cmd+C` 探测（通过 `PasteboardVault` 完整保护原剪贴板）。

### 3.2 锚点校验 `TextMutationEngine`（`ActionExecutor.swift`）

维护 `LastDictationAnchor { pid, elementHash, injectedText, graphemeCount, utf16Range, timestamp }`：

1. **`write_mode = "append"`**（口述续写与标题写入默认）：
   - 强制 `allow_secure = false`（除非单独的登录指令通道）；
   - 当目标应用已聚焦时**绝不点击 `AXTextArea` 几何中心**；`cursorless` 下**绝不调用 `kAXValueAttribute` 全量覆写**；
   - 跳过 `Cmd+A + Backspace`，直接在当前光标安全注入并记录新锚点。
2. **`write_mode = "replace_last"`**（`edit_last` / `undo_last`）：
   - **Step A**：读取实时 `prefix_context`，与 `expected_old`（允许 ±3 字符智能标点/中英空格归一化）匹配计算真实 `actualMatchedSuffix`；
   - **Step B（原生 AX 路径）**：若控件支持写 `kAXSelectedTextRangeAttribute` 与 `kAXSelectedTextAttribute`，直接原子替换；
   - **Step C（Word/Electron 路径）**：按 `actualMatchedSuffix.count`（**Swift Grapheme 字素簇数量**）发送 `Shift+Left`，**回读 `kAXSelectedTextAttribute` 核对一致**后再粘贴（空串则 `Backspace` 删除）；
   - **Step D（防误删熔断）**：若光标已移走导致后缀不匹配，**立即拒绝盲删**并返回 `{ok: false, error: "cursor_moved", live_prefix, live_suffix}` 交由 `LiveDirector` 重判。
3. **`write_mode = "replace_selection"`**（划词改写 `rewrite_selection`）：
   - 校验实时 `selected_text` 哈希与触发时一致后，直接覆盖选区（不一致则返回 `selection_changed`）。
4. **`write_mode = "replace_field"`**：
   - 仅在 `OSFocusContext.is_single_line == true` 时允许执行 `Cmd+A + Backspace`；多行文档一律降级报错拒绝清空。
5. **密码框硬约束**：
   - 在按钮自愈偏移（`effectiveTID`）和 `clickByID` 聚焦**之后**二次校验 `isElementOrAncestorSecure`；
   - 一旦 `targetIsSecure == true`，无论密码长度是否 `>20` 字符，**一律强制走 `typeUnicodeDirect`**，严禁写入剪贴板。

### 3.3 串行多类型 `PasteboardVault`
- 使用独立串行执行器包裹「快照 → 写入临时内容 + `org.nspasteboard.TransientType` / `AutoGeneratedType` → `Cmd+V` → `180ms` 后核对 `changeCount` 恢复」。
- 完整备份 `NSPasteboardItem` 下所有类型（`public.png`、`public.file-url`、`public.rtf`、`public.html`、`public.utf8-plain-text` 等，单次上限 8MB）。
- 连续流式口述多句间隔 `<0.65s` 时通过串行锁排队执行，彻底杜绝句 2 把句 1 当成原剪贴板覆盖。

---

## 四、Go 网关核心子系统设计

### 4.1 `LiveSessionKernel`（`go-gateway/internal/session/`）
- **生命周期**：空闲 TTL 默认 `30 分钟`（`SKYDIVE_SESSION_TTL_SEC=1800`）；`Option+Space` 静音只暂停收音，**绝不销毁会话**；`Reset Memory` 一键清理短期会话（可选同时清理 `SkillCache` 与偏好）。
- **三层记忆**：
  1. `WorkingState`：`mode`、`active_app`、`doc_created`、`doc_title`、`cursor_stage`（`none|empty_doc|title|body`）、`last_dictation_anchor`、`recent_excerpt`（最近 600 字正文上下文）；
  2. `RollingTimeline`：最近 20 轮交互记录，每条显式携带 `idle_gap_sec`（注入 Prompt 如 `[+3m05s idle]`）；
  3. `PersistentMemory`：全局 `custom_instructions`（`.skydive_preferences.json`）+ Round 7 每应用规则（`.app_notes.json`，最大 20 应用 × 5 条 × 240 字）。
- **并发取消**：`epoch atomic.Uint64` + `context.WithCancelCause`。硬急停或实时纠偏时原子 `epoch++` 并 `cancel()`，`<1ms` 切断 A800 / 5090 在途 HTTP/2 SSE 流。

### 4.2 `S0–S3` 四级投机事务与 `SpeculativeJournalEntry`
- **`S0`（零副作用，`0ms`）**：切窗/开口预索引、Prefix Cache 预热、**AI 幽灵光标预滑行到位但不点击**。
- **`S1`（可逆窗口动作，闭合子句 `>=300ms`）**：`open_app` / `hover` / `scroll` / `focus_input`；记录 `SpeculativeJournalEntry{tx_id, prev_frontmost_pid, app_was_running, prev_scroll_dy}`。后半句出现撤回/改口（「算了」「别开」「换成」）时立即下发 `rollback_speculative(tx_id)`。
- **`S2`（锚点流式文本）**：口述内容实时绑定 `LastDictationAnchor`，句中自纠（「今年我是——不对，去年夏天我是……」）原地锚点替换。
- **`S3`（不可逆动作，永不投机）**：`submit=true`、发送/提交/删除/支付按钮点击、`Cmd+W/Q`，严格等待语义话轮定稿与安全确认。

### 4.3 两阶段 `SoftHold` 抗误触打断（`go-gateway/internal/duplex/`）
1. **Stage 1（`t = 0ms`，本地 VAD 起振）**：Swift 立即进入 `250ms` `SoftHold`（仅暂停即将按下的鼠标/粘贴/回车，**不取消**在途 VLM/Director SSE 流，不递增 `epoch`）。
2. **Stage 2（`t = 180–300ms`）**：
   - 无 ASR Token（咳嗽/清嗓/敲键盘）或命中 `NON_PREEMPTING_AMBIENT_PHRASES` → 立即释放 `SoftHold`，无损继续；
   - 新增有效子句 → 追加进 `LiveSessionKernel` 增量推进；
   - 命中急停/放弃/纠偏（「停」「算了」「别开」「不对」「换成」）→ 立即 `epoch++` 断流并视需要执行 `rollback_speculative`。

---

## 五、`LiveDirector` 与 `Composer` Prompt & JSON Schema 规范

### 5.1 `LiveDirector`（A800 `qwen4-35b-a3b`，Prefix Cache 友好排序）

固定请求参数：
```json
{
  "model": "qwen4-35b-a3b",
  "temperature": 0.0,
  "max_tokens": 220,
  "stream": true,
  "response_format": { "type": "json_object" },
  "chat_template_kwargs": { "enable_thinking": false }
}
```

System Prompt（固定置顶确保稳定命中 `512+ cached_tokens`）：
```text
你是 Vokie Dive 的实时多模态会话总控脑 (LiveDirector)。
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
8. ambient_ignore：明显的离题环境/生理自言自语（如“嗓子干先喝口水”“帮我拿杯咖啡”），保持原 next_mode 不变。
```

### 5.2 `Composer`（A800 `Qwen3.8-27B` — 注意大写 `Q` 与 `B`）
- 用于 **`rewrite_selection`**（划词改写/翻译/正式化）与 **`ai_compose`（`compose_delegate=true` 长文扩写）**，同时作为 `qwen4-35b-a3b` 超时或 `5xx/403` 时的自动热备。
- 流式 SSE 输出时按自然句/段落分块，经 `append` / `replace_selection` 安全写入文档光标处。

### 5.3 `Visual Actor`（RTX 5090 `holo4-27b-nvfp4`）
- 仅当 `gui_grounding_needed` / `screen_guide_or_qa` 且 `SkillCache` 未命中时唤醒。
- 接收 `clean` 无遮挡原图 + 结构化 AX 坐标表 + 消解完毕的干净单步 `goal`，配合 `go-gateway` 原生增量 JSON Action 解析器边吐边执行。
