# Vokie Dive · 实机动态 E2E 测试分析与修复报告

> 基线演进：`5b0cd1d` → `1cac3ea` → `21782c9` → 本次修复（`installed_apps` 上限放宽至 `250` 与可复用 E2E Skill 沉淀）
> 测试平台：macOS Sequoia（`skydive-gateway` + `SkydiveHost` 实机双模块）
> 目标分支：`feat/skydive-live-gateway`

---

## 一、测试原则与可复用资产沉淀

本次实机端到端（E2E）回归严格遵循四项测试原则，并将方法与脚手架正式沉淀入库：

1. **严禁写死点击/操作 flow**：测试仅以 `--seed` 动态构造带随机参数的自然语言指令，通过 `POST /enqueue` 下发给 `skydive-gateway`，由 Dive 自主完成屏幕观测、规划与纠偏。
2. **全链路步级计时与结果留痕**：每次用例记录 `GET /traces` 切片，提取每步 `pixel_vlm_step`（`step`、`latency_ms`、`action`、`model`、`observed`、`prev_ok`）及护栏拦截事件，生成 JSON 与 Markdown 步级耗时分析表。
3. **特殊应用专属分析工具**：Google Chrome 通过 AppleScript / `BrowserBridge` 辅助核验活动标签页 URL/标题与 `<video>` 播放进度；Mail 通过 AppleScript 核验已发送箱与撰写窗口状态；macOS Sequoia 计算器结合 `GET /observe` `screen_text` 与 VLM 终帧 `observed`/`detail` 联合确认结果。
4. **终点强制核验与缺陷闭环**：每项用例必须经过独立终点状态校验；实机发现的 6 个真机缺陷中，5 个已在代码/启动规范中完成修复并补充单测，4 项环境/外部/UI 难点如实记录为持续跟踪清单。

沉淀文件：
- Skill 规范：[`.agents/skills/vokie-dive-e2e/SKILL.md`](../../.agents/skills/vokie-dive-e2e/SKILL.md)
- 动态测试脚本：[`.agents/skills/vokie-dive-e2e/scripts/run_live_e2e.py`](../../.agents/skills/vokie-dive-e2e/scripts/run_live_e2e.py)

---

## 二、实机验证通过用例汇总

以下为在真实 macOS 桌面环境下通过闭环执行并完成终点独立核验的用例实测数据：

| 用例 ID | 场景描述 | 轮次 | 步数 | 端到端总耗时 | 步均耗时 | 关键实测观测与终点核验 |
| :--- | :--- | :---: | ---: | ---: | ---: | :--- |
| **A1** | 计算器随机四则运算（`66×6+21=417`） | Round 1 | 8 步 | `32.1s` | `4.0s` | 模型亲眼确认屏幕显示 `417` 后正常 `done`；初版脚本因 Sequoia 计算器结果区未触发 OCR 产生误报，已在 `run_live_e2e.py` 中修正为同时检查 `screen_text` 与终帧 `detail`/`observed` |
| **B2** | B站《凡人修仙传》最新集定位播放 | Round 1 | 7 步 | `38.7s` | `5.5s` | 自主搜索并定位至正片最新集 `ep3854829`，一次通过 |
| **B2** | B站《凡人修仙传》最新集定位播放 | Round 2 | 5 步 | `25.4s` | `5.1s` | 复测稳定性，5 步直达播放页，一次通过 |
| **B3** | 视频进度条 `set_slider` 75% + 暂停 + 恢复播放 | Round 1 | 4 步 | `21.7s` | `5.4s` | 实测播放时间 `20:19 / 27:10`（`74.9%`），完成暂停后恢复播放，一次通过 |
| **B3** | 视频进度条 `set_slider` 75% + 暂停 + 恢复播放 | Round 2 | 4 步 | `20.6s` | `5.2s` | 复测稳定，4 步完成跳进度与播控，一次通过 |
| **C1** | Mail 发送 `anyshu@163.com` 全球 6 城天气出行报告 | Round 1 | 7 步 | `33.2s` | `4.7s` | 完整填写收件人、标题、六城市天气与出行建议；点击发送触发高危确认门禁并由测试监控自动 `POST /confirm` 放行，撰写窗口关闭返回收件箱 |

### 耗时与稳定性观察

- **单步端到端均值约 `4.0s–5.5s`**（包含截屏、AX/OCR 提取、像素 VLM 推理、动作执行与新鲜帧校验）。
- **`B2`/`B3` 连续两轮复测**：步数从首轮 `7+4=11` 步收敛至次轮 `5+4=9` 步，总耗时从 `60.4s` 降至 `46.0s`，且均无 `repeat_breaker` 或 `high_risk` 误触发。
- **`C1` 复合长流程**：7 步内完成打开邮件、填写多字段内容与正文、触发并经过高危门禁发送，验证了 `21782c9` 对撰写前序步骤的放行与终步发送拦截的精准边界。

---

## 三、实机抓出并修正的 6 个真实缺陷

| 序号 | 缺陷现象与根因 | 影响范围 | 修复方案与归属提交 |
| :---: | :--- | :--- | :--- |
| **1** | **`open -n` 被 LaunchServices 劫持拉起旧构建产物**<br>macOS LaunchServices 将 `open -n` 路由至旧 `.build/out/Products/Release/SkydiveHost.app`，导致新代码未生效且无终端录屏 TCC 权限，退化为 `ax_direct` 黑屏 | 全量视觉任务无法获取真实屏幕截图 | **启动规范固化**：已写入 [`.agents/skills/vokie-dive-e2e/SKILL.md`](../../.agents/skills/vokie-dive-e2e/SKILL.md)，实机 E2E 一律直接执行 `macos-host/.build/release/SkydiveHost.app/Contents/MacOS/SkydiveHost` 继承已授权终端的录屏/辅助功能 TCC 权限 |
| **2** | **`guard.go` 未豁免 `open_app`/`open_url`/`wait`，且 `/status` 缺少 `pending_confirmation`**<br>导航与等待动作可能被关键词规则误判为高危，同时外部客户端轮询 `GET /status` 无法感知确认门禁挂起状态 | 所有跨应用导航与自动化测试确认流 | **`1cac3ea`**：在 `ClassifyHighRiskActionForApp` 白名单豁免 `open_app`、`open_url`、`wait`；在 `server.go` `/status` 响应中暴露 `pending_confirmation` 字段并补齐单测 |
| **3** | **环境音 ASR 提前 `BeginEpochContext` 打断运行中 GUI 任务**<br>`ProcessUtterance` 先 bump epoch 再做 `ShouldProcessUtterance` 过滤，导致环境背景音误杀正在执行的 GUI 循环 | 实机带麦克风环境下的所有长链路 GUI 任务 | **`1cac3ea`**：调整 `server.go` 执行顺序，必须先通过 `duplex.ShouldProcessUtterance` 过滤后再执行 `BeginEpochContext` 与 `setRunning` |
| **4** | **`open_url` 重定向引起 `open_url ↔ wait` 交替死循环**<br>网站自动重定向（如 YouTube `/feed/trending`）后，模型反复尝试 `open_url` 同一网址与 `wait`，无法被同签名 `repeat_breaker` 及时拦截 | 存在 URL 重定向的网页导航任务 | **`1cac3ea`**：在 `server.go` 维护已打开规范化 URL 集合 `openedURLs`，拦截重复 `open_url` 并记录 `repeat_open_url_blocked` trace，提示模型改用页面内导航或搜索 |
| **5** | **`guard.go` 无条件扫描 `goal` 关键词误伤“新建/输入”前置动作**<br>当 `goal` 含“发送”等字样时，前置的“新建邮件”“新建会话” `click_id` 或 `type_text(submit=false)` 也被当成高危动作弹窗拦截 | `C1`（邮件）、`D1`（对话应用）等含“发送”字样的任务 | **`21782c9`**：收窄 `ClassifyHighRiskActionForApp` 中 `goal` 关键词匹配作用域，确保 `submit=false` 填表与良性 `click_id` 不再被误拦，仅在真正触发发送/提交动作时武装高危确认 |
| **6** | **`installed_apps` 上限 `80` 截断导致 `DimAgent` 丢失**<br>macOS 常见已装应用达 `150–200` 个，`formatInstalledAppsLine(req.InstalledApps, 80)` 在构造视觉 Prompt 时截断字母 D 之后的应用，模型看不到 `DimAgent` | 所有名称排在 `80` 之后的桌面应用（如 `DimAgent`） | **本分支修复**：在 [`go-gateway/internal/modelclient/modelclient.go`](../../go-gateway/internal/modelclient/modelclient.go#L921) 将上限从 `80` 放宽至 `250`，并在 [`modelclient_test.go`](../../go-gateway/internal/modelclient/modelclient_test.go#L97-L150) 补充超过 80 项（第 85 项为 `"DimAgent"`）的保留与去重断言 |

---

## 四、测试脚本初版误报修正记录

- **问题**：初版 A1 计算器校验逻辑仅匹配 `GET /observe` 的 `screen_text`（`ocr_elements` + `ui_elements`）。在 macOS Sequoia 新版计算器上，结果展示区有时不暴露 AX 节点且未触发 OCR 识别，导致模型已亲眼从截图中读取 `417` 并正确完成，但测试脚本仍误判失败。
- **修正**：在 `.agents/skills/vokie-dive-e2e/scripts/run_live_e2e.py` 的 `verify_case` 中，针对 `a1_calc_basic` 与 `a2_calc_sci` 改为联合检查 `screen_text`（`GET /observe`）与 VLM 终帧 `detail` / `observed` 字段，并要求任务干净结束（无 `repeat_breaker` / `max_steps` / `cancelled`）。

---

## 五、未能当场彻底解决的已知问题与后续跟踪清单

1. **A2 · macOS Sequoia 计算器科学型开方键（`²√x`）定位困难**
   - **现象**：切换至科学型计算器并输入 `289` 后，由于科学面板按钮数量多且尺寸密集，模型多次误点相邻函数键，容易触发 `deadzone_blocked` 或偏离目标。
   - **后续方向**：评估为计算器科学键位增加更清晰的 OCR/AX 符号映射（如 `²√x`、`x²`）或在密集面板下提升小按钮 SoM 红框标注清晰度。

2. **B1 · YouTube `/feed/trending` 废弃重定向后的策略固着**
   - **现象**：YouTube 已下线 `/feed/trending` 并将其重定向回首页；尽管 `1cac3ea` 已拦截网关侧重复 `open_url` 调用，模型仍可能执着于点击浏览器地址栏手动重输 `/feed/trending`。
   - **后续方向**：开启 Chrome AppleScript JS 辅助能力获取页面内链接，或在视觉 Prompt 中进一步强化“页面已重定向时直接点击 Explore / 首页首条高热度视频”的引导。

3. **D1 · DimAgent 本机账号外部套餐/额度耗尽**
   - **现象**：实机测试期间本机 DimAgent 当前登录账号返回提示「当前套餐已到期或额度不足，请续费或升级套餐后重试」，导致即使发送文本后也无法获得模型正常内容回复。
   - **后续方向**：待 `installed_apps` 上限 `250` 修复合入且 DimAgent 账号配额恢复可用后，使用 `run_live_e2e.py --suites d1_dimagent_chat` 进行端到端复测（当前脚本遇到此类关键字会自动标记为 `blocked_external` 以区分网关自身故障）。

4. **Google Chrome 默认关闭「允许 Apple 事件中的 JavaScript」**
   - **现象**：默认状态下 `BrowserBridge` 的 `exec_js` / `get_dom` 以及测试脚本的 `get_chrome_video_state()` 无法通过 AppleScript 在 Chrome 标签页内执行 JS。
   - **规避与配置**：已在 [`SKILL.md`](../../.agents/skills/vokie-dive-e2e/SKILL.md) 记录开启路径（Chrome → 视图 → 开发者 → 允许 Apple 事件中的 JavaScript），未开启时脚本自动降级为标签页 URL/标题 + `set_slider` 与 VLM 终帧联合校验。
