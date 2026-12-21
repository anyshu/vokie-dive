import AppKit
import AVFoundation
import CoreGraphics
import Foundation

struct ObservationEnvelope: Codable {
    let type: String
    let request_id: String
    let screenshot_path: String
    let raw_screenshot_path: String
    let screenshot_b64: String
    let roi_b64: String
    let active_tiles: Int
    let stream_active: Bool
    let frame_age_ms: Int
    let capture_mode: String
    let capture_rect: [Int]
    let frontmost_app: String
    let window_title: String
    let screen_width: Int
    let screen_height: Int
    let installed_apps: [String]
    let ui_elements: [UIElement]
    let ocr_elements: [UIElement]
    let observation_epoch: UInt64
    let frontmost_pid: Int32
    let active_url: String
    let frame_diff_score: Double
    let display_id: UInt32

    init(requestID: String, obs: ObservationResult) {
        self.type = "observe_response"
        self.request_id = requestID
        self.screenshot_path = obs.screenshot_path
        self.raw_screenshot_path = obs.raw_screenshot_path
        self.screenshot_b64 = obs.screenshot_b64
        self.roi_b64 = obs.roi_b64
        self.active_tiles = obs.active_tiles
        self.stream_active = obs.stream_active
        self.frame_age_ms = obs.frame_age_ms
        self.capture_mode = obs.capture_mode
        self.capture_rect = obs.capture_rect
        self.frontmost_app = obs.frontmost_app
        self.window_title = obs.window_title
        self.screen_width = obs.screen_width
        self.screen_height = obs.screen_height
        self.installed_apps = obs.installed_apps
        self.ui_elements = obs.ui_elements
        self.ocr_elements = obs.ocr_elements
        self.observation_epoch = obs.observation_epoch
        self.frontmost_pid = obs.frontmost_pid
        self.active_url = obs.active_url
        self.frame_diff_score = obs.frame_diff_score
        self.display_id = obs.display_id
    }
}

final class HostAppController: NSObject, NSApplicationDelegate {
    private let wsURL: URL
    private let speechEngine = SpeechEngine()
    private var webSocketTask: URLSessionWebSocketTask?
    private let urlSession = URLSession(configuration: .default)
    private var isConnected = false
    private var reconnectScheduled = false
    private let aiRunningLock = NSLock()
    private var aiRunningSnapshot = false
    private var suppressLocalInstantFromSession = false
    private var currentSoftHoldMs = 250
    private var lastSpeechOnsetMs: Int64 = 0

    init(wsURL: URL) {
        self.wsURL = wsURL
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Task { @MainActor in
            OverlayHUD.shared.show()
            setupHUDCallbacks()
            await refreshPermissionsAndStartSpeech()
            connectWebSocket()
        }
    }

    @MainActor
    private func setupHUDCallbacks() {
        OverlayHUD.shared.onEmergencyStop = { [weak self] in
            ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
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
            } else {
                self?.sendJSON(["type": "set_listening", "paused": false])
                Task { [weak self] in
                    guard let self = self else { return }
                    do {
                        try await self.speechEngine.start()
                    } catch {
                        await MainActor.run {
                            OverlayHUD.shared.applyStoppedUI(true)
                            OverlayHUD.shared.updateConnectionStatus("Vokie Dive · 启动失败: \(error.localizedDescription)")
                        }
                    }
                }
            }
        }
        OverlayHUD.shared.onPhysicalMouseTakeover = { [weak self] in
            ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
            self?.sendJSON([
                "type": "human_yield_start",
                "reason": "mouse_move",
                "human_cursor_xy": [500, 500],
                "frontmost_pid": NSWorkspace.shared.frontmostApplication?.processIdentifier ?? -1
            ])
            OverlayHUD.shared.hideCursorPill()
            OverlayHUD.shared.updateConnectionStatus("Vokie Dive · ✋ 已软让权")
            OverlayHUD.shared.playFeedbackSound("yielded")
        }
        OverlayHUD.shared.onHumanYield = { [weak self] reason, xy, frontPID in
            if reason != "user_typing_hud" {
                ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
                OverlayHUD.shared.hideCursorPill()
                OverlayHUD.shared.updateSessionState(mode: "yielded", badge: "✋ 已让权", activeApp: "", docTitle: "", speedProfile: nil)
                OverlayHUD.shared.playFeedbackSound("yielded")
            }
            self?.sendJSON([
                "type": "human_yield_start",
                "reason": reason,
                "human_cursor_xy": xy,
                "frontmost_pid": frontPID
            ])
        }
        OverlayHUD.shared.onSubmitUserTextTurn = { [weak self] text, mode, returnPID in
            self?.sendJSON([
                "type": "user_text_turn",
                "text": text,
                "mode": mode,
                "return_focus_pid": returnPID
            ])
        }
        OverlayHUD.shared.onSelectSpeedProfile = { [weak self] profile in
            ActionExecutor.shared.setSpeedProfile(profile)
            self?.sendJSON(["type": "set_mode", "speed_profile": profile])
        }
        OverlayHUD.shared.onExitWritingMode = { [weak self] in
            self?.sendJSON(["type": "set_mode", "session_mode": "command"])
        }
        OverlayHUD.shared.onResetMemory = { [weak self] in
            self?.sendJSON(["type": "reset_memory"])
        }
        OverlayHUD.shared.onTTSSpeakingState = { [weak self] active, text, startedAt in
            self?.sendJSON([
                "type": "desktop.event",
                "kind": "tts_speaking_state",
                "active": active,
                "tts_text": text,
                "started_at": startedAt
            ])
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
            self?.sendJSON(["type": "manual_instruction", "text": text])
        }
        OverlayHUD.shared.onToggleCursorless = { [weak self] enabled in
            self?.sendJSON(["type": "set_mode", "cursorless": enabled])
        }
        OverlayHUD.shared.onToggleDryRun = { [weak self] enabled in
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
            await ScreenObserver.shared.startLiveStream()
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
            Task {
                await ScreenObserver.shared.startLiveStream()
            }
        }

        ScreenObserver.shared.onOSFocusContextChanged = { [weak self] ctx in
            self?.sendEncodable(type: "context.os_state", payload: ctx)
        }
        ScreenObserver.shared.onDesktopEvent = { [weak self] eventDict in
            self?.sendJSON(eventDict)
        }
        ScreenObserver.shared.startFocusContextMonitor()

        speechEngine.onTranscript = { [weak self] text, isFinal in
            guard let self else { return }
            let mode = self.speechEngine.currentVoiceEngineMode
            Task { @MainActor in
                OverlayHUD.shared.updateTranscript(text)
            }
            let onset = self.aiRunningLock.withLock { self.lastSpeechOnsetMs }
            self.sendJSON([
                "type": "asr",
                "text": text,
                "is_final": isFinal,
                "engine": mode.rawValue,
                "endpoint_final": isFinal && mode == .localDuplex,
                "vad_onset_ms": onset
            ])
        }

        speechEngine.onLocalVAD = { [weak self] prob, inSpeech in
            if inSpeech {
                let holdMs = self?.aiRunningLock.withLock { self?.currentSoftHoldMs ?? 250 } ?? 250
                ActionExecutor.shared.setSoftHold(active: true, maxHoldMs: holdMs)
                let nowMs = Int64(Date().timeIntervalSince1970 * 1000.0)
                self?.aiRunningLock.withLock {
                    if self?.lastSpeechOnsetMs == 0 {
                        self?.lastSpeechOnsetMs = nowMs
                    }
                }
            } else {
                ActionExecutor.shared.setSoftHold(active: false)
                self?.aiRunningLock.withLock {
                    self?.lastSpeechOnsetMs = 0
                }
            }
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
            return self.aiRunningSnapshot || self.suppressLocalInstantFromSession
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

        if ProcessInfo.processInfo.environment["SKYDIVE_MUTE_ON_BOOT"] == "1" {
            speechEngine.setMuted(true)
            await MainActor.run {
                OverlayHUD.shared.updateVAD(speechProb: 0.0, inSpeech: false)
            }
        }
        if micOK {
            do {
                try await speechEngine.start()
                if ProcessInfo.processInfo.environment["SKYDIVE_MUTE_ON_BOOT"] == "1" {
                    speechEngine.setMuted(true)
                }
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
        sendJSON([
            "type": "hello",
            "installed_apps": ScreenObserver.shared.installedApps,
            "capabilities": [
                "os_focus_context",
                "anchor_write",
                "soft_yield",
                "desktop_events",
                "browser_control",
                "scroll_until",
                "voice_engine_switch"
            ],
            "voice_engine": speechEngine.currentVoiceEngineMode.rawValue
        ])
        let initialFocus = ScreenObserver.shared.probeFocusedElementContext(includeHumanCursor: true)
        sendEncodable(type: "context.os_state", payload: initialFocus)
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

        case "session.state":
            let mode = json["mode"] as? String ?? "command"
            let badge = json["badge"] as? String ?? ""
            let activeApp = json["active_app"] as? String ?? ""
            let docTitle = json["doc_title"] as? String ?? ""
            let speedProfile = json["speed_profile"] as? String
            let suppressInstant = json["suppress_local_instant"] as? Bool ?? (mode == "co_writing" || mode == "dictation" || mode == "guide")
            let holdMs = json["soft_hold_ms"] as? Int ?? 250
            aiRunningLock.lock()
            suppressLocalInstantFromSession = suppressInstant
            currentSoftHoldMs = max(50, min(1500, holdMs))
            aiRunningLock.unlock()
            Task { @MainActor in
                OverlayHUD.shared.updateSessionState(
                    mode: mode,
                    badge: badge,
                    activeApp: activeApp,
                    docTitle: docTitle,
                    speedProfile: speedProfile
                )
            }

        case "rollback_speculative":
            let reqId = json["request_id"] as? String ?? ""
            let txID = json["tx_id"] as? String ?? ""
            Task {
                let res = await ActionExecutor.shared.rollbackSpeculative(txID: txID)
                self.sendJSON([
                    "type": "rpc_response",
                    "request_id": reqId,
                    "result": res
                ])
            }

        case "probe_selection":
            let reqId = json["request_id"] as? String ?? ""
            Task {
                let sel = await ActionExecutor.shared.probeSelectionViaCopyIfEmpty()
                self.sendJSON([
                    "type": "rpc_response",
                    "request_id": reqId,
                    "result": ["selected_text": sel]
                ])
            }

        case "hud_state":
            let speechProb = json["speech_prob"] as? Double ?? 0.0
            let inSpeech = json["in_speech"] as? Bool ?? false
            let running = json["running_task"] as? String
            aiRunningLock.lock()
            aiRunningSnapshot = (running != nil && !running!.isEmpty)
            aiRunningLock.unlock()
            let stepText = json["step_text"] as? String
            let queuedCount = json["queued_count"] as? Int ?? 0
            let queuedPreview = json["queued_preview"] as? [String] ?? []
            let vpEnrolled = json["voiceprint_enrolled"] as? Bool ?? false
            let vpArmed = json["voiceprint_armed"] as? Bool ?? false
            let pendingConfirm = json["pending_confirmation"] as? String
            let sessionMode = json["session_mode"] as? String
            let sessionBadge = json["session_badge"] as? String
            let speedProfile = json["speed_profile"] as? String
            ScreenObserver.shared.setPreindexSuppressed(
                (running != nil && !running!.isEmpty) || (pendingConfirm != nil && !pendingConfirm!.isEmpty)
            )
            let cursorless = json["cursorless"] as? Bool ?? false
            let dryRun = json["dry_run"] as? Bool ?? false
            let continuousExecution = json["continuous_execution"] as? Bool ?? true
            let voiceEngineRaw = json["voice_engine"] as? String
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
                if let sm = sessionMode {
                    OverlayHUD.shared.updateSessionState(
                        mode: sm,
                        badge: sessionBadge ?? "",
                        activeApp: "",
                        docTitle: "",
                        speedProfile: speedProfile
                    )
                } else if let sp = speedProfile {
                    OverlayHUD.shared.updateSpeedProfile(sp)
                }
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
            let somModeOverride = json["som_mode"] as? String
            let regionUnionPopup = (json["region_union_popup"] as? Bool) ?? false
            var roiTuple: (x: Double, y: Double)? = nil
            if let roiArr = json["roi_focus"] as? [Any], roiArr.count >= 2,
               let rx = (roiArr[0] as? NSNumber)?.doubleValue,
               let ry = (roiArr[1] as? NSNumber)?.doubleValue {
                roiTuple = (rx, ry)
            }
            let capturedRoi = roiTuple
            var lastActionTuple: (x: Double, y: Double)? = nil
            if let lastArr = json["last_action_xy"] as? [Any], lastArr.count >= 2,
               let lx = (lastArr[0] as? NSNumber)?.doubleValue,
               let ly = (lastArr[1] as? NSNumber)?.doubleValue {
                lastActionTuple = (lx, ly)
            }
            let capturedLastAction = lastActionTuple
            Task {
                await ScreenObserver.shared.awaitPendingPreindex()
                do {
                    let obs = try await ScreenObserver.shared.captureAndObserve(
                        roiFocus: capturedRoi,
                        somModeOverride: somModeOverride,
                        regionUnionPopup: regionUnionPopup,
                        lastActionXY: capturedLastAction
                    )
                    // Single-pass Codable serialization (eliminates double JSON round-trip)
                    let envelope = ObservationEnvelope(requestID: reqId, obs: obs)
                    let encoded = try JSONEncoder().encode(envelope)
                    if let str = String(data: encoded, encoding: .utf8) {
                        self.sendRawText(str)
                    }
                } catch {
                    self.sendJSON([
                        "type": "observe_response",
                        "request_id": reqId,
                        "error": error.localizedDescription,
                        "frontmost_app": ScreenObserver.shared.resolveEffectiveTargetApp().name,
                        "window_title": "",
                        "installed_apps": ScreenObserver.shared.installedApps,
                        "ui_elements": [],
                        "ocr_elements": []
                    ])
                }
            }

        case "execute_action":
            let reqId = json["request_id"] as? String ?? ""
            let epochVal = json["epoch"]
            var actionObj = json["action"] as? [String: Any] ?? [:]
            if let txID = json["tx_id"] as? String, !txID.isEmpty, actionObj["tx_id"] == nil {
                actionObj["tx_id"] = txID
            }
            Task {
                var res = await ActionExecutor.shared.execute(actionObj)
                res["active_tiles"] = ScreenObserver.shared.latestActiveTiles
                res["frontmost_app"] = ScreenObserver.shared.resolveEffectiveTargetApp().name
                var reply: [String: Any] = [
                    "type": "execute_result",
                    "request_id": reqId,
                    "result": res
                ]
                if let ep = epochVal {
                    reply["epoch"] = ep
                }
                self.sendJSON(reply)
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

    private func sendRawText(_ str: String) {
        guard isConnected, let task = webSocketTask else { return }
        task.send(.string(str)) { _ in }
    }

    private func sendEncodable<T: Encodable>(type: String, payload: T) {
        guard isConnected, let task = webSocketTask,
              let bodyData = try? JSONEncoder().encode(payload),
              let bodyStr = String(data: bodyData, encoding: .utf8) else {
            return
        }
        let msg = "{\"type\":\"\(type)\",\"data\":\(bodyStr)}"
        task.send(.string(msg)) { _ in }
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

        // v3.0 Self-Test 1: OSFocusContext editability, single-line guard & secure classification
        let clsSearch = ScreenObserver.classifyFocusEditability(
            role: "AXTextField", subrole: "AXSearchField", hasAXEditable: true, hasSelectedTextRange: true, hasInsertionLineNumber: false, isSecure: false
        )
        let clsMulti = ScreenObserver.classifyFocusEditability(
            role: "AXTextArea", subrole: "", hasAXEditable: true, hasSelectedTextRange: true, hasInsertionLineNumber: true, isSecure: false
        )
        let clsSec = ScreenObserver.classifyFocusEditability(
            role: "AXTextField", subrole: "AXSecureTextField", hasAXEditable: true, hasSelectedTextRange: true, hasInsertionLineNumber: false, isSecure: true
        )
        let focusCtx = ScreenObserver.shared.probeFocusedElementContext(includeHumanCursor: false)
        let osFocusContextPassed = clsSearch.isEditable && clsSearch.isSingleLine
            && clsMulti.isEditable && !clsMulti.isSingleLine
            && clsSec.isEditable && clsSec.isSingleLine
            && (!focusCtx.is_secure || (focusCtx.selected_text.isEmpty && focusCtx.prefix_context.isEmpty && focusCtx.suffix_context.isEmpty))

        // v3.0 Self-Test 2: Anchor suffix matching, smart punctuation normalization & multiline Cmd+A ban
        let exactSuffix = ActionExecutor.matchAnchorSuffix(livePrefix: "今年我是第一次负责跨端产品项目。", expectedOld: "跨端产品项目。")
        let smartSuffix = ActionExecutor.matchAnchorSuffix(livePrefix: "他说“你好”…", expectedOld: "“你好”...")
        let movedMismatch = ActionExecutor.matchAnchorSuffix(livePrefix: "用户在三分钟后点击了别处", expectedOld: "跨端产品项目")
        let anchorMutationPassed = (exactSuffix == "跨端产品项目。")
            && (smartSuffix != nil)
            && (movedMismatch == nil)
            && !ActionExecutor.shouldAllowCmdA(writeMode: "append", isSingleLine: true, targetIsSecure: false)
            && !ActionExecutor.shouldAllowCmdA(writeMode: "replace_field", isSingleLine: false, targetIsSecure: false)
            && ActionExecutor.shouldAllowCmdA(writeMode: "replace_field", isSingleLine: true, targetIsSecure: false)

        // v3.0 Self-Test 3: PasteboardVault multi-type snapshot & transient markers
        let sampleItem = NSPasteboardItem()
        sampleItem.setData(Data("hello-rtf".utf8), forType: .rtf)
        sampleItem.setData(Data([0x89, 0x50, 0x4E, 0x47]), forType: .png)
        sampleItem.setString("fallback-text", forType: .string)
        let (snapItems, snapBytes) = PasteboardVault.snapshotItems(from: [sampleItem])
        let (cappedItems, cappedBytes) = PasteboardVault.snapshotItems(from: [sampleItem], maxBytes: 4)
        let pasteboardVaultPassed = snapItems.count == 1
            && snapItems[0].entries.count == 3
            && snapBytes > 0
            && cappedItems.count <= 1
            && cappedBytes <= 4
            && PasteboardVault.transientType.rawValue == "org.nspasteboard.TransientType"
            && PasteboardVault.autoGeneratedType.rawValue == "org.nspasteboard.AutoGeneratedType"
            && PasteboardVault.concealedType.rawValue == "org.nspasteboard.ConcealedType"

        // v3.0 Self-Test 4: Multi-display coordinate helpers & popup union crop + frame diff
        let winR = CGRect(x: 100, y: 100, width: 800, height: 600)
        let popR = CGRect(x: 820, y: 120, width: 240, height: 300)
        let dispR = CGRect(x: 0, y: 0, width: 1440, height: 900)
        let unioned = ScreenObserver.unionWindowAndPopupRect(windowRect: winR, popupRect: popR, displayBounds: dispR)
        let diffZero = ScreenObserver.frameDiffScore(prev: [10, 20, 30], curr: [10, 20, 30])
        let diffNonZero = ScreenObserver.frameDiffScore(prev: [0, 0, 0], curr: [255, 255, 255])
        let multiDisplayAndPopupPassed = unioned.width == 960
            && unioned.height == 600
            && diffZero == 0.0
            && diffNonZero == 1.0
            && ScreenObserver.displayIDContaining(rect: winR) != 0

        // v3.0 Self-Test 5: Human takeover trusts only aiEventTag (no 0.06s dead zone)
        let softYieldAndOptionDPassed = OverlayHUD.shouldIgnoreEventForTakeover(eventTag: OverlayHUD.aiEventTag) == true
            && OverlayHUD.shouldIgnoreEventForTakeover(eventTag: 0) == false
            && OverlayHUD.shouldIgnoreEventForTakeover(eventTag: 12345) == false

        // v3.0 Self-Test 6: Secure field forces typeUnicodeDirect even for >20-char passwords
        let longPassword = "Str0ng!LongPassword#2027WithMoreThan20Chars"
        let secureFieldPostHealPassed =
            ActionExecutor.shouldUseUnicodeDirect(text: longPassword, targetIsSecure: true, typeMode: "paste") == true
            && ActionExecutor.shouldUseUnicodeDirect(text: longPassword, targetIsSecure: false, typeMode: "auto") == false
            && ActionExecutor.shouldUseUnicodeDirect(text: "abc", targetIsSecure: false, typeMode: "auto") == true

        // v3.2 Self-Test 30: UTF-16 splice (ASCII + CJK + Emoji) & effective target app resolution
        let sampleUTF16 = "Hello你好👋世界!"
        let spliceInsert = ActionExecutor.spliceUTF16Text(full: sampleUTF16, location: 9, length: 0, replacement: "🚀")
        let spliceReplace = ActionExecutor.spliceUTF16Text(full: sampleUTF16, location: 7, length: 2, replacement: "🎉AB")
        let spliceDelete = ActionExecutor.spliceUTF16Text(full: sampleUTF16, location: 5, length: 2, replacement: "")
        let spliceClamp = ActionExecutor.spliceUTF16Text(full: sampleUTF16, location: 999, length: 10, replacement: "X")
        let effTarget = ScreenObserver.shared.resolveEffectiveTargetApp()
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let punctCase1 = ActionExecutor.normalizeReplacementPunctuation(
            oldSpan: "负责一个完整的桌面语音智能体项目",
            afterSpan: "，感觉收获特别大。",
            replacement: "主导了一个完整的桌面语音智能体项目。"
        ) == "主导了一个完整的桌面语音智能体项目"
        let punctCase2 = ActionExecutor.normalizeReplacementPunctuation(
            oldSpan: "第一句。",
            afterSpan: "。下一句",
            replacement: "修订第一句。"
        ) == "修订第一句"
        let punctCase3 = ActionExecutor.normalizeReplacementPunctuation(
            oldSpan: "一段完整的句子。",
            afterSpan: "\n下一段",
            replacement: "改写后的句子。"
        ) == "改写后的句子。"
        let punctCase4 = ActionExecutor.normalizeReplacementPunctuation(
            oldSpan: "一个词",
            afterSpan: "的说明",
            replacement: "更好的词。"
        ) == "更好的词。"
        let bidiSanitized = ScreenObserver.sanitizeAXLabel(
            role: "AXStaticText",
            subrole: nil,
            title: nil,
            desc: nil,
            placeholder: nil,
            value: "\u{200E}100\u{200E}-\u{200E}2"
        ).label == "100-2"
        let axStaticRetained = ScreenObserver.shared.mergeSeparatedElements(
            ax: [
                UIElement(id: 0, source: "ax", role: "button", text: "7", x: 150, y: 500, w: 200, h: 120),
                UIElement(id: 0, source: "ax", role: "text", text: "80", x: 850, y: 220, w: 120, h: 60)
            ],
            ocr: []
        ).ocrOnly.contains(where: { $0.text == "80" && $0.source == "ax" })
        let axDirectAndUTF16SplicePassed =
            spliceInsert.result == "Hello你好👋🚀世界!" && spliceInsert.newCursorUTF16 == 11
            && spliceReplace.result == "Hello你好🎉AB世界!" && spliceReplace.newCursorUTF16 == 11
            && spliceDelete.result == "Hello👋世界!" && spliceDelete.newCursorUTF16 == 5
            && spliceClamp.result == "Hello你好👋世界!X" && spliceClamp.newCursorUTF16 == 13
            && !effTarget.name.isEmpty && effTarget.pid != ownPID
            && punctCase1 && punctCase2 && punctCase3 && punctCase4
            && bidiSanitized && axStaticRetained

        // v3.5 Self-Test 31: Post-mutation stream frame freshness & web URL normalization guard
        let mutTs: CFAbsoluteTime = 1000.0
        let mutSeq: UInt64 = 42
        let preMutFresh = ScreenObserver.isStreamFrameFreshAfterMutation(
            streamTs: 1000.01, streamSeq: 42, lastMutationTs: mutTs, lastMutationSeq: mutSeq, now: 1000.10
        )
        let sameSeqFresh = ScreenObserver.isStreamFrameFreshAfterMutation(
            streamTs: 1000.08, streamSeq: 42, lastMutationTs: mutTs, lastMutationSeq: mutSeq, now: 1000.10
        )
        let postMutFresh = ScreenObserver.isStreamFrameFreshAfterMutation(
            streamTs: 1000.06, streamSeq: 43, lastMutationTs: mutTs, lastMutationSeq: mutSeq, now: 1000.10
        )
        let staleStreamFresh = ScreenObserver.isStreamFrameFreshAfterMutation(
            streamTs: 999.0, streamSeq: 99, lastMutationTs: 0, lastMutationSeq: 0, now: 1000.10
        )
        let urlCJK = ActionExecutor.normalizeWebURL("https://search.bilibili.com/all?keyword=凡人修仙传")
        let urlAutoHTTPS = ActionExecutor.normalizeWebURL("bilibili.com")
        let urlFile = ActionExecutor.normalizeWebURL("file:///etc/passwd")
        let urlJS = ActionExecutor.normalizeWebURL("javascript:alert(1)")
        let urlMailto = ActionExecutor.normalizeWebURL("mailto:a@b.com")
        let urlAbout = ActionExecutor.normalizeWebURL("about:blank")
        let urlHostPort = ActionExecutor.normalizeWebURL("localhost:8080/test")
        let postMutationFrameFreshnessAndURLGuardPassed =
            preMutFresh == false
            && sameSeqFresh == false
            && postMutFresh == true
            && staleStreamFresh == false
            && (urlCJK.url.flatMap { URL(string: $0) } != nil)
            && urlAutoHTTPS.url == "https://bilibili.com"
            && urlFile.url == nil
            && urlJS.url == nil
            && urlMailto.url == nil
            && urlAbout.url == nil
            && urlHostPort.url == "https://localhost:8080/test"

        // v3.6 Self-Test 32: Crosshair reticle & precision set_slider geometry
        let sliderGeom = ActionExecutor.computeSliderTargetNormalized(
            percent: 50,
            ratio: nil,
            element: nil,
            x1: 106,
            x2: 681,
            y: 800
        )
        var crosshairOK = false
        if let testImg = makeSolidTestImage(width: 400, height: 300),
           let reticleImg = ScreenObserver.shared.renderLastActionCrosshair(testImg, normX: 394, normY: 800) {
            crosshairOK = (reticleImg.width == 400 && reticleImg.height == 300)
        }
        let crosshairAndSliderAndPostClickFocusPassed =
            sliderGeom != nil
            && abs((sliderGeom?.x ?? 0) - 393.5) < 0.01
            && abs((sliderGeom?.y ?? 0) - 800.0) < 0.01
            && crosshairOK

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
            "osFocusContextPassed": osFocusContextPassed,
            "anchorMutationPassed": anchorMutationPassed,
            "pasteboardVaultPassed": pasteboardVaultPassed,
            "multiDisplayAndPopupPassed": multiDisplayAndPopupPassed,
            "softYieldAndOptionDPassed": softYieldAndOptionDPassed,
            "secureFieldPostHealPassed": secureFieldPostHealPassed,
            "axDirectAndUTF16SplicePassed": axDirectAndUTF16SplicePassed,
            "postMutationFrameFreshnessAndURLGuardPassed": postMutationFrameFreshnessAndURLGuardPassed,
            "crosshairAndSliderAndPostClickFocusPassed": crosshairAndSliderAndPostClickFocusPassed,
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
            && osFocusContextPassed
            && anchorMutationPassed
            && pasteboardVaultPassed
            && multiDisplayAndPopupPassed
            && softYieldAndOptionDPassed
            && secureFieldPostHealPassed
            && axDirectAndUTF16SplicePassed
            && postMutationFrameFreshnessAndURLGuardPassed
            && crosshairAndSliderAndPostClickFocusPassed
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

func runDumpObs(targetAppName: String? = nil) -> Never {
    _ = NSApplication.shared
    let sem = DispatchSemaphore(value: 0)
    var exitCode: Int32 = 1

    if let rawTarget = targetAppName?.trimmingCharacters(in: .whitespacesAndNewlines), !rawTarget.isEmpty {
        let lower = rawTarget.lowercased()
        let resolvedPath = SpeechContextCatalog.resolveApp(named: rawTarget)?.bundlePath
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let matchedApp = NSWorkspace.shared.runningApplications.first { app in
            guard app.processIdentifier != ownPID, !app.isTerminated else { return false }
            if let bp = resolvedPath, app.bundleURL?.path == bp { return true }
            let loc = (app.localizedName ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let bName = (app.bundleURL?.deletingPathExtension().lastPathComponent ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return loc == lower || bName == lower || loc.contains(lower) || bName.contains(lower)
        }
        if let app = matchedApp {
            ScreenObserver.shared.setPreferredTargetPID(app.processIdentifier, pin: true)
        } else {
            fputs("Warning: target app '\(rawTarget)' is not currently running\n", stderr)
        }
    }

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
    var targetAppArg: String? = nil
    if let idx = args.firstIndex(of: "--target-app"), idx + 1 < args.count {
        targetAppArg = args[idx + 1]
    }
    runDumpObs(targetAppName: targetAppArg)
}
if let liveIdx = args.firstIndex(of: "--verify-vokie-live"), liveIdx + 1 < args.count {
    runVokieLiveSmokeTest(wavPath: args[liveIdx + 1])
}

let wsEndpoint = ProcessInfo.processInfo.environment["SKYDIVE_ORCHESTRATOR_WS"] ?? "ws://127.0.0.1:18762/live/v1"
guard let url = URL(string: wsEndpoint) else {
    fputs("Invalid WS URL: \(wsEndpoint)\n", stderr)
    exit(1)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let controller = HostAppController(wsURL: url)
app.delegate = controller
app.run()
