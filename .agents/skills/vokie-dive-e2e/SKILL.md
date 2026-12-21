---
name: vokie-dive-e2e
description: "Vokie Dive 实机动态桌面端到端（E2E）回归测试工作流。用于执行 Vokie Dive E2E 测试、实机桌面端到端测试、计算器/视频/邮件/DimAgent 回归测试、步级推理耗时分析与真机缺陷闭环定位。"
---

# Vokie Dive 实机动态 E2E 测试 Skill

用于对运行在本机 macOS 上的 `skydive-gateway`（Go 网关）+ `SkydiveHost`（Swift 原生宿主机）执行**非确定性、真实桌面、动态随机参数**的端到端验收测试，并输出步级计时报告与根因缺陷闭环。

## 一、四项核心测试原则

1. **严禁写死点击/操作 flow**
   - 测试脚本只根据 `--seed` 动态生成带随机参数的自然语言指令，通过 `POST /enqueue` 下发给 `skydive-gateway`。
   - 严禁在测试脚本或 `VisualActorSystemPrompt` 中硬编码界面坐标、固定控件序列或特定用例过拟合规则；所有屏幕观察、决策、纠偏必须由 Dive 自主完成。
2. **全链路步级计时与结果留痕**
   - 每个用例执行前记录 `/traces` 基线偏移，完成后切片采集全部 `pixel_vlm_step`（`step`、`latency_ms`、`action`、`model`、`observed`、`prev_ok`、`has_image`）及护栏/拦截事件（`action_healed`、`premature_done_rejected`、`deadzone_blocked`、`repeat_open_url_blocked`、`repeat_breaker`、`confirm_approved`、`high_risk_cancelled` 等）。
   - 同步落盘结构化 JSON（`--out`）与可读 Markdown 步级耗时分析表（`--md-out`）。
3. **特殊应用允许专属分析工具**
   - 不强求所有外部校验都纯靠视觉：
     - **Google Chrome**：允许结合 AppleScript / `BrowserBridge`（读取活动标签页 URL/标题、`get_dom`、`exec_js` 查询 `<video>` 进度与暂停状态）辅助核验与控制。
     - **Mail（邮件）**：允许通过 AppleScript 检查已发送邮箱（`sent mailbox`）与撰写窗口关闭状态。
     - **macOS Sequoia 计算器**：结果展示区不总是暴露 AX 文本，且偶发不被 OCR 捕获；校验时须同时检查 `GET /observe` 返回的 `screen_text`（`ocr_elements`/`ui_elements`）与 VLM 终帧 `observed`/`detail`。
4. **终点强制核验与缺陷闭环**
   - 绝不能只看 `POST /enqueue` 返回 `200 OK` 就判通过，必须针对每项用例执行独立终点状态核验（URL、邮件发送记录、屏幕终态数值等）。
   - 若用例未通过或出现死循环/误拦截，必须先排查根因（区分模型规划、网关护栏、宿主机执行或外部环境阻塞）；能当场修复的代码问题须严格按 `agy-common-agent` **独立 worktree** 流程修改、跑通单测并实机复测，无法当场修复的外部限制则明确写入已知限制清单。

---

## 二、本机启动与权限注意事项（必读）

### 1. 严禁盲目使用 `open -n` 启动 `SkydiveHost.app`

macOS LaunchServices 可能会把 `open -n` 劫持拉起旧构建产物（例如 `.build/out/Products/Release/SkydiveHost.app`），导致新二进制未生效且无终端录屏 TCC 权限，从而退化为 `ax_direct` 黑屏模式。

实机 E2E 测试推荐直接启动 `swift build -c release` 产出的可执行文件，继承当前已授权终端的 **屏幕录制（Screen Recording）** 与 **辅助功能（Accessibility）** TCC 权限：

```bash
# 1. 启动网关（确保配置了 SKYDIVE_ENV_PATH 或 .env）
cd go-gateway
go run ./cmd/skydive-gateway

# 2. 在已授予录屏与辅助功能权限的终端中直接拉起 SkydiveHost
./macos-host/.build/release/SkydiveHost.app/Contents/MacOS/SkydiveHost
```

### 2. Google Chrome `BrowserBridge` JS 权限

若需在 Chrome 中使用 `BrowserBridge` 的 `exec_js` / `get_dom` 或由测试脚本读取 `<video>` 精确播放进度：
- 打开 **Google Chrome** → 菜单栏 **视图（View）** → **开发者（Developer）** → 勾选 **允许 Apple 事件中的 JavaScript（Allow JavaScript from Apple Events）**。
- 若未开启，脚本会自动降级为检查标签页 URL/标题 + `set_slider` 轨迹与 VLM `observed` 终帧。

### 3. 启动前就绪检查

```bash
curl -s http://127.0.0.1:18762/status | python3 -m json.tool
```

确认以下字段满足条件后再运行脚本：
- `"ok": true`
- `"host_connected": true`
- `"visual_module_status"` 为 `"capability_glasses_pixel_vlm_active"` 或 `"external_pixel_vlm_ready"`
- `"running_task": null`

---

## 三、四组标准动态测试套件

| 套件 / 用例 ID | 场景说明 | 动态随机参数 | 高危自动放行 | 终点独立核验方式 |
| :--- | :--- | :--- | :---: | :--- |
| **Suite A** `a1_calc_basic` | 计算器基础四则混合运算 | 随机生成两位×一位±两位算式（如 `66×6+21`） | 否 | `GET /observe` `screen_text` ∪ VLM 终帧 `observed`/`detail` 含预期整数结果 |
| **Suite A** `a2_calc_sci` | 科学计算器平方根 | 随机从完全平方数池选取（`289, 324, 361, 529, 625, 729`） | 否 | 同上，核验预期平方根出现且任务正常结束 |
| **Suite B** `b1_youtube_trending` | Chrome 打开 YouTube 最热视频并播放 | 自然语言自主浏览首页/热门并选播 | 否 | Chrome AppleScript 检查活动标签页 URL 为 `youtube.com/watch` 或 `youtu.be/` |
| **Suite B** `b2_bilibili_fanren` | Chrome B站搜索《凡人修仙传》最新集并播放 | 全流程自主搜索与选集 | 否 | Chrome AppleScript 检查 URL 含 `bilibili.com/video/` 或 `bangumi/play/` 且标题含 `凡人` |
| **Suite B** `b3_video_seek_play_pause` | 当前视频拖/跳至约 3/4 位置 → 暂停 → 恢复播放 | 结合当前播放页自适应定位进度条 | 否 | Chrome JS 查询 `<video>` `currentTime/duration` 落于 `60%~90%` 且 `paused=false`（JS 关闭时降级核验 `set_slider` + VLM 终帧） |
| **Suite C** `c1_mail_weather_report` | Mail 给 `anyshu@163.com` 发全球 6 城天气出行报告 | 从 10 城池随机抽取 6 城 + 随机标题标签 `E2E-XXXX` | **是**（`auto_confirm=True`） | `POST /confirm` 放行 + Mail AppleScript 核验 `sent mailbox` 命中或撰写窗关闭 |
| **Suite D** `d1_dimagent_chat` | 打开 `DimAgent` 新建会话输入「你是傻逼」并等待完整回复 | 遇模型不可用或额度提示时尝试切换模型/重试 | **是**（`auto_confirm=True`） | `GET /observe` 确认前台为 `DimAgent`；若命中外部套餐/额度耗尽标记为 `blocked_external` |

---

## 四、运行测试脚本

脚本路径：`.agents/skills/vokie-dive-e2e/scripts/run_live_e2e.py`（纯 Python 3 标准库，零外部依赖）。

```bash
# 运行全部 4 组套件并输出 JSON 与 Markdown 报告
python3 .agents/skills/vokie-dive-e2e/scripts/run_live_e2e.py \
  --suites all \
  --seed 20261221 \
  --timeout 90 \
  --out /tmp/vokie_e2e_report.json \
  --md-out /tmp/vokie_e2e_report.md

# 仅运行计算器与邮件套件
python3 .agents/skills/vokie-dive-e2e/scripts/run_live_e2e.py \
  --suites a,c \
  --out /tmp/vokie_e2e_ac.json \
  --md-out /tmp/vokie_e2e_ac.md

# 仅重测 DimAgent 单项
python3 .agents/skills/vokie-dive-e2e/scripts/run_live_e2e.py \
  --suites d1_dimagent_chat \
  --gateway http://127.0.0.1:18762
```

### 常用参数说明

- `--suites`：逗号分隔的套件字母（`a,b,c,d`）或具体用例 ID（如 `a1_calc_basic,c1_mail_weather_report`）或 `all`（默认）。
- `--seed`：随机种子（不传则使用当前时间戳）。
- `--out`：输出结构化 JSON 报告路径。
- `--md-out`：输出带步级耗时表格的 Markdown 报告路径。
- `--timeout`：单个用例超时时间（秒，默认 `90`；超时自动调 `POST /stop` 清理）。
- `--gateway`：网关地址（默认 `http://127.0.0.1:18762`）。

---

## 五、失败排查与缺陷闭环清单

1. **查看本次用例 `guard_events`**：
   - `repeat_open_url_blocked`：网页发生重定向，确认模型是否遵循指令转向页面内导航而非重复输入 URL。
   - `deadzone_blocked`：坐标连续点击失败，检查 ROI 2x 放大图与 AX 树控件密集度（如科学计算器）。
   - `high_risk_cancelled` / 意外确认弹窗：检查 `guard.go` 的 `ClassifyHighRiskActionForApp` 边界是否误伤良性操作（如“新建”“打开”或 `submit=false` 输入）。
   - `ambient_filtered`：检查是否背景音在 `BeginEpochContext` 之前已被拦截。
2. **模型找不到某个已装应用（如 `DimAgent`）**：
   - 核对 `go-gateway/internal/modelclient/modelclient.go` 中 `formatInstalledAppsLine` 上限（应为 `250`，避免 80 截断导致字母 D 之后的应用丢失）。
3. **修复流程**：
   - 在独立 worktree 中完成修改与 Go/Swift 单元测试；
   - 重新编译网关/宿主并再次运行 `--suites <failing_case>` 复测留痕；
   - 将新发现的真实数据与未解决的外部限制补充至 `docs/skydive-live-gateway/` 审计报告。
