# Vokie Dive · 虚拟端到端 Live 会话网关（v3.0 终版方案）

> 状态：方案定型与文档落盘（分支：`feat/skydive-live-gateway`，基线提交：`c7aac4c`）
> 目标：在不依赖 OpenAI 官方 API 的前提下，通过“**端侧原生双模块 + 按需本地 MLX 协处理器**”的虚拟端到端 Live 网关架构，尽可能完整地复刻 **OpenAI Skydive** 的连续多模态交互体验与跨间隔办公写作能力。

---

## 一、项目章程与核心目标

### 1.1 核心目标

面向真实的 macOS 桌面办公与生产力场景，解决以下核心问题：

- **非连续、长间隔、上下文贯穿的混合输入**：例如先发出「帮我打开 Word」→「帮我新建一个文档」→ *停顿思考 3 分钟以上* →「帮我写一个标题为《我的生活》的 Word 文档」→ *再次停顿* → 直接口述无动作动词的正文（「今年我是第一次尝试……」），同时支持中途自言自语过滤、口头局部改稿（「把刚才那句里的 X 改成 Y」）、划词语音改写（「把选中的这段改得更正式一点」），以及随时穿插 GUI 排版操作（「把标题居中并加粗」）。
- **最大化复刻 OpenAI Skydive 标志性体验**：
  - 持续会话保活与长间隔无缝续接（静默期 0 视频推流、0 推理消耗，反超官方全时扣费模型）；
  - 句中边说边动（`S0–S3` 四级投机执行 + `S1` 可回滚事务日志 + `SoftHold` 两阶段抗误触打断）；
  - 两级人工接管（物理动鼠标 = `Soft Yield` 软让权 + 鼠标指哪打哪；`Esc×2` / `Stop` = `Hard Interrupt` 硬急停）；
  - 语音 ⇄ 文字随时无缝混输（全局 `Option+D` 唤起浮层输入并自动还焦给原窗口）；
  - 导师模式多样式视觉标注（脉冲圆环、高亮框、带步骤序号气泡，`60s` 内「点它」零延迟转执行）；
  - 专属 AI 幽灵光标叠加层与双速度档位（`Default` 可视平滑轨迹 vs `Fastest` 极速直达）；
  - 独立偏好记忆（全局 `Custom Instructions` + Round 7 每应用规则 `.app_notes.json`）与一键 `Reset Memory`。
- **可演进与可复制**：协议按云端标准（`/live/v1` WebSocket）设计，现阶段落盘本机双模块；未来可零重写迁往 Linux 云端后端或扩展 Windows 宿主机壳，亦可在未来原生端到端 Omni-Live 模型成熟时无缝替换网关底层驱动。

### 1.2 硬性约束

1. **严禁调用 OpenAI 官方 API**：所有配置校验、HTTP 客户端与测试护栏统一硬性拦截 `api.openai.com` 域名，仅允许自建 vLLM / 非 OpenAI 兼容网关或本机 Apple Silicon MLX 推理服务。（注：`vLLM` 等开源推理引擎使用的 `/v1/chat/completions` 仅作为通用 HTTP JSON/SSE 协议格式，不触碰任何 OpenAI 官方接口。）
2. **语言边界原则**：
   - **涉及模型张量推理的场景**：允许使用 Python（严格收敛于本机 Apple Silicon MLX 协处理器 `python/jev_worker.py` 及可选本地 MLX `Qwen3-VL-4B` 离线兜底服务）。
   - **其他所有工程场景**：尽量不使用 Python——感知、帧差、AX 焦点、键鼠/剪贴板安全写入、HUD 叠加绘制、浏览器桥接全部收口到 **Swift (`macos-host/`)**；会话网关、长周期记忆、状态机、L0 极速路由、`SkillCache`、安全护栏、凭证脱敏、直连模型 HTTP/2+SSE 路由、MCP Stdio Server 与诊断工具全部使用 **Go 1.24 (`go-gateway/`)** 实现。
3. **兼容并保护 `Round 7 (c7aac4c)` 既有资产**：复用 `ScreenObserver.swift` 的 `12fps SCStream`、`32×18` 脏矩形增量 OCR + 全帧 `frameHash` 缓存、`preindex_screen` 预索引与 `AXSecureTextField` 检测；保留 `:18762` 全部既有 HTTP/WS 契约、7 个 MCP 工具与 `THIRD_PARTY_NOTICES.md` MIT 署名。
4. **文档与配置安全红线**：严禁将任何明文 API Key（`sk-...`）写入文档或版本库，所有示例统一使用 `<REDACTED_API_KEY>`。

---

## 二、已验证硬件与模型资源基线

当前团队已有 **3 组 A800 + 1 张 RTX 5090 + 本机 Apple Silicon (M4)**，完全自建闭环，无需等待额外 GPU 申请周期：

| 资源节点 | 模型 / 引擎 | 分配角色 | 关键调用参数与实测指标 |
| :--- | :--- | :--- | :--- |
| **A800** | **`qwen4-35b-a3b`**（全小写，MoE 约 3B 激活） | **主力总控脑 `LiveDirector`**<br>意图路由、会话状态流转、指代消解、口述去口癖加标点、AX 快捷规划 | `chat_template_kwargs: {"enable_thinking": false}` + `response_format: {"type": "json_object"}` + Prefix Cache<br>实测 Keep-Alive SSE：TTFT **`187–232ms`**（均值 `205ms`），完整 JSON **`285–468ms`**（均值 `340ms`），`cached_tokens=512–576`，7/7 全对 |
| **A800** | **`Qwen3.8-27B`**（**大写 `Q` 与 `B`！** 小写报 403） | **深度写作与改写脑 `Composer`** + `LiveDirector` 高可用热备 | 划词语音改写、大段文档扩写/润色、`qwen4-35b-a3b` 故障自动切换<br>实测 Keep-Alive SSE：TTFT `200–297ms`（均值 `225ms`），完整 JSON `494–733ms`（均值 `635ms`），7/7 全对 |
| **RTX 5090 (32GB)** | **`holo4-27b-nvfp4`** | **专职 GUI 视觉执行专家 `Visual Actor`** | 仅在 `gui_grounding_needed` / `screen_guide_or_qa` 且缓存未命中时按需唤醒；默认 **无遮挡原图（`clean` 模式）+ 文本 AX 坐标表** + 2× Retina ROI 重试；网关另有 `qwen3-vl` / `glm-4.6v-flash` 及本地 MLX `Qwen3-VL-4B` 可作备胎 |
| **A800** | **`vokie-asr` (`qwen3-asr-1.7b`)** | **主力流式语音识别** | 已在 Swift 原生层通过 `VokieRealtimeAsrClient.swift`（QUIC Datagram + 20ms Opus，WSS 回退）直连；另有 `LocalDuplexSpeech.swift` 端侧离线引擎可选 |
| **Mac 本地 (M4)** | **`Qwen-Audio-3.1-Jev-Tiny`**（`python/jev_worker.py` `:18761`） | **可选本地 MLX 音频协处理器** | 机主声纹校验、`turn_completion` 评估（与 Swift CoreAudio `<10ms` 本地 `SoftHold` VAD 解耦）；辅以 macOS 系统神经语音 / 可选 `Kokoro-82M` 极短回执 |

> **关键配置提醒**：网关 `https://next-api.fazhiplus.com/v1` 对模型 ID **大小写敏感**，且默认开启慢思考（`reasoning_tokens`）。详见 [01-skydive-research-and-benchmark.md](./01-skydive-research-and-benchmark.md)。

---

## 三、架构演进摘要（v1 → v2 → v3.0 终版）

- **v1**：提出长周期 `WorkspaceSession` + `LiveDirector` 语义路由 + 双通道执行（Python 增量改造）。
- **v2**：明确“仅模型调用允许用 Python，其余尽量去 Python 化”，引入 Swift + Go 网关 + `python/model_worker.py (:18763)` 三层拆分，并补齐 6 项 Skydive 对标体验。
- **v3.0（本套文档定型）**：融合 **首席架构红队评审** 与 **`Round 7 (c7aac4c)` 兼容性审计**：
  1. **砍掉多余的 `python/model_worker.py (:18763)` 转发层**：由 `go-gateway` 原生 HTTP/2 + SSE 直连 A800 与 5090 模型服务，`epoch` 取消时 `<1ms` 直发 `RST_STREAM` 掐断推理，Python 仅保留真正跑本地 MLX 张量计算的 `jev_worker.py`（及可选 MLX 离线 VLM 兼容端点）。
  2. **修复现网 7 个数据安全与交互盲区**：消除 `Cmd+A + Backspace` 误删文档全文漏洞、盲退 `Shift+Left × N` 错位删除、快速连续口述冲掉多类型剪贴板、滑鼠期无法人工抢回鼠标、`Option+D` 打字被锁死、多屏与右键菜单被裁切、以及密码框自愈绕过与 `>20` 位密码明文剪贴板泄漏。
  3. **引入外部标杆机制**：`OSFocusContext` 光标前后文 + 划词改写（`Wispr Flow`）、两阶段 `SoftHold` 抗误触打断（`LiveKit` / `Pipecat`）、`S0–S3` 四级可回滚投机执行与无遮挡原图混合接地（`Agent-S2` / `UI-TARS`）。

---

## 四、文档目录索引

| 文档 | 内容说明 |
| :--- | :--- |
| [01-skydive-research-and-benchmark.md](./01-skydive-research-and-benchmark.md) | OpenAI Skydive 核心机制拆解、外部优秀方案调研、现网基线诊断、`next-api.fazhiplus.com/v1` 7 轮实测数据与全面对标矩阵 |
| [02-round7-audit-and-redteam-review.md](./02-round7-audit-and-redteam-review.md) | 首席架构红队批评（v2 → v3.0 关键转向）、现网 7 个 Swift/Python 缺陷清单、`Round 7 (c7aac4c)` 资产盘点与 6 项强制兼容/安全修复 |
| [03-v3-architecture-and-protocol-spec.md](./03-v3-architecture-and-protocol-spec.md) | v3.0 进程拓扑与数据流、`/live/v1` 统一双向 WebSocket 协议（兼容 `/host`）、`OSFocusContext` 与 `PasteboardVault`、`LiveSessionKernel` / `S0–S3` / `SoftHold`、`LiveDirector` 与 `Composer` Prompt/Schema 规范 |
| [04-implementation-roadmap-and-acceptance.md](./04-implementation-roadmap-and-acceptance.md) | 五阶段工程实施路线图（逐文件改造清单与兼容护栏）、三道自动化验收门禁与性能/安全 SLA 指标 |
