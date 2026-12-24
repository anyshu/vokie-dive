# FlashCUA 独立操控引擎集成设计文档

> 分支：`feat/flashcua-ril`  
> 目标：在 Vokie Dive 中以 **「统一语音与交互外壳 + 双独立操控引擎与独立模型配置」** 的架构集成定制版 FlashCUA（`gitbfb/main` @ `0e33fe9`）。

---

## 1. 目标、范围与非目标

### 1.1 目标
1. **统一语音音频与交互外壳**：单一 `SkydiveHost.app` 二进制与 TCC 权限身份，复用同一套输入麦克风/输出扬声器菜单、硬件回声消除（AEC）、ASR 引擎（`vokie` 云端 QUIC+Opus+JEV VAD/声纹 与 `local_duplex` 端侧全双工）、`Option+Space` 静音、顶部悬浮窗（HUD）、Esc×2 / Stop 急停与设置窗口。
2. **双独立操控引擎与独立模型配置**：
   - `classic`（Vokie Dive 原生引擎 / SoM）：保留现有 `ScreenObserver` + `ActionExecutor` + `orchestrator.py` 任务循环 + `vlm_brain.py` + `turbo_engine.py` + `SkillCache` + `continuous_stream.py` + `.vlm_profiles.json`，不混入 FlashCUA 逻辑。
   - `flashcua`（FlashCUA 实时引擎 / RIL + QUIC）：独立的 Rust `livenet` 传输库、独立的 C FFI target `CLiveNet`、独立的 Swift target `FlashCUAEngine` 与独立的 Python 包 `python/flashcua/`（配置持久化在 `.flashcua_profiles.json`），支持 **Native QUIC 直连** 与 **本地 OpenAI 兼容模型桥接** 两种预设类型。
3. **热切换与互斥资源管理**：支持在状态栏菜单、设置页、`POST /mode` 与 MCP `skydive_set_mode` 中随时切换 `classic` / `flashcua`，确保任何时刻仅有一路 `SCStream` 采屏运行，且切换时安全释放键鼠与清理叠加层。

### 1.2 明确非目标（现阶段不做）
- 不迁移 FlashCUA 的 `Ears.swift`（音频采集与 ASR）、不保留独立 `Live.app` `Pill` 悬浮窗。
- 不启用 FlashCUA 服务端 ASR PCM 推流（`session.audio`）；语音统一经 Vokie Dive `SpeechEngine` 转写为文本后下发。
- 现阶段不将 Classic 的 `ScreenObserver` AX/OCR/SoM 解析混入 FlashCUA（仅保留 FlashCUA `FlashHands` 中已验证的落键时原生 Cocoa `kAXSelectedTextAttribute` 直插与 Electron/Chromium 合并 `Cmd+V` 粘贴）。

### 1.3 未来融合扩展点
`ExecutionEngineRouter` 与 `orchestrator.py` 的 `dispatch_flashcua_instruction` 边界已为将来按需叠加原生 AX/OCR 加速预留清晰接口：未来若需让 FlashCUA 借用原生元素索引或 Zero-VLM 快捷路由，可在路由器或独立加速适配器层接入，而无需重构两个引擎的核心实现。

---

## 2. 组件与目录布局

```text
vokie-dive/
├── docs/
│   └── FLASHCUA_INTEGRATION_DESIGN.md          # 本设计文档
├── native/
│   └── livenet/                                # 从 FlashCUA/live/net 迁入的 Rust QUIC+FEC 传输层
│       ├── Cargo.toml
│       ├── Cargo.lock
│       └── src/
│           ├── lib.rs
│           ├── path.rs
│           └── bin/livenet.rs
├── macos-host/
│   ├── Package.swift                           # 新增 CLiveNet 与 FlashCUAEngine target（保持 .macOS(.v14)）
│   └── Sources/
│       ├── CLiveNet/                           # C FFI 桥接层
│       │   ├── include/livenet.h
│       │   └── shim.c
│       ├── FlashCUAEngine/                     # 完全独立的 FlashCUA Swift 引擎模块
│       │   ├── FlashConfig.swift               # 运行时配置与 ~/live/endpoint.json 只读回退
│       │   ├── FlashPrompt.swift               # 内置定制 RIL System Prompt 与外部覆盖加载
│       │   ├── FlashRil.swift                  # 流式 RIL 解析器与结束状态解析
│       │   ├── FlashVideo.swift                # VideoToolbox 硬件 HEVC 低延迟编码
│       │   ├── FlashEyes.swift                 # 10fps SCStream + 32x32 块差分 (H265/RTD1/KEY1)
│       │   ├── FlashOverlay.swift              # 虚拟光标及蓝色 point/mark/arrow/note 叠加层
│       │   ├── FlashHands.swift                # RIL 动作执行（含 Cocoa AX 直插 + 合并 Cmd+V + 虚拟光标归位）
│       │   ├── FlashSession.swift              # QUIC 会话、帧发送、流式 TOKEN 消费与控制信令
│       │   └── FlashCUAEngine.swift            # 引擎门面：生命周期、重连、配置热应用、事件上报、RTT 探测
│       └── SkydiveHost/
│           ├── ExecutionEngine.swift           # 新增：ExecutionEngineMode + ExecutionEngineRouter
│           ├── OverlayHUD.swift                # 扩展：状态栏“操控引擎”子菜单与引擎感知标题
│           ├── VLMSettingsWindow.swift         # 扩展：窗口标题更新为“引擎、模型与语音设置”
│           └── main.swift                      # 扩展：路由器接线、WS 协议扩展、--self-test RIL 校验
└── python/
    ├── flashcua/                               # 完全独立的 Python 包（绝不 import vlm_brain / turbo_engine）
    │   ├── __init__.py
    │   ├── ril.py                              # Python 流式 RIL 解析器与校验
    │   ├── wire.py                             # 帧编解码与 liblivenet.dylib ctypes 封装
    │   ├── config.py                           # .flashcua_profiles.json 管理、脱敏、RTT 探测、OpenAI 连通测试
    │   ├── openai_bridge.py                    # 可选本地 OpenAI 兼容 QUIC 桥接（不覆盖 ~/live/endpoint.json）
    │   └── bridge_manager.py                   # openai_bridge 子进程按需生命周期托管
    ├── orchestrator.py                         # 公共控制面：双引擎路由、/flashcua-config、/mode、/status
    ├── settings_ui.py                          # 统一设置页：顶部双引擎切换 + 分 Tab 独立预设配置
    ├── mcp_server.py                           # skydive_set_mode 增加 execution_engine 参数
    ├── doctor.py                               # 增加 FlashCUA / livenet / PyAV 体检项
    └── test_flashcua_integration.py            # 独立集成与等价性测试套件（纯 stdlib unittest）
```

### 隔离约束
- `macos-host/Sources/FlashCUAEngine/` **不依赖** `SkydiveHost` 的 `ScreenObserver`、`ActionExecutor`、`BrowserBridge` 或 `OverlayHUD`。
- `python/flashcua/` **不 import** `vlm_brain`、`turbo_engine`、`continuous_stream` 或 `planner`。
- `.flashcua_profiles.json` 与 `.vlm_profiles.json`、`.skill_cache.json` 完全分表存储，互不读写。

---

## 3. 架构总览与引擎生命周期互斥

```mermaid
flowchart TD
    subgraph Shell["共享外壳 (SkydiveHost.app & 控制面)"]
        HUD["OverlayHUD (悬浮窗 / 状态栏 / Esc×2 / 权限)"]
        Speech["SpeechEngine (Vokie 云端 / 本机 local_duplex)"]
        Router["ExecutionEngineRouter (classic | flashcua)"]
        Ctrl["orchestrator.py 控制面 (/status, /mode, /enqueue, /stop, /settings, MCP)"]
    end

    HUD --> Router
    Speech --> Router
    Ctrl <-->|"WS /host"| Router

    subgraph Classic["引擎 A: Classic (原逻辑保持独立)"]
        C_Obs["ScreenObserver (AX + OCR + SoM)"]
        C_Act["ActionExecutor (JSON 动作)"]
        C_Py["vlm_brain + turbo_engine + SkillCache + .vlm_profiles.json"]
    end

    subgraph Flash["引擎 B: FlashCUA (独立模块)"]
        F_Eyes["FlashEyes + FlashVideo (10fps H.265/RTD1/KEY1)"]
        F_Sess["FlashSession (CLiveNet / liblivenet.a QUIC+FEC)"]
        F_Exec["FlashRilReader + FlashHands + FlashOverlay"]
        F_Cfg[".flashcua_profiles.json"]
        F_Native["Native QUIC Server (远端多会话 GPU)"]
        F_Bridge["可选 python/flashcua/openai_bridge.py"]
    end

    Router -->|"classic"| Classic
    Router -->|"flashcua"| Flash
    F_Eyes --> F_Sess
    F_Sess --> F_Exec
    F_Sess -.->|"native_quic"| F_Native
    F_Sess -.->|"openai_bridge (按需托管)"| F_Bridge
```

### 3.1 `classic → flashcua` 原子切换状态机
1. `ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()` 取消 Classic 在途动作并释放按键。
2. 清理 `OverlayHUD` 标注与光标胶囊。
3. `ScreenObserver.shared.setPreindexSuppressed(true)` 并 `ScreenObserver.shared.stopLiveStream()`，释放 Classic 的 `SCStream`。
4. Orchestrator 侧（若当前 FlashCUA 预设为 `openai_bridge`）通过 `FlashCUABridgeManager` 按需拉起 `python/flashcua/openai_bridge.py`，生成临时随机 `LIVE_KEY` 并等待端口监听就绪。
5. `SkydiveHost` 收到 `set_execution_engine`（附带解析后的 `flashcua_config`），若未处于停止态（`!isStopped`），调用 `await FlashCUAEngine.shared.activate(config: flashConfig)`：开启 `FlashEyes` `SCStream` → `FlashOverlay.cover(area)` → 建立 `FlashSession` QUIC 连接 → 发送 `prompt.txt` 与 `after_action: true`。
6. 状态栏标题更新为 `✦ Vokie Dive · Flash`，Classic 专属菜单项（`Cursorless`、`Continuous`）置灰。

### 3.2 `flashcua → classic` 原子切换状态机
1. 调用 `FlashCUAEngine.shared.deactivate()`：`session.stop()` → `hands.drop()` → `FlashOverlay.reset()` → 停止 `FlashEyes` `SCStream` → 后台关闭 QUIC 连接。
2. Orchestrator 侧调用 `await flashcua_bridge.stop()` 停止本地桥接子进程（若正在运行），释放端口与内存。
3. 恢复 `ScreenObserver.shared.setPreindexSuppressed(false)`；若未处于停止态且拥有录屏权限，调用 `await ScreenObserver.shared.startLiveStream()`。
4. 状态栏标题恢复为 `✦ Vokie Dive`，恢复 Classic 专属菜单项可用状态。

---

## 4. 统一语音 / 文本 / HTTP / MCP 路由规范

所有语音事件统一经过 `SpeechEngine` → `orchestrator.py`（VAD、声纹校验、话轮断句、`STOP_COMMANDS`、`MIDFLIGHT_ABANDON_PHRASES`）：

| 输入来源 | `execution_engine == "classic"` | `execution_engine == "flashcua"` |
| --- | --- | --- |
| 开口预热 / 预索引 | 触发 `preindex_screen`、`maybe_speculative_prewarm`、`maybe_advance_continuous_speech` | **全部跳过**（保持纯粹像素流语义，不触发 `ScreenObserver`） |
| 本机 `local_duplex` 零延迟快捷指令 | 未执行任务时允许本地快捷键直达 | `suppressLocalInstantCommands` 恒返回 `true`，交由统一流程处理 |
| 最终语音句 `commit_utterance` | `enqueue_task` 进入 Classic 队列 | 调用 `dispatch_flashcua_instruction`，下发 `{"type": "flashcua_say", "run_id": ..., "text": ...}` |
| HUD 文本输入框提交 | WS `manual_instruction` → Classic 队列 | WS 连接时走 `manual_instruction` → `dispatch_flashcua_instruction`；WS 离线时直调 `FlashCUAEngine.shared.say` |
| `POST /enqueue` / MCP `skydive_enqueue` | Classic `TaskItem` 队列 | `dispatch_flashcua_instruction`，**零调用** `vlm_brain` / `turbo_engine` / `SkillCache` |
| `Esc×2` / HUD Stop / 物理鼠标让权 / `POST /stop` | `trigger_stop` + `abort_execution` | `trigger_stop` 额外下发 `{"type": "flashcua_stop"}`；Host 侧立即调 `FlashCUAEngine.shared.stopCurrentTurn()` |
| FlashCUA 状态回报 | 无 | Host 通过 WS 发送 `{"type": "flashcua_event", ...}`（`state_changed` / `action_stream` / `turn_finished` / `turn_metrics`），更新 `state.flashcua_status` 与 `completed_history` |

---

## 5. 独立配置 Schema 与界面设计

### 5.1 配置文件隔离
- Classic：继续使用 `.vlm_profiles.json` 与 `SKYDIVE_VLM_*`。
- FlashCUA：独立使用 `.flashcua_profiles.json`（已加入 `.gitignore`）与 `FLASHCUA_*` 环境变量；首次初始化时若发现 `~/live/endpoint.json` 则**只读**读取其中的 `relay`/`key` 作为默认 `native_quic` 预设种子。

`.flashcua_profiles.json` 结构示例：
```json
{
  "active_id": "flashcua-native",
  "profiles": [
    {
      "id": "flashcua-native",
      "name": "默认 FlashCUA QUIC 服务",
      "mode": "native_quic",
      "relay": "101.71.76.120:9000",
      "key": "",
      "url": "",
      "model": "",
      "api_key": "",
      "bridge_port": 18765,
      "thinking": true,
      "reasoning_effort": "low",
      "max_turns": 25,
      "size": "1280x736",
      "tick_ms": 100,
      "keep_pointer": true,
      "overlay": true,
      "prompt_file": ""
    },
    {
      "id": "flashcua-openai-bridge",
      "name": "FlashCUA OpenAI 模型桥接",
      "mode": "openai_bridge",
      "relay": "",
      "key": "",
      "url": "",
      "model": "qwen4-35b-a3b",
      "api_key": "",
      "bridge_port": 18765,
      "thinking": true,
      "reasoning_effort": "low",
      "max_turns": 25,
      "size": "1280x736",
      "tick_ms": 100,
      "keep_pointer": true,
      "overlay": true,
      "prompt_file": ""
    }
  ]
}
```

### 5.2 新增 HTTP 控制面接口
- `GET /status`：新增 `execution_engine`、`flashcua_status`。
- `POST /mode`：新增可选字段 `execution_engine: "classic" | "flashcua"`。
- `GET /flashcua-config`：返回脱敏后的 `.flashcua_profiles.json`、`active_id`、`pyav_available`、`bridge_running`、`execution_engine`、`flashcua_status`。
- `POST /flashcua-config`：保存/新建/激活 FlashCUA 预设；若当前处于 `flashcua` 引擎，自动重启/停止托管桥接并热推送 `flashcua_config` 给 `SkydiveHost`。
- `POST /flashcua-config/test`：`native_quic` 在独立子进程调用 `ln_probe` 测 RTT；`openai_bridge` 校验安全策略并探测 `/models`。
- `DELETE /flashcua-config/profiles/{profile_id}`：删除非内置预设。

### 5.3 状态栏菜单与设置页布局
- **状态栏菜单**（位于「语音引擎 (ASR)」上方）：
  - `操控引擎 (Engine)`
    - `🧠 Vokie Dive 原生引擎 (Classic / SoM)`
    - `⚡️ FlashCUA 实时引擎 (RIL / QUIC)`
  - 设置项标题：`🧠 引擎与模型设置...`
- **设置页（`/settings`）**：
  - 顶部双全局分段开关：**语音引擎 (ASR)** 与 **操控引擎 (Engine)**；
  - 下方分 Tab 独立配置：**Tab 1 · Classic 模型配置**（原有 `.vlm_profiles.json` UI） / **Tab 2 · FlashCUA 连接与模型配置**（`.flashcua_profiles.json` UI，含 `native_quic` 与 `openai_bridge` 双模式表单及安全提示）。

---

## 6. 兼容性、防误杀与安全保障

1. **macOS 14 部署目标兼容**：
   - `native/livenet` 编译显式使用 `env -u MACOSX_DEPLOYMENT_TARGET cargo build --release --locked`，沿用 Rust 在 Apple Silicon 上的默认 `minos 11.0` 目标，避免污染宿主 `proc-macro` 动态库并干净链接进 Swift `.macOS(.v14)` 目标。
   - `FlashOverlay.swift` 中 `FlashNoteView` 对 macOS 26 专属 API `.glassEffect(...)` 使用 `if #available(macOS 26.0, *)` 保护，低版本优雅回退至 `.ultraThinMaterial`。
2. **物理鼠标接管防误触发**：
   - `FlashHands` 默认使用 `eventMark = 0x534B5944`（与 `OverlayHUD.aiEventTag` 一致），并在 `post(_:)` 与 `keepPointer` 模式的 `CGWarpMouseCursorPosition` 前触发 `onSyntheticActivity` 调用 `OverlayHUD.shared.markSyntheticActivity()`。
   - 用户真正大幅晃动物理鼠标或点击非 HUD 区域时，仍然触发让权急停并调用 `FlashCUAEngine.shared.stopCurrentTurn()`。
3. **主线程键盘布局读取**：
   - `FlashHands.readLayout()` 必须在 `@MainActor` 初始化阶段执行，避免 `TISCopyCurrentASCIICapableKeyboardLayoutInputSource` 在非主线程崩溃。
4. **不覆盖用户 `~/live/endpoint.json`**：
   - 本地 `python/flashcua/openai_bridge.py` 默认不写入 `~/live/endpoint.json`（仅在显式传入 `--write-home-endpoint` 时写入），托管模式通过 WS `flashcua_config` 将 `127.0.0.1:<bridge_port>` 与临时 `LIVE_KEY` 直接下发给 `SkydiveHost`。
5. **PyAV（`av`）缺失自动兜底**：
   - `FlashCUABridgeManager` 启动时检测 `has_pyav()`；若本机未安装 PyAV，自动为 `FlashEyes` 下发 `exact_only: true`，走纯 `KEY1`/`RTD1` 帧（仅依赖 `zlib` + `numpy`）完成闭环传输；Native QUIC 直连远端服务器不受影响（Mac 端仅用 Apple 原生 `VideoToolbox` 编码 H.265）。
6. **密钥脱敏与可信网络提示**：
   - `/flashcua-config` 与 `doctor.py` 对 `key`、`api_key` 统一掩码/脱敏。
   - `openai_bridge` 拒绝通过明文 HTTP 向公网主机发送非空 API Key。
   - `livenet` 的 TCP rendezvous key 为明文握手且 QUIC 跳过公网证书校验，设置页明确提示仅用于本机/内网/可信环境。
