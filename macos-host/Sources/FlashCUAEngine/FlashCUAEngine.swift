import AppKit
import CLiveNet
import Foundation

/// Isolated FlashCUA engine facade embedded in SkydiveHost.
/// Owns its own SCStream (`FlashEyes`), QUIC transport (`FlashSession`), streaming RIL parser,
/// execution queue (`FlashHands`), and virtual cursor/annotation overlay (`FlashOverlay`).
@MainActor
public final class FlashCUAEngine {
    public static let shared = FlashCUAEngine()

    public enum State: String, Sendable {
        case off = "off"
        case connecting = "connecting"
        case ready = "ready"
        case working = "working"
        case lost = "lost"
    }

    public enum Event: Sendable {
        case stateChanged(State, detail: String, rttMs: Double?)
        case actionStream(runId: String?, actId: UInt32, ril: String, isFinal: Bool)
        case turnFinished(runId: String?, summary: String, failed: Bool, reason: String)
        case turnMetrics(rttMs: Double, answerMs: Double)
    }

    public var onEvent: ((Event) -> Void)?
    public var onSyntheticActivity: (() -> Void)? {
        didSet { hands?.onSyntheticActivity = onSyntheticActivity }
    }
    public var onBeforeAct: ((String, [CGPoint]) -> Void)? {
        didSet { hands?.onBeforeAct = onBeforeAct }
    }

    public private(set) var state: State = .off {
        didSet {
            FlashOverlay.shared.working(state == .working)
        }
    }
    public private(set) var currentConfig: FlashCUARuntimeConfig = FlashCUARuntimeConfig.loadFallbackEndpointJSON()
    public private(set) var lastRTTMs: Double?
    public private(set) var lastAnswerMs: Double?

    private var eyes: FlashEyes?
    private var hands: FlashHands?
    private var session: FlashSession?
    private var activeRunId: String?
    private var pendingCommand: (text: String, runId: String?)?
    private var isActive = false
    private var screenReady = false
    private var connectionEpoch = 0
    private var seeTurn = 0
    private var displayObserver: NSObjectProtocol?

    private init() {
        FlashHands.readLayout()
    }

    private func ensureComponents() {
        if eyes == nil {
            let e = FlashEyes(width: currentConfig.width, height: currentConfig.height, exactOnly: currentConfig.exactOnly)
            e.onBlind = { [weak self] in
                Task { @MainActor in self?.recoverCapture() }
            }
            eyes = e
        }
        if hands == nil {
            let h = FlashHands(
                area: { [weak self] in self?.eyes?.area ?? .zero },
                pid: nil,
                dry: currentConfig.dryRun
            )
            h.onSyntheticActivity = onSyntheticActivity
            h.onBeforeAct = onBeforeAct
            hands = h
        }
        applyLiveHandsSettings()
    }

    private func applyLiveHandsSettings() {
        guard let hands, let eyes else { return }
        hands.dry = currentConfig.dryRun
        hands.keepPointer = currentConfig.keepPointer
        hands.show = currentConfig.overlayEnabled ? { n, p, t in
            MainActor.assumeIsolated {
                FlashOverlay.shared.act(n, p, t)
            }
        } : nil
        eyes.agentPointer = currentConfig.keepPointer ? { [weak hands] in
            hands?.pointer ?? .zero
        } : nil
    }

    private func emitState(_ newState: State, detail: String, rttMs: Double? = nil) {
        state = newState
        if let rttMs { lastRTTMs = rttMs }
        onEvent?(.stateChanged(newState, detail: detail, rttMs: rttMs ?? lastRTTMs))
    }

    public func activate(config: FlashCUARuntimeConfig) async {
        currentConfig = config
        ensureComponents()
        installDisplayObserverIfNeeded()

        if isActive {
            await applyConfig(config)
            return
        }
        isActive = true
        connectionEpoch += 1
        let epoch = connectionEpoch

        guard let eyes else { return }
        eyes.configure(width: config.width, height: config.height, exactOnly: config.exactOnly)
        applyLiveHandsSettings()
        emitState(.connecting, detail: config.relay.isEmpty ? "未配置 relay" : "正在连接 \(config.relay)")

        guard !config.relay.isEmpty else {
            screenReady = false
            emitState(.lost, detail: "请先在设置中配置 FlashCUA relay 或 OpenAI 桥接")
            return
        }

        do {
            try await eyes.start(window: nil)
        } catch {
            guard isActive, epoch == connectionEpoch else { return }
            screenReady = false
            emitState(.lost, detail: "录屏启动失败: \(error.localizedDescription)")
            return
        }

        guard isActive, epoch == connectionEpoch else {
            eyes.stop()
            return
        }
        screenReady = true
        if config.overlayEnabled {
            FlashOverlay.shared.cover(eyes.area)
        }
        connectSession(epoch: epoch)
    }

    public func deactivate() {
        isActive = false
        screenReady = false
        connectionEpoch += 1
        seeTurn += 1
        activeRunId = nil
        pendingCommand = nil

        let oldSession = session
        session = nil
        oldSession?.stop()
        oldSession?.close(inBackground: true)

        hands?.drop()
        FlashOverlay.shared.reset()
        eyes?.stop()
        lastRTTMs = nil
        lastAnswerMs = nil
        emitState(.off, detail: "已停用")
    }

    public func applyConfig(_ config: FlashCUARuntimeConfig) async {
        let prev = currentConfig
        currentConfig = config
        ensureComponents()
        applyLiveHandsSettings()

        if !config.overlayEnabled {
            FlashOverlay.shared.reset()
        } else if isActive, let eyes, eyes.area.width > 1 {
            FlashOverlay.shared.cover(eyes.area)
        }

        guard isActive else { return }
        let needsReconnect = (
            prev.relay != config.relay
            || prev.key != config.key
            || prev.width != config.width
            || prev.height != config.height
            || prev.tickMs != config.tickMs
            || prev.exactOnly != config.exactOnly
            || prev.promptFile != config.promptFile
        )
        if needsReconnect {
            let savedPending = pendingCommand
            deactivate()
            pendingCommand = savedPending
            await activate(config: config)
        }
    }

    public func setDryRun(_ dry: Bool) {
        currentConfig.dryRun = dry
        hands?.dry = dry
    }

    public func say(_ text: String, runId: String?) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        guard isActive else {
            onEvent?(.turnFinished(runId: runId, summary: "FlashCUA 引擎未激活", failed: true, reason: "engine_off"))
            return
        }
        activeRunId = runId
        if let s = session {
            emitState(.working, detail: "执行中")
            s.say(trimmed)
        } else {
            pendingCommand = (trimmed, runId)
            emitState(.connecting, detail: "连接就绪后自动执行")
        }
    }

    public func stopCurrentTurn() {
        let cancelledRunId = activeRunId
        activeRunId = nil
        pendingCommand = nil
        session?.stop()
        hands?.drop()
        FlashOverlay.shared.reset()
        if isActive {
            if session != nil {
                emitState(.ready, detail: "已中断")
            } else {
                emitState(.lost, detail: "已中断（未连接）")
            }
        }
        if let cancelledRunId {
            onEvent?(.turnFinished(runId: cancelledRunId, summary: "已中断", failed: false, reason: "stopped"))
        }
    }

    private func connectSession(epoch: Int) {
        guard isActive, epoch == connectionEpoch, screenReady else { return }
        guard let eyes, let hands else { return }
        let relay = currentConfig.relay.trimmingCharacters(in: .whitespacesAndNewlines)
        let key = currentConfig.key
        let tickMs = currentConfig.tickMs
        guard !relay.isEmpty else {
            emitState(.lost, detail: "未配置 FlashCUA relay")
            return
        }
        emitState(.connecting, detail: "正在连接 \(relay)")
        Task.detached { [weak self] in
            let s = FlashSession(relay: relay, key: key, eyes: eyes, hands: hands, tickMs: tickMs)
            await self?.handleSessionConnected(s, epoch: epoch)
        }
    }

    private func handleSessionConnected(_ connection: FlashSession?, epoch: Int) {
        guard isActive, epoch == connectionEpoch else {
            connection?.close(inBackground: true)
            return
        }
        guard let s = connection else {
            emitState(.lost, detail: "连接 \(currentConfig.relay) 失败，2s 后重试")
            scheduleReconnect(epoch: epoch)
            return
        }
        session = s
        let initialRTT = s.rtt
        emitState(.ready, detail: "已连接 \(currentConfig.relay)", rttMs: initialRTT)

        s.onClosed = { [weak self, weak s] in
            Task { @MainActor in
                guard let self, let s, self.session === s else { return }
                self.session = nil
                s.close(inBackground: true)
                let droppedRunId = self.activeRunId
                self.activeRunId = nil
                if let droppedRunId {
                    self.onEvent?(.turnFinished(runId: droppedRunId, summary: "连接断开", failed: true, reason: "disconnected"))
                }
                if self.isActive {
                    self.emitState(.lost, detail: "连接断开，正在重连...")
                    self.scheduleReconnect(epoch: self.connectionEpoch)
                }
            }
        }

        s.onAction = { [weak self, weak s] actId, text, fin in
            Task { @MainActor in
                guard let self, let s, self.session === s else { return }
                let runId = self.activeRunId
                self.onEvent?(.actionStream(runId: runId, actId: actId, ril: text, isFinal: fin))
                if fin, let ending = FlashRilReader.parseEnding(text) {
                    self.activeRunId = nil
                    self.emitState(.ready, detail: "已连接 \(self.currentConfig.relay)", rttMs: s.rtt)
                    self.onEvent?(.turnFinished(runId: runId, summary: ending.summary, failed: ending.failed, reason: ending.failed ? "fail" : "done"))
                } else if fin {
                    self.emitState(.working, detail: text)
                }
            }
        }

        s.onStuck = { [weak self, weak s] in
            Task { @MainActor in
                guard let self, let s, self.session === s else { return }
                let runId = self.activeRunId
                self.activeRunId = nil
                self.emitState(.ready, detail: "画面无变化，已停止", rttMs: s.rtt)
                self.onEvent?(.turnFinished(runId: runId, summary: "画面无变化，已停止", failed: true, reason: "stuck"))
            }
        }

        s.onTurn = { [weak self, weak s] t in
            let first = t["first"] as? Double ?? 0
            let ref = max(t["got"] as? Double ?? 0, t["p"] as? Double ?? 0)
            let answerMs = first - ref
            guard answerMs > 0 else { return }
            Task { @MainActor in
                guard let self, let s, self.session === s else { return }
                self.lastAnswerMs = answerMs
                self.lastRTTMs = s.rtt
                self.onEvent?(.turnMetrics(rttMs: s.rtt, answerMs: answerMs))
            }
        }

        s.start()
        let sysPrompt = FlashPrompt.loadSystemPrompt(configPromptFile: currentConfig.promptFile)
        if !sysPrompt.isEmpty {
            s.ctrl(["options": ["system": sysPrompt]])
        }
        s.ctrl(["after_action": true])

        if let pending = pendingCommand {
            pendingCommand = nil
            say(pending.text, runId: pending.runId)
        }
    }

    private func scheduleReconnect(epoch: Int) {
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) { [weak self] in
            guard let self, self.isActive, self.session == nil, self.connectionEpoch == epoch else { return }
            self.connectSession(epoch: epoch)
        }
    }

    private func installDisplayObserverIfNeeded() {
        guard displayObserver == nil else { return }
        displayObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.recoverCapture()
            }
        }
    }

    private func recoverCapture() {
        guard isActive, screenReady, let eyes else { return }
        seeTurn += 1
        let mine = seeTurn
        hands?.drop()
        eyes.stop()
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(400))
            while self.isActive && mine == self.seeTurn {
                do {
                    try await eyes.start(window: nil)
                    guard self.isActive, mine == self.seeTurn else { return }
                    if self.currentConfig.overlayEnabled {
                        FlashOverlay.shared.cover(eyes.area)
                    }
                    return
                } catch {
                    guard self.isActive, mine == self.seeTurn else { return }
                    eyes.stop()
                    try? await Task.sleep(for: .seconds(1))
                }
            }
        }
    }

    nonisolated public static func probeRTTMs(relay: String, key: String) -> Double? {
        let trimmed = relay.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let us = FlashNetConnectLock.withKey(key) {
            trimmed.withCString { ln_probe($0) }
        }
        return us >= 0 ? Double(us) / 1000.0 : nil
    }
}
