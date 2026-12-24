# Vokie Dive

基于 OpenAI Skydive 思路复刻的 macOS 实时连续语音桌面操控智能体，结合 **macOS 原生感知与控制 + `Qwen-Audio-3.1-Jev-Tiny` + 双端可选视觉大脑（Mac 本地 MLX / 外部 RTX 5090 `Holo4-27B-NVFP4`）** 构建。

## 核心架构
- **Vokie 云端实时流式 ASR 与硬件抗回声（QUIC Datagram + 20ms Opus + VPIO AEC）**：内置原生 `Network.framework` QUIC（`ALPN = vokie-quic-v1`，12 字节帧头 + 16kHz 20ms `AudioToolbox` Opus 数据报 + `nack` Backfill 补包，Happy Eyeballs 自动回退 WSS `opus-frames-v1`），默认自动复用本机 Vokie 桌面端 OAuth 登录态换取实时凭证（亦支持 `.env` 覆盖 `VOKIE_ASR_QUIC_URL` / `VOKIE_ASR_TOKEN`），配合 `AVAudioInputNode` 硬件级回声消除（AEC）抑制外放声音回灌麦克风
- **实时音频决策（Apple M4 GPU / MLX 独立进程 `127.0.0.1:18761`）**：`Qwen-Audio-3.1-Jev-Tiny` 负责 160 ms 流式 VAD（支持 `speech_onset` 瞬时开口检测）、Smart Turn Completion（最短 320 ms 话轮结束判断）、**机主声纹校验**，配合本地音频设备热插拔（AirPods / 蓝牙耳机）自动无感重连
- **全双工流式执行与实时纠偏**：
  - **真多轮前缀 KV Cache + SSE 边吐边做（`stream=True`）**：RTX 5090 `vLLM` 复用历史对话与双帧上下文 KV Cache，并可在你说话尚未结束时提前做视觉 Prefill；流式第 1 个动作到达即滑鼠执行，`/stop` 与「停下」在 `< 50 ms` 内中断在途 HTTP
  - **执行中实时纠偏（Live Steering）**：执行中途开口即短暂停顿防误点，说「不对 / 改成 / 点第二个…」直接改写当前任务并原子清空旧搜索框，无需等前序任务结束或重新排队
  - **多步画面突变守卫 & 技能自愈**：微批次执行期间若检测到弹窗/跳转（`active_tiles >= 6`）立刻截断后续过时动作；`SkillCache` 回放失败自动剔除并无缝回退到视觉重规划
- **OpenAI Skydive 交互对齐**：
  - **物理鼠标一动即让权**：所有 AI `CGEvent` 均打上专属标记，人手晃动鼠标或实体点击时立刻让出控制权
  - **HUD 幽灵自动穿透**：点击落入顶栏悬浮窗范围时自动临时穿透半透明，绝不挡住浏览器标签与地址栏
  - **AI 光标状态胶囊 + 屏幕圈画指引模式（`annotate`）+ 极短语音回执**：跟随光标实时显示当前意图；问「导出按钮在哪」可直接圈画并语音指引而不乱点；开口瞬间自动闭嘴打断播报
- **跨任务上下文与信息搬运**：保留最近会话记忆与 `Scratchpad` 暂存板，支持「把刚才查到的天气写进 Antigravity」「放列表第三首」等跨任务连续口语指令
- **执行自适应与音画微反馈**：基于 `SCStream` 16 宫格局部帧差判断画面稳定、拟人化平滑光标滑行、`hover`/`right_click`/`drag`/`annotate` 动作、支持可选 `kAXPressAction` 瞬触与 1:1 高清 ROI 重试放大、防竞态剪贴板恢复、原生 `NSSound` 提示音，以及 `Option + Space` 一键静音切换
- **高危操作护栏**：遇到「删除 / 清空 / 支付 / 提交订单」等高危控件时自动挂起，等待你口头说「确认」或「取消」后再执行
- **100× 极速引擎（`python/turbo_engine.py`）**：
  - **Zero-VLM 本地直匹配**：明确文字点击（如「点击播放」）与当前窗口输入框在 5 ms 内直接基于 AX/OCR 定位，不调用大模型
  - **轨迹自编译缓存（Skill Cache）**：首次由 VLM 完成的同类界面操作自动沉淀为参数化技能（`.skill_cache.json`），第 2 次起 0 次 VLM 往返毫秒级回放（可通过 `GET /skills` / `DELETE /skills` 查看或清空）
  - **单次动作微批次（Micro-Batching）**：支持单次推理返回 `{"actions": [...]}` 连续执行多步确定性动作
  - **边说边干（推测预热）**：在你说出「打开某应用… / 打开网易…」前半句的瞬间，后台提前切窗口/打开网页并预截屏缓存
  - **后台静默抓取**：诸如「查一下上海天气写进 Antigravity」等复合指令，后台 ~0.3s 直抓摘要后直接粘贴，不闪屏切浏览器
- **Mac 视觉感知与精准点击（Swift 原生 `SkydiveHost`）**：
  - **常驻 `SCStream` 视频环形缓冲（6 fps）**：后台常驻推流 + 内存 Base64 直传 `vlm_brain`，0 ms 取帧裁剪当前前台应用窗口
  - **防卡死 AX 树激活 + 自适应 OCR + Set-of-Mark（SoM）**：自动为 Chrome/Electron 激活 `AXManualAccessibility`，严格限定 `0.20s` AX IPC 超时与 `0.32s` 遍历预算，融合 Vision OCR 绘制红框编号 `[1][2][3]...`
  - **Frame Diff 自纠错**：动作前后比对无标注原图 `/tmp/skydive_raw_latest.jpg`，画面无变化时提示视觉模型换目标重试
  - **调试视图**：每次观察都会保存最新带编号框截图到 `/tmp/skydive_som_debug.jpg`
- **视觉大脑（`python/vlm_brain.py`）**：
  - **模式 A（默认，全本机）**：本地 MLX `Qwen3-VL-4B-Instruct-4bit` + Step-1 极速路由
  - **模式 B（推荐主力，外部 RTX 5090）**：连接 32 GB RTX 5090 上通过 `vLLM` 部署的 **`Hcompany/Holo4-27B-NVFP4`**，Mac 端自动跳过本地 VLM 加载（省出约 4 GB 内存）

## 一、在外部 RTX 5090（32 GB）部署 `Holo4-27B-NVFP4`

将 `deploy/` 目录拷贝到你的 Linux RTX 5090 服务器，二选一启动：

1. **直接用 `vllm` 启动**：
   ```bash
   chmod +x deploy/vllm_rtx5090.sh
   ./deploy/vllm_rtx5090.sh
   ```
   > 脚本内已附带另外两个切换预设：`Hcompany/Holo4-35B-A3B-NVFP4`（MoE 极速档）与 `mPLUG/GUI-Owl-1.5-8B-Instruct`（半卡显存中文强项）。

2. **或使用 Docker Compose**：
   ```bash
   docker compose -f deploy/docker-compose.rtx5090.yml up -d
   ```

## 二、在 Mac 端连接 RTX 5090（或直接本地运行）

* **接外部 RTX 5090**：复制 `.env.example` 为 `.env`，填入 5090 服务器 IP：
  ```bash
  cp .env.example .env
  # 编辑 .env 中的 SKYDIVE_VLM_URL=http://<你的5090_IP>:8000/v1
  ./run.sh
  ```
* **纯本机运行（不建 `.env`）**：
  ```bash
  ./run.sh
  ```

> 日志位置：`/tmp/skydive_jev_worker.log`、`/tmp/skydive_orchestrator.log`；可视化调试图：`/tmp/skydive_som_debug.jpg`。

## 首次运行必需的 macOS 系统权限

请在 **系统设置 → 隐私与安全性** 中为你运行命令的宿主程序（Terminal / iTerm / Antigravity / SkydiveHost）开启：
1. **麦克风**（Microphone）
2. **屏幕录制**（Screen & System Audio Recording）
3. **辅助功能**（Accessibility — AX 树提取与键鼠控制均依赖此权限）

## 交互说明
- **实时切换输入麦克风**：支持通过 HUD 顶部或系统状态栏「输入麦克风」下拉列表实时切换输入设备，热插拔自动刷新并基于 `UserDefaults` 记忆选择。
- **3 秒录入机主声纹**：点击顶部 HUD 的 `录声纹` 按钮，对着麦克风说 2–3 秒任意话语即可绑定机主声纹（绑定后非机主语音将被自动过滤，且机主自己的自然口语追问不再受关键词限制；再次点击 `声纹✓` 可清除绑定）。
- **连续说话**：例如 *“查一下今天上海天气”* → *“把刚才查到的结果写进 Antigravity”*、*“打开网易播放刘德华的歌曲”*。
- **快捷静音与随时打断**：按 **`Option + Space`** 一键静音/取消静音；说 **「停下」 / 「停止」 / 「取消」**（说 **「全部取消」** 可清空队列），或**连按两次 `Esc`**，或点击 HUD `Stop` 随时中断。
- **高危操作确认**：当系统准备点击删除、支付等高危按钮时，目标框会变红并提示确认，说 **「确认」** 继续，说 **「取消」** 中止。

## Round 1–3 新增能力说明
- **Zero-VLM 系统快捷键与音量控制（`sys_fast_route`）**：诸如「刷新页面」「复制」「粘贴」「撤销」「切窗口」「调大/调小音量」「静音」等指令 0 次 VLM 往返、本地毫秒级直达系统快捷键与 CoreAudio/AppleScript 音量控制；同时 `/stop` 在 `< 50 ms` 内原子下发 `abort_execution` 并中止在途任务。
- **`Guide -> Act` 指代直点**：先问「导出按钮在哪」触发 `annotate` 圈画指引并播报提示，随后直接说「点它」「点一下」「帮我点一下」即可零 VLM 瞬时点击刚标注的控件（`deixis_followup`）。
- **状态栏菜单与后台 `Cursorless` 模式**：macOS 顶部状态栏新增原生控制菜单，支持一键切换 **`Cursorless` 后台直点模式**（优先通过 `kAXPressAction` / `AXValue` 无光标直接触发控件，不抢占物理鼠标）。
- **多步技能宏（Multi-Step SkillCache）**：自动把 `hover -> click_id`、`hover -> type_text` 等多步成功轨迹编译为参数化多步宏，第 2 次起 0 次 VLM 毫秒级回放；任意前置控件缺失时自动安全中止并回退。
- **安全 `Dry-Run` 预演模式**：通过状态栏、`POST /mode {"dry_run": true}` 或 `SKYDIVE_DRY_RUN=1` 开启；拦截所有输入/系统动作，仅在屏幕渲染青色预演框（`preview_box`），绝不真实点击，且**不会污染 `SkillCache`**。
- **Doherty 阈值分阶段耗时遥测（`GET /metrics`）**：按任务记录 `observe_ms`、`ttfa_ms`（Time-To-First-Action）、`exec_ms` 与 `elapsed_ms`，并通过 `GET /metrics` 实时输出 `zero_vlm_ratio` 与 `P50 / P95` 分位统计。
- **原生 MCP Stdio Server（`python/mcp_server.py`）**：零额外依赖（仅标准库 + `httpx`）的 JSON-RPC 2.0 MCP 服务，暴露 `skydive_status`、`skydive_enqueue`、`skydive_stop`、`skydive_set_mode`、`skydive_metrics` 5 个工具，可直接接入 Antigravity / Claude Code / Cursor：
  ```json
  {
    "mcpServers": {
      "skydive-macos": {
        "command": "/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python",
        "args": [
          "/path/to/vokie-dive/python/mcp_server.py"
        ],
        "env": {
          "SKYDIVE_ORCHESTRATOR_HTTP": "http://127.0.0.1:18762"
        }
      }
    }
  }
  ```

## Round 4–5 新增能力说明
- **Zero-Observe 极速预飞 & 上下文感知站内搜索**：纯打开应用、窗口分屏（`window_tile`）、B 站首页直达与单意图搜索跳过截屏/OCR，0 ms 观察直达执行；记住最近会话应用/站点上下文（`180s` 内），如先打开 B 站后接着说「搜索《凡人修仙传》」自动走 B 站站内搜索（`context_site_search`），若刚在网易云/Antigravity 等桌面端则退回屏内框输入；冷启动「搜索量子计算」保持 Bing 直达。
- **远端 `5090 -> 本地 MLX` 热回退与连接池预热**：`orchestrator.py` 启动时通过 `aensure_loaded()` 预热远端 `httpx.AsyncClient` 连接池与模型名；远端不可达时自动冷却热切换到本地 MLX 兜底，恢复后自动切回。
- **AX + 精确 OCR 并发 & 80 元素视口优先配额**：`ScreenObserver` 并发执行 `Task.detached` Vision OCR 与网页正文优先（`AXWebArea`/`AXScrollArea`/`AXSplitGroup` 先于 `AXTabGroup`/`AXToolbar`）的 AX 遍历；当元素数超过 `80` 时优先保留最多 `68` 个正文/输入控件，再以顶栏标签补齐至 `80`，彻底避免多标签页挤占网页正文编号；`ActionExecutor.clickByID` 支持越界数字 ID 按屏幕文本自愈匹配。
- **`Holo4-27B-NVFP4` `[0, 1000]` 32px 网格与 `enable_thinking: false`**：远端 vLLM 默认推流宽度对齐 `1280`（匹配 Holo4 的 32px patch 网格，JPEG 阈值 `240 KB` / `0.64`），`deploy/vllm_rtx5090.sh` 与 `deploy/docker-compose.rtx5090.yml` 均默认配置 `--dtype bfloat16 --enable-chunked-prefill --default-chat-template-kwargs '{"enable_thinking": false}' --trust-remote-code`，兼顾 `[0, 1000]` 归一化定位精度与极低首包延迟。

## Round 6 新增能力说明（BestWay 借鉴增强）
- **三态语义断句（Tri-Regime Semantic Endpointing）与投机性提前定稿**：`classify_utterance_regime` 将话语实时判定为 `complete | neutral | incomplete`（识别未闭合括号/引号、悬空连词、语气填充词、未完域名/路径及无前置宾语的悬空及物动词）；静音初期（`speech_prob < 0.42`）下发 `prepare_utterance` 触发提前定稿，非强制 `turn_complete` 遇到 `incomplete` 残句自动留出 `650 ms` 续说保护窗口，同时 `asr_watchdog_loop` 按三态动态分档提速收尾。
- **Zero-VLM 极速路由扩展与 `15s` 连续滚动记忆**：新增翻页（`翻页` / `往上翻页` / `page up` / `page down`）、重做（`重做` / `redo`）、页内查找（`页内查找`）、页面缩放（`放大页面` / `缩小页面`）极速快捷路由，并支持 `15s` 连续滚动方向记忆（「再滑一点 / 再滚一点 / 继续滑 / 继续滚 / 再来一次」沿最近滚动方向零 VLM 续滚，精确豁免 `"再"` 复合词拦截）。
- **陈旧观察自动重观察 & 写操作未明防重发护栏**：执行返回 `stale_observation` 时立即截断微批次剩余动作并触发 `stale_reobserve` 下一轮重采样（不误删 `SkillCache`）；发送/提交/支付类动作执行超时或失联时触发粘性 `uncertain_write_guard`，截断批次、禁用自动重放并向模型注入 `CRITICAL` 核验提示。
- **执行中口头放弃与纠偏词表扩展**：执行途中说「算了 / 不要了 / 不用了 / never mind / scratch that」直接触发 `voice_abandon` 刹停任务而不浪费 VLM 推理；同步扩充「等一下 / 说错了 / 其实 / 重来 / 不是这个」实时纠偏识别。

## Round 7 新增能力说明（BestWay v3/v4 + Freefall + Opensky 融合增强）
- **Dirty-Rect 增量局部 OCR（`ScreenObserver.swift`）**：基于全缓冲 `frameHash` 与 `32×18` 亮度网格差分（`computeOCRTileGrid` / `computeDirtyRect`）实现三档自适应 OCR：仅在全帧像素哈希完全一致时命中缓存；局部变化（`<= 45%` 面积）仅裁剪脏区运行 Vision OCR 并精准重映射回全图 `[0, 1000]` 坐标；网格未变但哈希不同或大面积变动自动回退整帧 OCR，杜绝返回过期文字。
- **切窗与 VAD 开口预索引（执行期自动暂停）**：`NSWorkspace.didActivateApplicationNotification` 与 Jev `speech_onset` 可触发 `preindex_screen`（`0.45s` 冷却）提前预热观察缓存；任务执行中、待确认中、动作派发中或 HUD 自身被激活时自动暂停预索引，且 `observe_request` 会等待在途预索引完成，避免中途改写元素编号与 `observation_epoch`。
- **密码框按登录意图放行 + 全链路脱敏**：`typeText` 按目标元素（含 `kAXParentAttribute` 祖先链，`cursorless` 路径同步覆盖）识别 `AXSecureTextField`；仅在指令包含明确登录/密码意图（如“帮我登录”“输入密码”）时允许输入，否则拒输返回 `blocked_secure_field`。获准输入的密码在 HUD 胶囊显示为 `••••`，在日志、历史记录与 trace 中统一脱敏，且不会写入 `SkillCache`。
- **高危确认后二次窗口核验（Opensky 防漂移）**：用户确认高危操作后、实际派发前通过 `validate_target`（经 `rpc_response` 路由，读取嵌套 `result.valid`）再次核验前台 PID 与 `observation_epoch`；若确认期间切窗或重排自动安全中止（记录 `confirm_target_drift` trace）。
- **凭证脱敏（`python/redact.py`）与每应用规则（`python/app_notes.py`）**：Trace JSONL、报错信息与诊断报告统一脱敏 Bearer/Basic/URL 凭证/环境变量密钥；支持通过 `/app-notes` 或 MCP `skydive_app_notes` 为指定应用配置短规则（仅在该应用前台时注入 Prompt，绝不覆盖安全确认）。
- **抗环境闲聊误打断强化**：引入 `NON_PREEMPTING_AMBIENT_PHRASES` 白名单（放在指代短语放行之后，保留有标注时的 `"这个"`），修复裸词 `"继续"` 在普通口语（如 `"继续学习"`）中的误命中，并保持机主声纹验证后的免关键词放行。
- **诊断 CLI（`python/doctor.py`）与 MCP 扩展**：新增 `python python/doctor.py [--json]` 一键输出脱敏体检报告；[python/mcp_server.py](python/mcp_server.py) 扩展至 7 个工具，新增 `skydive_observe`（`GET /observe`）与 `skydive_app_notes`。第三方 MIT 许可署名见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 持续边说边做模式（Continuous Streaming Execution）
- **边说边执行，无需等说完才起步（`python/continuous_stream.py`）**：默认开启（`SKYDIVE_CONTINUOUS_EXECUTION=1`），说话过程中每当出现可执行的闭合子句或稳定短指令（如「打开哔哩哔哩，搜索凡…」），立即启动持续执行会话并在不打断收音的情况下执行前置动作；后续继续说出的新子句或下一句话会自动通过增量游标（`compute_unexecuted_delta`）合并进同一会话，复用 `vlm_turns` KV Cache 连续推进，直到说话定稿且全部目标完成。
- **动作安全分级与防半截误提交**：`classify_action_stream_safety` 将动作实时分为 `immediate`（打开应用/网页、滚动、悬停、分屏、音量等可逆动作立即执行）、`stabilize`（`type_text` / 搜索请求 / 回车等开放参数动作等待短暂停稳，期间若 ASR 继续增长则自动 `stream_replan` 重规划，绝不提交半截词）与 `commit_gate`（发送、提交、删除、付款、`Cmd+W/Q` 等高危/提交动作等待说话结束与安全确认）。
- **随时切换回离散模式**：支持通过状态栏菜单「**持续边说边做模式 (Continuous)**」、`POST /mode {"continuous_execution": false}`、MCP `skydive_set_mode` 或环境变量 `SKYDIVE_CONTINUOUS_EXECUTION=0` 切换回传统的逐句离散排队模式。

## 基准评测（`python/bench_vlm.py`）

```bash
# 零网络离线评测（路由准确率、SkydiveHost 80 元素配额自测、SSE 流式解析）
/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python python/bench_vlm.py --offline --json

# 在线评测（读取 .env 配置的 vLLM/MLX，评测 1280x720 80 元素 SoM 接地与冷/热 TTFA）
/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python python/bench_vlm.py --json
```

## 双操控引擎架构（Classic / FlashCUA 独立切换）
- **统一语音与交互外壳**：单一 `SkydiveHost.app` 共享麦克风/扬声器选择、硬件 AEC、`Vokie 云端 / 本机全双工` ASR、顶部 HUD、`Esc×2` 急停与设置窗口。
- **独立操控引擎与独立模型配置**（详见 [docs/FLASHCUA_INTEGRATION_DESIGN.md](docs/FLASHCUA_INTEGRATION_DESIGN.md)）：
  - **`classic`（默认，Vokie Dive 原生 / SoM）**：使用 `ScreenObserver`（AX/OCR/SoM）+ `ActionExecutor` + `orchestrator.py` + `vlm_brain.py` + `.vlm_profiles.json`。
  - **`flashcua`（独立 FlashCUA 实时引擎 / RIL + QUIC）**：独立 `native/livenet` + `CLiveNet` + `FlashCUAEngine` + `python/flashcua/` + `.flashcua_profiles.json`，支持直连远端 FlashCUA Native QUIC 服务与按需托管的本地 OpenAI 兼容桥接。
- 可通过状态栏「**操控引擎 (Engine)**」、设置窗口顶部开关、`POST /mode {"execution_engine": "flashcua"}` 或 MCP `skydive_set_mode` 随时热切换。

## 运行自动化测试

```bash
/opt/homebrew/anaconda3/envs/skydive-mvp/bin/python python/test_mvp.py
```
