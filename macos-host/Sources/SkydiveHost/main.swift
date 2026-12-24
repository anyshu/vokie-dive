import AppKit
import AVFoundation
import CoreGraphics
import FlashCUAEngine
import Foundation

final class HostAppController: NSObject, NSApplicationDelegate {
    private let wsURL: URL
    private let speechEngine = SpeechEngine()
    private var engineRouter: ExecutionEngineRouter!
    private var webSocketTask: URLSessionWebSocketTask?
    private let urlSession = URLSession(configuration: .default)
    private var isConnected = false
    private var reconnectScheduled = false
    private let aiRunningLock = NSLock()
    private var aiRunningSnapshot = false
    private var isFlashCUAModeSnapshot = false

    init(wsURL: URL) {
        self.wsURL = wsURL
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Task { @MainActor in
            self.engineRouter = ExecutionEngineRouter()
            self.setFlashCUAModeSnapshot(self.engineRouter.currentMode == .flashcua)
            self.wireFlashCUAEvents()
            OverlayHUD.shared.show()
            setupHUDCallbacks()
            await refreshPermissionsAndStartSpeech()
            connectWebSocket()
        }
    }

    private func setFlashCUAModeSnapshot(_ active: Bool) {
        aiRunningLock.lock()
        isFlashCUAModeSnapshot = active
        aiRunningLock.unlock()
    }

    @MainActor
    private func wireFlashCUAEvents() {
        FlashCUAEngine.shared.onEvent = { [weak self] evt in
            guard let self else { return }
            switch evt {
            case .stateChanged(let st, let detail, let rttMs):
                let rttStr = rttMs.map { String(format: " · %.0fms", $0) } ?? ""
                if self.engineRouter.currentMode == .flashcua {
                    OverlayHUD.shared.updateConnectionStatus("FlashCUA · \(detail)\(rttStr)")
                }
                var payload: [String: Any] = [
                    "type": "flashcua_event",
                    "event": "state_changed",
                    "state": st.rawValue,
                    "detail": detail,
                ]
                if let rttMs { payload["rtt_ms"] = rttMs }
                self.sendJSON(payload)

            case .actionStream(let runId, let actId, let ril, let isFinal):
                var payload: [String: Any] = [
                    "type": "flashcua_event",
                    "event": "action_stream",
                    "act_id": Int(actId),
                    "ril": ril,
                    "is_final": isFinal,
                ]
                if let runId { payload["run_id"] = runId }
                self.sendJSON(payload)

            case .turnFinished(let runId, let summary, let failed, let reason):
                OverlayHUD.shared.playFeedbackSound(failed ? "confirm" : "done")
                var payload: [String: Any] = [
                    "type": "flashcua_event",
                    "event": "turn_finished",
                    "summary": summary,
                    "failed": failed,
                    "reason": reason,
                ]
                if let runId { payload["run_id"] = runId }
                self.sendJSON(payload)

            case .turnMetrics(let rttMs, let answerMs):
                if self.engineRouter.currentMode == .flashcua {
                    OverlayHUD.shared.updateConnectionStatus(
                        String(format: "FlashCUA · RTT %.0fms · 首包 %.0fms", rttMs, answerMs)
                    )
                }
                self.sendJSON([
                    "type": "flashcua_event",
                    "event": "turn_metrics",
                    "rtt_ms": rttMs,
                    "answer_ms": answerMs,
                ])
            }
        }
    }

    @MainActor
    private func setupHUDCallbacks() {
        OverlayHUD.shared.onEmergencyStop = { [weak self] in
            ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
            if self?.engineRouter.currentMode == .flashcua {
                FlashCUAEngine.shared.stopCurrentTurn()
            }
            self?.speechEngine.commitUtterance()
            let paused = OverlayHUD.shared.isStopped
            self?.sendJSON([
                "type": "emergency_stop",
                "reason": "esc_double",
                "clear_queue": true,
                "pause_listening": paused
            ])
            if !paused {
                OverlayHUD.shared.updateConnectionStatus("Vokie Dive · 已中断全部任务")
            }
        }
        OverlayHUD.shared.onSetStopped = { [weak self] stopped in
            if stopped {
                ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
                self?.speechEngine.stop(manual: true)
                self?.sendJSON([
                    "type": "emergency_stop",
                    "reason": "hud_stop",
                    "clear_queue": true,
                    "pause_listening": true
                ])
                Task { @MainActor [weak self] in
                    await self?.engineRouter.handleStoppedChanged(true)
                }
            } else {
                self?.sendJSON(["type": "set_listening", "paused": false])
                Task { @MainActor [weak self] in
                    guard let self = self else { return }
                    await self.engineRouter.handleStoppedChanged(false)
                    do {
                        try await self.speechEngine.start()
                    } catch {
                        OverlayHUD.shared.applyStoppedUI(true)
                        OverlayHUD.shared.updateConnectionStatus("Vokie Dive · 启动失败: \(error.localizedDescription)")
                    }
                }
            }
        }
        OverlayHUD.shared.onPhysicalMouseTakeover = { [weak self] in
            ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
            if self?.engineRouter.currentMode == .flashcua {
                FlashCUAEngine.shared.stopCurrentTurn()
            }
            self?.sendJSON(["type": "emergency_stop", "reason": "human_mouse_takeover"])
            OverlayHUD.shared.hideCursorPill()
            OverlayHUD.shared.updateConnectionStatus("Vokie Dive · ✋ 已手动接管鼠标")
            OverlayHUD.shared.playFeedbackSound("stopped")
        }
        OverlayHUD.shared.onToggleMute = { [weak self] muted in
            self?.speechEngine.setMuted(muted)
            OverlayHUD.shared.updateVAD(speechProb: 0.0, inSpeech: false)
            if muted {
                OverlayHUD.shared.updateTranscript("")
            }
        }
        OverlayHUD.shared.onToggleVoiceprint = { [weak self] in
            self?.sendJSON(["type": "toggle_voiceprint"])
        }
        OverlayHUD.shared.onSubmitInstruction = { [weak self] text in
            guard let self else { return }
            if self.isConnected {
                self.sendJSON(["type": "manual_instruction", "text": text])
            } else if self.engineRouter.currentMode == .flashcua {
                FlashCUAEngine.shared.say(text, runId: nil)
            }
        }
        OverlayHUD.shared.onToggleCursorless = { [weak self] enabled in
            self?.sendJSON(["type": "set_mode", "cursorless": enabled])
        }
        OverlayHUD.shared.onToggleDryRun = { [weak self] enabled in
            self?.engineRouter.setDryRun(enabled)
            self?.sendJSON(["type": "set_mode", "dry_run": enabled])
        }
        OverlayHUD.shared.onToggleContinuousExecution = { [weak self] enabled in
            self?.sendJSON(["type": "set_mode", "continuous_execution": enabled])
        }
        OverlayHUD.shared.onSelectMicrophone = { [weak self] uid in
            self?.speechEngine.selectInputDevice(uid: uid)
        }
        OverlayHUD.shared.onSelectOutputSpeaker = { uid in
            _ = SpeechEngine.setSystemOutputDevice(uid: uid)
        }
        OverlayHUD.shared.onSelectExecutionEngine = { [weak self] mode in
            guard let self else { return }
            self.setFlashCUAModeSnapshot(mode == .flashcua)
            self.sendJSON(["type": "set_mode", "execution_engine": mode.rawValue])
            Task { @MainActor [weak self] in
                guard let self else { return }
                await self.engineRouter.switchEngine(to: mode, isStopped: OverlayHUD.shared.isStopped)
            }
        }
        OverlayHUD.shared.onSelectVoiceEngine = { [weak self] mode in
            self?.speechEngine.selectVoiceEngineMode(mode)
            self?.sendJSON(["type": "set_mode", "voice_engine": mode.rawValue])
        }
        OverlayHUD.shared.onRequestPermissions = { [weak self] resetFirst in
            guard let self else { return }
            Task {
                await self.reRequestAllPermissions(resetFirst: resetFirst)
            }
        }
        OverlayHUD.shared.updateExecutionEngineMode(engineRouter.currentMode)
        OverlayHUD.shared.updateVoiceEngineMode(speechEngine.currentVoiceEngineMode)
    }

    private func reRequestAllPermissions(resetFirst: Bool) async {
        if resetFirst {
            let bundleID = Bundle.main.bundleIdentifier ?? "com.vokie.skydive-host"
            for service in ["Accessibility", "ScreenCapture"] {
                let proc = Process()
                proc.executableURL = URL(fileURLWithPath: "/usr/bin/tccutil")
                proc.arguments = ["reset", service, bundleID]
                try? proc.run()
                proc.waitUntilExit()
            }
        }

        let micOK = await speechEngine.requestMicrophonePermission()
        _ = await LocalFullDuplexAsrManager.requestSpeechAuthorization()

        var screenOK = ScreenObserver.shared.hasScreenCapturePermission()
        if !screenOK {
            ScreenObserver.shared.requestScreenCapturePermission()
            screenOK = ScreenObserver.shared.hasScreenCapturePermission()
        }

        var axOK = ActionExecutor.shared.hasAccessibilityPermission()
        if !axOK {
            ActionExecutor.shared.requestAccessibilityPermission()
            axOK = ActionExecutor.shared.hasAccessibilityPermission()
        }

        let finalScreenOK = screenOK
        let finalAxOK = axOK
        await MainActor.run {
            OverlayHUD.shared.updatePermissions(mic: micOK, screen: finalScreenOK, ax: finalAxOK)
            if !finalAxOK {
                if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
                    NSWorkspace.shared.open(url)
                }
            } else if !finalScreenOK {
                if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture") {
                    NSWorkspace.shared.open(url)
                }
            } else if !micOK {
                if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone") {
                    NSWorkspace.shared.open(url)
                }
            }
        }

        if finalScreenOK {
            let stopped = await MainActor.run { OverlayHUD.shared.isStopped }
            await self.engineRouter.startInitial(isStopped: stopped)
        }
    }

    private func refreshPermissionsAndStartSpeech() async {
        let micOK = await speechEngine.requestMicrophonePermission()
        var screenOK = ScreenObserver.shared.hasScreenCapturePermission()
        if !screenOK {
            ScreenObserver.shared.requestScreenCapturePermission()
            screenOK = ScreenObserver.shared.hasScreenCapturePermission()
        }
        var axOK = ActionExecutor.shared.hasAccessibilityPermission()
        if !axOK {
            ActionExecutor.shared.requestAccessibilityPermission()
            axOK = ActionExecutor.shared.hasAccessibilityPermission()
        }

        let finalScreenOK = screenOK
        let finalAxOK = axOK

        await MainActor.run {
            OverlayHUD.shared.updatePermissions(mic: micOK, screen: finalScreenOK, ax: finalAxOK)
        }

        if finalScreenOK {
            Task { @MainActor [weak self] in
                await self?.engineRouter.startInitial(isStopped: OverlayHUD.shared.isStopped)
            }
        }

        speechEngine.onTranscript = { [weak self] text, isFinal in
            guard let self else { return }
            let mode = self.speechEngine.currentVoiceEngineMode
            Task { @MainActor in
                OverlayHUD.shared.updateTranscript(text)
            }
            self.sendJSON([
                "type": "asr",
                "text": text,
                "is_final": isFinal,
                "engine": mode.rawValue,
                "endpoint_final": isFinal && mode == .localDuplex
            ])
        }

        speechEngine.onLocalVAD = { prob, inSpeech in
            Task { @MainActor in
                OverlayHUD.shared.updateVAD(speechProb: prob, inSpeech: inSpeech)
            }
        }

        speechEngine.onInstantCommandExecuted = { [weak self] text, label, elapsedMs in
            Task { @MainActor in
                OverlayHUD.shared.updateTranscript("⚡️ \(label) (\(elapsedMs)ms)")
                OverlayHUD.shared.playFeedbackSound("done")
            }
            self?.sendJSON([
                "type": "instant_executed",
                "text": text,
                "label": label,
                "elapsed_ms": elapsedMs
            ])
        }

        speechEngine.suppressLocalInstantCommands = { [weak self] in
            guard let self else { return false }
            self.aiRunningLock.lock()
            defer { self.aiRunningLock.unlock() }
            return self.aiRunningSnapshot || self.isFlashCUAModeSnapshot
        }

        speechEngine.onVoiceEngineModeChanged = { [weak self] mode in
            Task { @MainActor in
                OverlayHUD.shared.updateVoiceEngineMode(mode)
            }
            self?.sendJSON(["type": "set_mode", "voice_engine": mode.rawValue])
        }

        speechEngine.onAudioPacket160ms = { [weak self] chunk in
            self?.sendBinary(chunk)
        }

        speechEngine.onStatusChange = { msg in
            Task { @MainActor in
                OverlayHUD.shared.updateConnectionStatus("Vokie Dive · \(msg)")
            }
        }

        speechEngine.onDevicesChanged = { devices, selectedUID in
            Task { @MainActor in
                OverlayHUD.shared.updateMicrophones(devices, selectedUID: selectedUID)
            }
        }
        speechEngine.onOutputDevicesChanged = { devices in
            Task { @MainActor in
                OverlayHUD.shared.updateOutputSpeakers(devices)
            }
        }
        let initialDevices = SpeechEngine.listInputDevices()
        let initialOutputDevices = SpeechEngine.listOutputDevices()
        let initialSelectedUID = speechEngine.currentSelectedDeviceUID
        await MainActor.run {
            OverlayHUD.shared.updateMicrophones(initialDevices, selectedUID: initialSelectedUID)
            OverlayHUD.shared.updateOutputSpeakers(initialOutputDevices)
        }

        if micOK {
            do {
                try await speechEngine.start()
            } catch {
                fputs("[SkydiveHost] SpeechEngine start failed: \(error)\n", stderr)
                await MainActor.run {
                    OverlayHUD.shared.updateTranscript("语音引擎启动失败: \(error.localizedDescription)")
                }
            }
        } else {
            await MainActor.run {
                OverlayHUD.shared.updateTranscript("未授予麦克风权限（可在系统设置开启，或用下方输入框测试）")
            }
        }
    }

    private func connectWebSocket() {
        reconnectScheduled = false
        webSocketTask?.cancel(with: .goingAway, reason: nil)
        let task = urlSession.webSocketTask(with: wsURL)
        self.webSocketTask = task
        task.resume()
        isConnected = true

        Task { @MainActor in
            OverlayHUD.shared.updateConnectionStatus("Vokie Dive · 已连接")
        }
        aiRunningLock.lock()
        let execEngineRaw = isFlashCUAModeSnapshot ? ExecutionEngineMode.flashcua.rawValue : ExecutionEngineMode.classic.rawValue
        aiRunningLock.unlock()
        sendJSON([
            "type": "hello",
            "installed_apps": ScreenObserver.shared.installedApps,
            "capabilities": ["browser_control", "scroll_until", "voice_engine_switch", "flashcua_engine"],
            "voice_engine": speechEngine.currentVoiceEngineMode.rawValue,
            "execution_engine": execEngineRaw
        ])
        Task { @MainActor [weak self] in
            if OverlayHUD.shared.isStopped {
                self?.sendJSON(["type": "set_listening", "paused": true])
            }
        }
        receiveLoop(for: task)
    }

    private func scheduleReconnect() {
        guard !reconnectScheduled else { return }
        reconnectScheduled = true
        isConnected = false
        Task { @MainActor in
            OverlayHUD.shared.updateConnectionStatus("Vokie Dive · 重连中...")
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + 1.5) { [weak self] in
            self?.connectWebSocket()
        }
    }

    private func receiveLoop(for task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            guard let self = self else { return }
            switch result {
            case .failure(let err):
                fputs("[SkydiveHost] WS receive error: \(err.localizedDescription)\n", stderr)
                self.scheduleReconnect()
            case .success(let message):
                switch message {
                case .string(let text):
                    self.handleIncomingText(text)
                case .data(let data):
                    if let text = String(data: data, encoding: .utf8) {
                        self.handleIncomingText(text)
                    }
                @unknown default:
                    break
                }
                self.receiveLoop(for: task)
            }
        }
    }

    private func handleIncomingText(_ text: String) {
        guard let data = text.data(using: .utf8),
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = json["type"] as? String else {
            return
        }

        switch type {
        case "prepare_utterance":
            speechEngine.prepareFinalize()

        case "commit_utterance":
            speechEngine.commitUtterance()
            Task { @MainActor in
                OverlayHUD.shared.updateTranscript("")
            }

        case "set_host_stopped":
            let stopped = json["stopped"] as? Bool ?? true
            if stopped {
                ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
                speechEngine.stop(manual: true)
                Task { @MainActor in
                    OverlayHUD.shared.applyStoppedUI(true)
                    OverlayHUD.shared.playFeedbackSound("stopped")
                }
            } else {
                Task { @MainActor in
                    OverlayHUD.shared.applyStoppedUI(false)
                }
                Task { [weak self] in
                    try? await self?.speechEngine.start()
                }
            }

        case "set_voice_engine":
            if let raw = json["voice_engine"] as? String,
               let mode = VoiceEngineMode.parse(raw) {
                speechEngine.selectVoiceEngineMode(mode)
                Task { @MainActor in
                    OverlayHUD.shared.updateVoiceEngineMode(mode)
                }
            }

        case "set_execution_engine":
            if let raw = json["execution_engine"] as? String,
               let mode = ExecutionEngineMode.parse(raw) {
                let flashCfg = json["flashcua_config"] as? [String: Any]
                self.setFlashCUAModeSnapshot(mode == .flashcua)
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    if let flashCfg {
                        await self.engineRouter.updateFlashConfig(flashCfg, applyIfActive: false)
                    }
                    await self.engineRouter.switchEngine(to: mode, isStopped: OverlayHUD.shared.isStopped)
                }
            }

        case "flashcua_config":
            if let cfg = json["config"] as? [String: Any] {
                Task { @MainActor [weak self] in
                    await self?.engineRouter.updateFlashConfig(cfg, applyIfActive: true)
                }
            }

        case "flashcua_say":
            if let text = json["text"] as? String, !text.isEmpty {
                let runId = json["run_id"] as? String
                Task { @MainActor in
                    FlashCUAEngine.shared.say(text, runId: runId)
                }
            }

        case "flashcua_stop":
            Task { @MainActor in
                FlashCUAEngine.shared.stopCurrentTurn()
            }

        case "hud_state":
            let speechProb = json["speech_prob"] as? Double ?? 0.0
            let inSpeech = json["in_speech"] as? Bool ?? false
            let running = json["running_task"] as? String
            aiRunningLock.lock()
            aiRunningSnapshot = (running != nil && !running!.isEmpty)
            let isFlashMode = isFlashCUAModeSnapshot
            aiRunningLock.unlock()
            let stepText = json["step_text"] as? String
            let queuedCount = json["queued_count"] as? Int ?? 0
            let queuedPreview = json["queued_preview"] as? [String] ?? []
            let vpEnrolled = json["voiceprint_enrolled"] as? Bool ?? false
            let vpArmed = json["voiceprint_armed"] as? Bool ?? false
            let pendingConfirm = json["pending_confirmation"] as? String
            ScreenObserver.shared.setPreindexSuppressed(
                isFlashMode || (running != nil && !running!.isEmpty) || (pendingConfirm != nil && !pendingConfirm!.isEmpty)
            )
            let cursorless = json["cursorless"] as? Bool ?? false
            let dryRun = json["dry_run"] as? Bool ?? false
            let continuousExecution = json["continuous_execution"] as? Bool ?? true
            let voiceEngineRaw = json["voice_engine"] as? String
            let execEngineRaw = json["execution_engine"] as? String
            let micOK = speechEngine.hasMicrophonePermission()
            let screenOK = ScreenObserver.shared.hasScreenCapturePermission()
            let axOK = ActionExecutor.shared.hasAccessibilityPermission()
            let isLocalVoice = speechEngine.currentVoiceEngineMode == .localDuplex

            Task { @MainActor in
                OverlayHUD.shared.updatePermissions(mic: micOK, screen: screenOK, ax: axOK)
                if !isLocalVoice {
                    OverlayHUD.shared.updateVAD(speechProb: speechProb, inSpeech: inSpeech)
                }
                OverlayHUD.shared.updateVoiceprint(enrolled: vpEnrolled, armed: vpArmed)
                if let raw = voiceEngineRaw, let mode = VoiceEngineMode.parse(raw) {
                    OverlayHUD.shared.updateVoiceEngineMode(mode)
                }
                if let raw = execEngineRaw, let mode = ExecutionEngineMode.parse(raw), mode != self.engineRouter.currentMode {
                    self.setFlashCUAModeSnapshot(mode == .flashcua)
                    await self.engineRouter.switchEngine(to: mode, isStopped: OverlayHUD.shared.isStopped)
                }
                self.engineRouter.setDryRun(dryRun)
                OverlayHUD.shared.updateModes(
                    cursorless: cursorless,
                    dryRun: dryRun,
                    continuousExecution: continuousExecution
                )
                OverlayHUD.shared.updateTasks(
                    running: running,
                    stepText: stepText,
                    queuedCount: queuedCount,
                    queuedPreview: queuedPreview,
                    pendingConfirmation: pendingConfirm
                )
            }

        case "feedback_sound":
            let kind = json["kind"] as? String ?? "enqueued"
            Task { @MainActor in
                OverlayHUD.shared.playFeedbackSound(kind)
            }

        case "voice_say":
            let sayText = json["text"] as? String ?? ""
            Task { @MainActor in
                OverlayHUD.shared.speakShort(sayText)
            }

        case "voice_stop":
            Task { @MainActor in
                OverlayHUD.shared.stopSpeakingImmediate()
            }

        case "abort_execution":
            ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
            Task { @MainActor in
                OverlayHUD.shared.hideCursorPill()
            }

        case "clear_annotations":
            Task { @MainActor in
                OverlayHUD.shared.clearAnnotations()
            }

        case "preview_box":
            let duration = json["duration"] as? Double ?? 0.5
            let isWarn = (json["color"] as? String ?? "") == "red"
            let capRect = ScreenObserver.shared.latestCaptureRect
            if let elDict = json["element"] as? [String: Any],
               let x = elDict["x"] as? Int,
               let y = elDict["y"] as? Int {
                let el = UIElement(
                    id: elDict["id"] as? Int ?? 0,
                    source: elDict["source"] as? String ?? "ax",
                    role: elDict["role"] as? String ?? "button",
                    text: elDict["text"] as? String ?? "",
                    x: x,
                    y: y,
                    w: elDict["w"] as? Int ?? 40,
                    h: elDict["h"] as? Int ?? 30
                )
                Task { @MainActor in
                    OverlayHUD.shared.flashElementBox(el, captureRect: capRect, isWarning: isWarn, duration: duration)
                }
            }

        case "preindex_screen":
            let reason = json["reason"] as? String ?? "ws"
            ScreenObserver.shared.preindexFrontmostWindowAsync(reason: reason)

        case "validate_target":
            let reqId = json["request_id"] as? String ?? ""
            let expPID = (json["expected_pid"] as? NSNumber).map { pid_t($0.int32Value) }
            let expEpoch = (json["expected_epoch"] as? NSNumber).map { UInt64($0.uint64Value) }
            let res = ScreenObserver.shared.validateLiveActionTarget(expectedPID: expPID, expectedEpoch: expEpoch)
            self.sendJSON([
                "type": "rpc_response",
                "request_id": reqId,
                "result": [
                    "valid": res.valid,
                    "reason": res.reason ?? ""
                ]
            ])

        case "observe_request":
            let reqId = json["request_id"] as? String ?? ""
            var roiTuple: (x: Double, y: Double)? = nil
            if let roiArr = json["roi_focus"] as? [Any], roiArr.count >= 2,
               let rx = (roiArr[0] as? NSNumber)?.doubleValue,
               let ry = (roiArr[1] as? NSNumber)?.doubleValue {
                roiTuple = (rx, ry)
            }
            let capturedRoi = roiTuple
            Task {
                await ScreenObserver.shared.awaitPendingPreindex()
                do {
                    let obs = try await ScreenObserver.shared.captureAndObserve(roiFocus: capturedRoi)
                    let encoded = try JSONEncoder().encode(obs)
                    var payload = (try JSONSerialization.jsonObject(with: encoded) as? [String: Any]) ?? [:]
                    payload["type"] = "observe_response"
                    payload["request_id"] = reqId
                    self.sendJSON(payload)
                } catch {
                    self.sendJSON([
                        "type": "observe_response",
                        "request_id": reqId,
                        "error": error.localizedDescription,
                        "frontmost_app": NSWorkspace.shared.frontmostApplication?.localizedName ?? "Unknown",
                        "window_title": "",
                        "installed_apps": ScreenObserver.shared.installedApps,
                        "ui_elements": [],
                        "ocr_elements": []
                    ])
                }
            }

        case "execute_action":
            let reqId = json["request_id"] as? String ?? ""
            let actionObj = json["action"] as? [String: Any] ?? [:]
            Task {
                var res = await ActionExecutor.shared.execute(actionObj)
                res["active_tiles"] = ScreenObserver.shared.latestActiveTiles
                res["frontmost_app"] = await MainActor.run {
                    NSWorkspace.shared.frontmostApplication?.localizedName ?? ""
                }
                self.sendJSON([
                    "type": "execute_result",
                    "request_id": reqId,
                    "result": res
                ])
            }

        case "browser_control":
            let reqId = json["request_id"] as? String ?? ""
            Task {
                let res = await BrowserBridge.shared.handleRPC(json)
                self.sendJSON([
                    "type": "browser_control_result",
                    "request_id": reqId,
                    "result": res
                ])
            }

        default:
            break
        }
    }

    private func sendJSON(_ dict: [String: Any]) {
        guard isConnected, let task = webSocketTask,
              let data = try? JSONSerialization.data(withJSONObject: dict),
              let str = String(data: data, encoding: .utf8) else {
            return
        }
        task.send(.string(str)) { _ in }
    }

    private func sendBinary(_ data: Data) {
        guard isConnected, let task = webSocketTask else { return }
        task.send(.data(data)) { _ in }
    }
}

func runSelfTest() -> Never {
    let sem = DispatchSemaphore(value: 0)
    var exitCode: Int32 = 1

    Task {
        let micOK = AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
        let screenOK = ScreenObserver.shared.hasScreenCapturePermission()
        let axOK = ActionExecutor.shared.hasAccessibilityPermission()
        let speechInfo = await SpeechEngine.checkAvailability()
        let multiChOK = SpeechEngine.verifyMultiChannelDownmix()
        let inputDevices = SpeechEngine.listInputDevices()
        let outputDevices = SpeechEngine.listOutputDevices()
        let audioDeviceEnumOK = !inputDevices.isEmpty
        let audioBootOK = SpeechEngine.verifyAudioEngineBoot()
        let switchOK = await SpeechEngine.verifyMicSwitchPipelineRebuild()
        let trueStopOK = await SpeechEngine.verifyTrueStopAndResume()
        let vokieAsrOK = SpeechEngine.verifyVokieAsrStack()
        let localDuplexOK = LocalFullDuplexAsrManager.verifyLocalDuplexStack()
        let benignAudioGuardOK = (
            SpeechEngine.shouldIgnoreBenignAudioConfigChange(
                engineRunning: true,
                currentSampleRate: 48000,
                currentChannelCount: 1,
                activeSampleRate: 48000,
                activeChannelCount: 1
            )
            && !SpeechEngine.shouldIgnoreBenignAudioConfigChange(
                engineRunning: true,
                currentSampleRate: 44100,
                currentChannelCount: 1,
                activeSampleRate: 48000,
                activeChannelCount: 1
            )
        )
        let bounds = CGDisplayBounds(CGMainDisplayID())
        let somTest = ScreenObserver.shared.testSyntheticSoM()

        // High-density top chrome + viewport content quota self-test
        var topTabs: [UIElement] = []
        for i in 0..<55 {
            let row = i / 19
            let col = i % 19
            topTabs.append(UIElement(
                id: 0,
                source: "ax",
                role: "tab",
                text: "Tab\(i + 1)",
                x: 30 + col * 50,
                y: 35 + row * 30,
                w: 40,
                h: 20
            ))
        }
        var contentItems: [UIElement] = []
        for j in 0..<25 {
            let row = j / 5
            let col = j % 5
            contentItems.append(UIElement(
                id: 0,
                source: "ax",
                role: "link",
                text: "Item\(j + 1)",
                x: 120 + col * 180,
                y: 220 + row * 140,
                w: 120,
                h: 32
            ))
        }
        let quotaMerged = ScreenObserver.shared.mergeElements(ax: topTabs + contentItems, ocr: [])
        var extraContent = contentItems
        for k in 25..<70 {
            let row = (k - 25) / 9
            let col = (k - 25) % 9
            extraContent.append(UIElement(
                id: 0,
                source: "ax",
                role: "button",
                text: "Ep\(k + 1)",
                x: 80 + col * 100,
                y: 260 + row * 110,
                w: 60,
                h: 28
            ))
        }
        let overQuotaMerged = ScreenObserver.shared.mergeElements(ax: topTabs + extraContent, ocr: [])
        let viewportQuotaPassed = (
            quotaMerged.count == 80
            && quotaMerged.filter { $0.y >= 125 }.count >= 20
            && overQuotaMerged.count == 80
            && overQuotaMerged.filter { $0.y >= 125 }.count == 68
        )

        let isoAX = [
            UIElement(id: 0, source: "ax", role: "button", text: "", x: 500, y: 500, w: 60, h: 32),
            UIElement(id: 0, source: "ax", role: "button", text: "删除", x: 200, y: 200, w: 60, h: 30)
        ]
        let isoOCR = [
            UIElement(id: 0, source: "ocr", role: "text", text: "播放", x: 500, y: 500, w: 40, h: 20),
            UIElement(id: 0, source: "ocr", role: "text", text: "删除", x: 800, y: 200, w: 40, h: 20)
        ]
        let isoSeparated = ScreenObserver.shared.mergeSeparatedElements(ax: isoAX, ocr: isoOCR)
        let ocrIsolationPassed = (
            isoSeparated.interactive.count == 2
            && isoSeparated.interactive.allSatisfy { $0.source == "ax" && $0.role != "text" }
            && isoSeparated.interactive.contains(where: { $0.text == "播放" && $0.x == 500 && $0.y == 500 })
            && isoSeparated.ocrOnly.count == 1
            && isoSeparated.ocrOnly[0].id == 0
            && isoSeparated.ocrOnly[0].source == "ocr"
            && isoSeparated.ocrOnly[0].text == "删除"
            && isoSeparated.ocrOnly[0].x == 800
        )

        let wideContainerOCR = UIElement(id: 0, source: "ax", role: "cell", text: "", x: 180, y: 500, w: 220, h: 60)
        let topLeftOCR = UIElement(id: 0, source: "ocr", role: "text", text: "Alice Hello", x: 130, y: 490, w: 80, h: 18)
        let aggOCR = ScreenObserver.shared.mergeSeparatedElements(ax: [wideContainerOCR], ocr: [topLeftOCR])
        let aggLegacyOCR = ScreenObserver.shared.mergeElements(ax: [wideContainerOCR], ocr: [topLeftOCR])
        let wideContainerAX = UIElement(id: 0, source: "ax", role: "row", text: "", x: 180, y: 600, w: 220, h: 60)
        let childAXText = UIElement(id: 0, source: "ax", role: "text", text: "Alice Hello", x: 130, y: 590, w: 80, h: 18)
        let giantContainer = UIElement(id: 0, source: "ax", role: "cell", text: "", x: 500, y: 500, w: 800, h: 600)
        let aggNonInteractiveAX = ScreenObserver.shared.mergeSeparatedElements(
            ax: [wideContainerAX, childAXText, giantContainer],
            ocr: [UIElement(id: 0, source: "ocr", role: "text", text: "Outside Giant", x: 350, y: 350, w: 90, h: 18)]
        )
        let containerLabelAggregationPassed = (
            aggOCR.interactive.count == 1
            && aggOCR.interactive[0].text.contains("Alice Hello")
            && !aggOCR.ocrOnly.contains(where: { $0.text.contains("Alice Hello") })
            && aggLegacyOCR.count == 1
            && aggLegacyOCR[0].text.contains("Alice Hello")
            && aggNonInteractiveAX.interactive.contains(where: { $0.role == "row" && $0.text.contains("Alice Hello") })
            && aggNonInteractiveAX.interactive.contains(where: { $0.w == 800 && $0.text.isEmpty })
            && aggNonInteractiveAX.ocrOnly.contains(where: { $0.text == "Outside Giant" })
        )

        let catalogStrings = SpeechContextCatalog.contextualStrings()
        let speechContextCatalogPassed = !catalogStrings.isEmpty
            && catalogStrings.count <= 120
            && !ScreenObserver.shared.installedApps.isEmpty

        var appBundleResolutionPassed = SpeechContextCatalog.resolveApp(named: "备忘录")?.bundlePath.hasSuffix("/Notes.app") == true
        if let calcTarget = SpeechContextCatalog.resolveApp(named: "Calculator") {
            let calcTypo = SpeechContextCatalog.resolveApp(named: "Clculator")
            appBundleResolutionPassed = appBundleResolutionPassed && (calcTypo?.bundlePath == calcTarget.bundlePath)
        }
        if let dimTarget = SpeechContextCatalog.resolveApp(named: "DimAgent") {
            let typoResolved = SpeechContextCatalog.resolveApp(named: "Dmagent")
            let spacedResolved = SpeechContextCatalog.resolveApp(named: "dim agent")
            appBundleResolutionPassed = appBundleResolutionPassed
                && typoResolved?.bundlePath == dimTarget.bundlePath
                && spacedResolved?.bundlePath == dimTarget.bundlePath
        }
        if let neteaseTarget = SpeechContextCatalog.resolveApp(named: "NeteaseMusic") {
            let zhResolved = SpeechContextCatalog.resolveApp(named: "网易云音乐")
            appBundleResolutionPassed = appBundleResolutionPassed
                && zhResolved?.bundlePath == neteaseTarget.bundlePath
        }

        let redactedWithPlaceholder = ScreenObserver.sanitizeAXLabel(
            role: "AXSecureTextField",
            subrole: nil,
            title: nil,
            desc: nil,
            placeholder: "输入密码",
            value: "s3cr3t!"
        )
        let redactedEmpty = ScreenObserver.sanitizeAXLabel(
            role: "AXTextField",
            subrole: "AXSecureTextField",
            title: nil,
            desc: nil,
            placeholder: nil,
            value: "s3cr3t!"
        )
        let secureFieldRedactionPassed = redactedWithPlaceholder.isSecure
            && !redactedWithPlaceholder.label.contains("s3cr3t!")
            && redactedWithPlaceholder.label == "输入密码"
            && redactedEmpty.isSecure
            && !redactedEmpty.label.contains("s3cr3t!")
            && redactedEmpty.label == "[密码框]"

        let baseRect = CGRect(x: 100, y: 100, width: 800, height: 600)
        let sameWindow = ScreenObserver.isWindowObservationStale(
            observedPID: 4242,
            observedMode: "window",
            observedRect: baseRect,
            currentFrontPID: 4242,
            ownPID: 9999,
            currentWindowRect: CGRect(x: 105, y: 104, width: 804, height: 600)
        )
        let changedApp = ScreenObserver.isWindowObservationStale(
            observedPID: 4242,
            observedMode: "window",
            observedRect: baseRect,
            currentFrontPID: 5151,
            ownPID: 9999,
            currentWindowRect: baseRect
        )
        let movedWindow = ScreenObserver.isWindowObservationStale(
            observedPID: 4242,
            observedMode: "window",
            observedRect: baseRect,
            currentFrontPID: 4242,
            ownPID: 9999,
            currentWindowRect: CGRect(x: 140, y: 100, width: 800, height: 600)
        )
        let displayMode = ScreenObserver.isWindowObservationStale(
            observedPID: 4242,
            observedMode: "display",
            observedRect: baseRect,
            currentFrontPID: 5151,
            ownPID: 9999,
            currentWindowRect: CGRect(x: 300, y: 300, width: 500, height: 500)
        )
        let staleObservationGuardPassed = !sameWindow.stale
            && changedApp.stale
            && movedWindow.stale
            && !displayMode.stale

        let popupFiltered = ScreenObserver.selectPrimaryWindow(candidates: [
            (rect: CGRect(x: 0, y: 60, width: 1200, height: 310), title: ""),
            (rect: CGRect(x: 0, y: 25, width: 1920, height: 1055), title: "New Tab - Google Chrome")
        ])
        let normalZOrder = ScreenObserver.selectPrimaryWindow(candidates: [
            (rect: CGRect(x: 0, y: 25, width: 1400, height: 900), title: "Win A"),
            (rect: CGRect(x: 100, y: 50, width: 1400, height: 900), title: "Win B")
        ])
        let singleUntitled = ScreenObserver.selectPrimaryWindow(candidates: [
            (rect: CGRect(x: 100, y: 80, width: 1050, height: 700), title: "")
        ])
        let popupWindowRejectionPassed = (popupFiltered?.title == "New Tab - Google Chrome")
            && (normalZOrder?.title == "Win A")
            && (singleUntitled?.rect.width == 1050)

        let browserBridgeFilteringPassed = BrowserBridge.isRegularBrowserPolicy(.regular) == true
            && BrowserBridge.isRegularBrowserPolicy(.prohibited) == false
            && BrowserBridge.isRegularBrowserPolicy(.accessory) == false
            && BrowserBridge.isSupportedBrowser("Google Chrome") == true
            && BrowserBridge.isSupportedBrowser("Safari") == true
            && BrowserBridge.isSupportedBrowser("Finder") == false
            && BrowserBridge.isVideoWatchURL("https://www.youtube.com/watch?v=abc123") == true
            && BrowserBridge.isVideoWatchURL("https://youtu.be/abc123") == true
            && BrowserBridge.isVideoWatchURL("https://www.bilibili.com/video/BV1xx411c7mD") == true
            && BrowserBridge.isVideoWatchURL("https://www.youtube.com/@DonaldJTrumpforPresident") == false
            && BrowserBridge.isVideoWatchURL("https://www.youtube.com/results?search_query=test") == false
            && ScreenObserver.compactHref("https://www.youtube.com/watch?v=abc123&pp=xyz") == "/watch?v=abc123"
            && ScreenObserver.compactHref("https://www.youtube.com/@DonaldJTrumpforPresident") == "/@DonaldJTrumpforPresident"

        // Round 7: Dirty-Rect Incremental Vision OCR self-tests (synthetic CGImage, offline)
        func makeSolidTestImage(width: Int, height: Int, patch: CGRect? = nil) -> CGImage? {
            let cs = CGColorSpaceCreateDeviceRGB()
            guard let ctx = CGContext(
                data: nil,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width * 4,
                space: cs,
                bitmapInfo: CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue
            ) else { return nil }
            ctx.setFillColor(CGColor(red: 0.92, green: 0.92, blue: 0.92, alpha: 1.0))
            ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
            if let p = patch {
                ctx.setFillColor(CGColor(red: 0.05, green: 0.05, blue: 0.05, alpha: 1.0))
                let cgY = CGFloat(height) - p.maxY
                ctx.fill(CGRect(x: p.minX, y: cgY, width: p.width, height: p.height))
            }
            return ctx.makeImage()
        }
        var dirtyRectOCRPassed = false
        if let imgBase = makeSolidTestImage(width: 640, height: 360),
           let imgSmallPatch = makeSolidTestImage(width: 640, height: 360, patch: CGRect(x: 40, y: 40, width: 100, height: 60)),
           let imgBigPatch = makeSolidTestImage(width: 640, height: 360, patch: CGRect(x: 0, y: 0, width: 520, height: 300)),
           let gBase = ScreenObserver.computeOCRTileGrid(imgBase),
           let gBase2 = ScreenObserver.computeOCRTileGrid(imgBase),
           let gSmall = ScreenObserver.computeOCRTileGrid(imgSmallPatch),
           let gBig = ScreenObserver.computeOCRTileGrid(imgBigPatch) {
            let identicalOK = ScreenObserver.areTileGridsIdentical(gBase, gBase2)
                && ScreenObserver.computeDirtyRect(previous: gBase, current: gBase2) == nil
            let smallDirty = ScreenObserver.computeDirtyRect(previous: gBase, current: gSmall)
            let smallOK = smallDirty != nil
                && smallDirty!.contains(CGPoint(x: 90, y: 70))
                && (smallDirty!.width * smallDirty!.height) < (640.0 * 360.0 * 0.45)
            let bigOK = ScreenObserver.computeDirtyRect(previous: gBase, current: gBig) == nil
            let mapped = ScreenObserver.remapOCRBox(
                CGRect(x: 0.25, y: 0.25, width: 0.5, height: 0.5),
                cropRect: CGRect(x: 200, y: 100, width: 200, height: 100),
                fullSize: CGSize(width: 1000, height: 1000)
            )
            let remapOK = mapped.x == 300 && mapped.y == 150 && mapped.w == 100 && mapped.h == 50
            let merged = ScreenObserver.mergeDirtyOCRBlocks(
                cached: [
                    UIElement(id: 1, source: "ocr", role: "text", text: "old-inside", x: 300, y: 150, w: 40, h: 20),
                    UIElement(id: 2, source: "ocr", role: "text", text: "keep-outside", x: 800, y: 800, w: 40, h: 20)
                ],
                dirtyRect: CGRect(x: 200, y: 100, width: 200, height: 100),
                fullSize: CGSize(width: 1000, height: 1000),
                newBlocks: [
                    UIElement(id: 1, source: "ocr", role: "text", text: "new-inside", x: 310, y: 155, w: 40, h: 20)
                ]
            )
            let mergeOK = merged.count == 2
                && merged.contains(where: { $0.text == "keep-outside" })
                && merged.contains(where: { $0.text == "new-inside" })
                && !merged.contains(where: { $0.text == "old-inside" })
            dirtyRectOCRPassed = identicalOK && smallOK && bigOK && remapOK && mergeOK
        }

        // Round 7 fix: full-buffer frameHash detects a single-pixel change missed by 32x18 tile sampling
        func makeSinglePixelChangedImage(width: Int, height: Int, flipX: Int, flipY: Int) -> CGImage? {
            let cs = CGColorSpaceCreateDeviceRGB()
            guard let ctx = CGContext(
                data: nil,
                width: width,
                height: height,
                bitsPerComponent: 8,
                bytesPerRow: width * 4,
                space: cs,
                bitmapInfo: CGBitmapInfo.byteOrder32Little.rawValue | CGImageAlphaInfo.premultipliedFirst.rawValue
            ) else { return nil }
            ctx.setFillColor(CGColor(red: 0.92, green: 0.92, blue: 0.92, alpha: 1.0))
            ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
            ctx.setFillColor(CGColor(red: 0.0, green: 0.0, blue: 0.0, alpha: 1.0))
            ctx.fill(CGRect(x: flipX, y: flipY, width: 1, height: 1))
            return ctx.makeImage()
        }
        var frameHashPassed = false
        if let imgA = makeSolidTestImage(width: 640, height: 360),
           let imgA2 = makeSolidTestImage(width: 640, height: 360),
           let imgOnePx = makeSinglePixelChangedImage(width: 640, height: 360, flipX: 0, flipY: 0),
           let gA = ScreenObserver.computeOCRTileGrid(imgA),
           let gOnePx = ScreenObserver.computeOCRTileGrid(imgOnePx) {
            let hA = ScreenObserver.frameHash(imgA)
            let hA2 = ScreenObserver.frameHash(imgA2)
            let hOnePx = ScreenObserver.frameHash(imgOnePx)
            // Confirm why frameHash is required: tile grid sampling treats a 1px change as identical.
            frameHashPassed = (hA == hA2)
                && (hA != hOnePx)
                && ScreenObserver.areTileGridsIdentical(gA, gOnePx)
        }

        let preindexGatePassed =
            ScreenObserver.shouldPreindex(isStreaming: true, isPreindexing: false, suppressed: false, activeActions: 0, lastTs: 0, now: 1.0, activatedPID: 200, ownPID: 100) == true
            && ScreenObserver.shouldPreindex(isStreaming: true, isPreindexing: false, suppressed: false, activeActions: 0, lastTs: 0, now: 1.0, activatedPID: 100, ownPID: 100) == false
            && ScreenObserver.shouldPreindex(isStreaming: true, isPreindexing: false, suppressed: true, activeActions: 0, lastTs: 0, now: 1.0, activatedPID: 200, ownPID: 100) == false
            && ScreenObserver.shouldPreindex(isStreaming: true, isPreindexing: false, suppressed: false, activeActions: 1, lastTs: 0, now: 1.0, activatedPID: 200, ownPID: 100) == false
            && ScreenObserver.shouldPreindex(isStreaming: true, isPreindexing: false, suppressed: false, activeActions: 0, lastTs: 0.8, now: 1.0, activatedPID: 200, ownPID: 100) == false
            && ScreenObserver.shouldPreindex(isStreaming: false, isPreindexing: false, suppressed: false, activeActions: 0, lastTs: 0, now: 1.0, activatedPID: 200, ownPID: 100) == false

        // FlashCUA isolated engine RIL parser & validation self-test
        var rilReader = FlashRilReader()
        var rilSteps: [FlashRilStep] = []
        for chunk in ["«click!511,41", "3>type!\"你好\\u00abX\\u00bb", "\">done!\"ok\"»"] {
            rilSteps.append(contentsOf: rilReader.feed(Substring(chunk)))
        }
        let endingOK = FlashRilReader.parseEnding("«done!\"完成\"»")?.summary == "完成"
            && FlashRilReader.parseEnding("«fail!\"err\"»")?.failed == true
        let validationOK = FlashHands.problem(.event("click", ["10", "20"], [])) == nil
            && FlashHands.problem(.event("click", ["bad", "20"], [])) != nil
            && FlashHands.problem(.event("bogus", [], [])) != nil
        let flashcuaRilSelfTestPassed = rilSteps == [
            .event("click", ["511", "413"], []),
            .text("你好«X»"),
            .event("done", ["ok"], [])
        ] && endingOK && validationOK

        let report: [String: Any] = [
            "permissions": [
                "microphone": micOK,
                "screenCapture": screenOK,
                "accessibility": axOK
            ],
            "asrBackend": "vokie-realtime-quic-opus",
            "speechTranscriberAvailable": speechInfo.available,
            "speechLocale": speechInfo.localeID,
            "speechAssetStatus": speechInfo.assetStatus,
            "vokieOpusAvailable": speechInfo.opusAvailable,
            "vokieAuthSource": speechInfo.authSource,
            "vokieModel": speechInfo.model,
            "vokieQuicEndpoint": speechInfo.quicEndpoint,
            "vokieWssEndpoint": speechInfo.wssEndpoint,
            "vokieTransportPolicy": speechInfo.transportPolicy,
            "vokieAsrProtocolPassed": vokieAsrOK,
            "mainDisplayBounds": [
                "width": Int(bounds.width),
                "height": Int(bounds.height)
            ],
            "installedAppsSample": Array(ScreenObserver.shared.installedApps.prefix(15)),
            "syntheticSoMPassed": somTest.passed,
            "windowCoordMappingPassed": somTest.windowCoordPassed,
            "viewportQuotaPassed": viewportQuotaPassed,
            "ocr_isolation_passed": ocrIsolationPassed,
            "containerLabelAggregationPassed": containerLabelAggregationPassed,
            "multiChannelDownmixPassed": multiChOK,
            "audioDeviceEnumerationPassed": audioDeviceEnumOK,
            "audioEngineBootPassed": audioBootOK,
            "micSwitchPipelinePassed": switchOK,
            "trueStopStartPassed": trueStopOK,
            "speechContextCatalogPassed": speechContextCatalogPassed,
            "appBundleResolutionPassed": appBundleResolutionPassed,
            "secureFieldRedactionPassed": secureFieldRedactionPassed,
            "staleObservationGuardPassed": staleObservationGuardPassed,
            "popupWindowRejectionPassed": popupWindowRejectionPassed,
            "browserBridgeFilteringPassed": browserBridgeFilteringPassed,
            "localDuplexStackPassed": localDuplexOK,
            "benignAudioGuardPassed": benignAudioGuardOK,
            "dirtyRectOCRPassed": dirtyRectOCRPassed,
            "frameHashPassed": frameHashPassed,
            "preindexGatePassed": preindexGatePassed,
            "flashcuaRilSelfTestPassed": flashcuaRilSelfTestPassed,
            "audioInputDevicesCount": inputDevices.count,
            "audioOutputDevicesCount": outputDevices.count,
            "somDebugImagePath": somTest.somImagePath,
            "syntheticElements": somTest.elements.map {
                ["id": $0.id, "source": $0.source, "role": $0.role, "text": $0.text, "x": $0.x, "y": $0.y]
            }
        ]

        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]),
           let jsonStr = String(data: data, encoding: .utf8) {
            print(jsonStr)
        }
        exitCode = (
            speechInfo.available
            && vokieAsrOK
            && somTest.passed
            && somTest.windowCoordPassed
            && viewportQuotaPassed
            && ocrIsolationPassed
            && containerLabelAggregationPassed
            && multiChOK
            && audioDeviceEnumOK
            && audioBootOK
            && switchOK
            && trueStopOK
            && speechContextCatalogPassed
            && appBundleResolutionPassed
            && secureFieldRedactionPassed
            && staleObservationGuardPassed
            && popupWindowRejectionPassed
            && browserBridgeFilteringPassed
            && localDuplexOK
            && benignAudioGuardOK
            && dirtyRectOCRPassed
            && frameHashPassed
            && preindexGatePassed
            && flashcuaRilSelfTestPassed
        ) ? 0 : 1
        sem.signal()
    }

    sem.wait()
    exit(exitCode)
}

private struct DumpObsReport: Encodable {
    let frontmost_app: String
    let window_title: String
    let active_url: String
    let capture_mode: String
    let observe_ms: Int
    let ax_visited: Int
    let ax_timed_out: Bool
    let ax_elapsed_ms: Int
    let ui_elements_count: Int
    let ocr_elements_count: Int
    let som_debug_path: String
    let ui_elements: [UIElement]
    let ocr_elements: [UIElement]
}

func runDumpObs() -> Never {
    let sem = DispatchSemaphore(value: 0)
    var exitCode: Int32 = 1

    Task {
        let startTs = CFAbsoluteTimeGetCurrent()
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes]
        do {
            let obs = try await ScreenObserver.shared.captureAndObserve()
            let observeMs = max(0, Int(((CFAbsoluteTimeGetCurrent() - startTs) * 1000.0).rounded()))
            let axDiag = ScreenObserver.shared.lastAXDiagnostics
            let report = DumpObsReport(
                frontmost_app: obs.frontmost_app,
                window_title: obs.window_title,
                active_url: obs.active_url,
                capture_mode: obs.capture_mode,
                observe_ms: observeMs,
                ax_visited: axDiag.visited,
                ax_timed_out: axDiag.timedOut,
                ax_elapsed_ms: axDiag.elapsedMs,
                ui_elements_count: obs.ui_elements.count,
                ocr_elements_count: obs.ocr_elements.count,
                som_debug_path: "/tmp/skydive_som_debug.jpg",
                ui_elements: obs.ui_elements,
                ocr_elements: obs.ocr_elements
            )
            let data = try encoder.encode(report)
            if let jsonStr = String(data: data, encoding: .utf8) {
                print(jsonStr)
            }
            exitCode = 0
        } catch {
            let errPayload: [String: String] = ["error": error.localizedDescription]
            if let data = try? encoder.encode(errPayload),
               let jsonStr = String(data: data, encoding: .utf8) {
                print(jsonStr)
            } else {
                fputs("dump-obs failed: \(error.localizedDescription)\n", stderr)
            }
            exitCode = 1
        }
        sem.signal()
    }

    sem.wait()
    exit(exitCode)
}

func runVokieLiveSmokeTest(wavPath: String) -> Never {
    let sem = DispatchSemaphore(value: 0)
    var exitCode: Int32 = 1

    Task {
        let config = VokieAsrConfigResolver.resolve()
        let hotwords = VokieContinuousAsrManager.serializeHotwords(
            SpeechContextCatalog.contextualStrings(),
            limit: config.hotwordLimit
        )
        guard let rawWav = try? Data(contentsOf: URL(fileURLWithPath: wavPath)),
              rawWav.count > 44 else {
            fputs("Failed to read WAV file at \(wavPath)\n", stderr)
            sem.signal()
            return
        }
        // Locate 'data' subchunk in RIFF WAV
        var pcmOffset = 44
        if rawWav.count > 12 {
            var idx = 12
            while idx + 8 <= rawWav.count {
                let chunkID = String(data: rawWav[idx..<(idx + 4)], encoding: .ascii) ?? ""
                let size = Int(UInt32(littleEndian: rawWav[(idx + 4)..<(idx + 8)].withUnsafeBytes { $0.load(as: UInt32.self) }))
                if chunkID == "data" {
                    pcmOffset = idx + 8
                    break
                }
                idx += 8 + size + (size % 2)
            }
        }
        let pcmData = Data(rawWav.dropFirst(min(pcmOffset, rawWav.count)))

        final class SmokeCollector: @unchecked Sendable {
            let lock = NSLock()
            var slicer = VokieUtteranceSlicer()
            var transport: String = "unknown"
            var partials: [String] = []
            var latestText: String = ""
            var gotFinal: Bool = false
            var errorText: String? = nil
        }
        let collector = SmokeCollector()
        let session = VokieRealtimeSession(config: config, hotwords: hotwords)
        session.onEvent = { evt in
            collector.lock.lock()
            defer { collector.lock.unlock() }
            switch evt {
            case .ready(let kind):
                collector.transport = kind.rawValue
            case .partial(let id, let text):
                if let res = collector.slicer.applyPartial(id: id, text: text) {
                    collector.partials.append(res.text)
                    collector.latestText = res.text
                }
            case .final(let seg):
                if let res = collector.slicer.applyFinal(seg) {
                    collector.latestText = res.text
                    collector.gotFinal = true
                }
            case .serverError(let err):
                collector.errorText = err
            case .transportClosed(let reason):
                if collector.errorText == nil, collector.latestText.isEmpty {
                    collector.errorText = reason
                }
            }
        }

        do {
            try await session.connect()
            // Wait up to 1.5s for server ready
            for _ in 0..<30 {
                if collector.lock.withLock({ collector.transport != "unknown" || collector.errorText != nil }) {
                    break
                }
                try? await Task.sleep(nanoseconds: 50_000_000)
            }
            var offset = 0
            let step = 640  // 20 ms @ 16 kHz Int16
            while offset < pcmData.count {
                let end = min(offset + step, pcmData.count)
                session.send(pcm: Data(pcmData[offset..<end]))
                offset = end
                try? await Task.sleep(nanoseconds: 12_000_000)
            }
            // Send 1.2s trailing silence so streaming endpointing commits final segment
            let silence = Data(count: step)
            for _ in 0..<60 {
                session.send(pcm: silence)
                session.flushPendingAudio()
                if collector.lock.withLock({ collector.gotFinal }) {
                    break
                }
                try? await Task.sleep(nanoseconds: 20_000_000)
            }
            // Brief settle window
            for _ in 0..<25 {
                if collector.lock.withLock({ collector.gotFinal || collector.errorText != nil }) {
                    break
                }
                try? await Task.sleep(nanoseconds: 40_000_000)
            }
            session.cancel()

            let report: [String: Any] = collector.lock.withLock {
                [
                    "ok": !collector.latestText.isEmpty && collector.errorText == nil,
                    "authSource": config.authSourceDescription,
                    "model": config.model,
                    "transport": collector.transport,
                    "audioFormat": session.activeAudioFormat.rawValue,
                    "gotFinal": collector.gotFinal,
                    "partialsCount": collector.partials.count,
                    "transcript": collector.latestText,
                    "error": collector.errorText ?? NSNull()
                ]
            }
            if let data = try? JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]),
               let str = String(data: data, encoding: .utf8) {
                print(str)
            }
            exitCode = ((report["ok"] as? Bool) == true) ? 0 : 1
        } catch {
            session.cancel()
            let errReport: [String: Any] = [
                "ok": false,
                "authSource": config.authSourceDescription,
                "error": error.localizedDescription
            ]
            if let data = try? JSONSerialization.data(withJSONObject: errReport, options: [.prettyPrinted, .sortedKeys]),
               let str = String(data: data, encoding: .utf8) {
                print(str)
            }
            exitCode = 1
        }
        sem.signal()
    }

    sem.wait()
    exit(exitCode)
}

let args = CommandLine.arguments
if args.contains("--self-test") {
    runSelfTest()
}
if args.contains("--dump-obs") {
    runDumpObs()
}
if let liveIdx = args.firstIndex(of: "--verify-vokie-live"), liveIdx + 1 < args.count {
    runVokieLiveSmokeTest(wavPath: args[liveIdx + 1])
}

let wsEndpoint = ProcessInfo.processInfo.environment["SKYDIVE_ORCHESTRATOR_WS"] ?? "ws://127.0.0.1:18762/host"
guard let url = URL(string: wsEndpoint) else {
    fputs("Invalid WS URL: \(wsEndpoint)\n", stderr)
    exit(1)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let controller = HostAppController(wsURL: url)
app.delegate = controller
app.run()
