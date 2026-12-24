import AppKit
import AVFoundation
import CoreGraphics
import Foundation
import Speech

private final class AdaptiveGlassHostView: NSView {
    var onAppearanceChanged: (() -> Void)?
    override func viewDidChangeEffectiveAppearance() {
        super.viewDidChangeEffectiveAppearance()
        onAppearanceChanged?()
    }
}

private final class KeyableHUDPanel: NSPanel {
    var allowKeyFocus = true
    override var canBecomeKey: Bool { allowKeyFocus }
    override var canBecomeMain: Bool { false }
}

@MainActor
final class OverlayHUD: NSObject, NSTextFieldDelegate, NSMenuDelegate {
    static let shared = OverlayHUD()
    nonisolated static let aiEventTag: Int64 = 0x534B5944  // "SKYD"

    var onEmergencyStop: (() -> Void)?
    var onSetStopped: ((Bool) -> Void)?
    var onPhysicalMouseTakeover: (() -> Void)?
    var onToggleMute: ((Bool) -> Void)?
    var onToggleVoiceprint: (() -> Void)?
    var onSubmitInstruction: ((String) -> Void)?
    var onToggleCursorless: ((Bool) -> Void)?
    var onToggleDryRun: ((Bool) -> Void)?
    var onToggleContinuousExecution: ((Bool) -> Void)?
    var onSelectMicrophone: ((String) -> Void)?
    var onSelectOutputSpeaker: ((String) -> Void)?
    var onSelectVoiceEngine: ((VoiceEngineMode) -> Void)?
    var onRequestPermissions: ((Bool) -> Void)?

    private var panel: NSPanel!
    private var hudContainer: NSView!
    private var hudContentHost: NSView!
    private var compactDivider: NSView!
    private var inputContainer: NSView!
    private var expandToggleButton: NSButton!
    private var expandMenuItem: NSMenuItem?
    private var isExpanded = false
    private let expandedSize = NSSize(width: 660, height: 124)
    private let compactSize = NSSize(width: 460, height: 30)
    private var vadDot: NSView!
    private var statusLabel: NSTextField!
    private var permLabel: NSTextField!
    private var transcriptLabel: NSTextField!
    private var taskLabel: NSTextField!
    private var queueLabel: NSTextField!
    private var inputField: NSTextField!
    private var micPopUpButton: NSPopUpButton!
    private var voiceprintButton: NSButton!
    private var muteButton: NSButton!
    private var stopButton: NSButton!

    private var isMuted = false
    private(set) var isStopped = false
    private(set) var isAIRunningTask = false
    private var feedbackPlayers: [String: AVAudioPlayer] = [:]
    private var isCursorless = false
    private var isDryRun = false
    private var isContinuousExecution = true
    private var isMouseTakeoverEnabled = true
    private var currentVoiceEngineMode: VoiceEngineMode = .vokie
    private var statusItem: NSStatusItem?
    private var micSubmenu: NSMenu?
    private var speakerSubmenu: NSMenu?
    private var voiceEngineSubmenu: NSMenu?
    private var cursorlessMenuItem: NSMenuItem?
    private var dryRunMenuItem: NSMenuItem?
    private var continuousMenuItem: NSMenuItem?
    private var mouseTakeoverMenuItem: NSMenuItem?
    private var muteMenuItem: NSMenuItem?
    private var stopMenuItem: NSMenuItem?
    private var permParentMenuItem: NSMenuItem?
    private var micPermMenuItem: NSMenuItem?
    private var screenPermMenuItem: NSMenuItem?
    private var axPermMenuItem: NSMenuItem?
    private var speechPermMenuItem: NSMenuItem?
    private var lastEscTime: TimeInterval = 0
    private var keyMonitor: Any?
    private var mouseMonitor: Any?
    private var taskStartedTs: TimeInterval = 0
    private var lastSyntheticEventTime: TimeInterval = 0
    private var humanMoveAccum: CGFloat = 0
    private var lastHumanMousePt: NSPoint?
    private var lastHumanMoveTs: TimeInterval = 0
    private var lastTakeoverFireTs: TimeInterval = 0

    private var dodgeRestoreWorkItem: DispatchWorkItem?
    private var cursorPillWindow: NSWindow?
    private var cursorPillLabel: NSTextField?
    private var annotationWindows: [NSWindow] = []
    private let speechSynth = AVSpeechSynthesizer()

    private override init() {
        super.init()
    }

    func show() {
        if panel == nil {
            buildPanel()
            setupStatusBarItem()
            installGlobalEscMonitor()
            installPhysicalMouseTakeoverMonitor()
        }
        panel.orderFrontRegardless()
    }

    func togglePanelVisibility() {
        if panel == nil {
            show()
            return
        }
        if panel.isVisible {
            panel.orderOut(nil)
        } else {
            panel.orderFrontRegardless()
        }
    }

    func updateModes(cursorless: Bool, dryRun: Bool, continuousExecution: Bool = true) {
        isCursorless = cursorless
        isDryRun = dryRun
        isContinuousExecution = continuousExecution
        cursorlessMenuItem?.state = cursorless ? .on : .off
        dryRunMenuItem?.state = dryRun ? .on : .off
        continuousMenuItem?.state = continuousExecution ? .on : .off
    }

    private func refreshStatusBarTitle() {
        if isStopped {
            statusItem?.button?.title = "✦ Vokie Dive ⏹"
        } else if isAIRunningTask {
            statusItem?.button?.title = "✦ Vokie Dive ▶"
        } else if isMuted {
            statusItem?.button?.title = "✦ Vokie Dive 🔇"
        } else {
            statusItem?.button?.title = "✦ Vokie Dive"
        }
    }

    private func setupStatusBarItem() {
        guard statusItem == nil else { return }
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.title = "✦ Vokie Dive"

        let menu = NSMenu()
        menu.delegate = self

        let togglePanelItem = NSMenuItem(
            title: "显示 / 隐藏悬浮窗",
            action: #selector(handleMenuTogglePanel),
            keyEquivalent: ""
        )
        togglePanelItem.target = self
        menu.addItem(togglePanelItem)

        let toggleExpandItem = NSMenuItem(
            title: "展开完整悬浮窗",
            action: #selector(handleToggleExpandClicked),
            keyEquivalent: ""
        )
        toggleExpandItem.target = self
        menu.addItem(toggleExpandItem)
        expandMenuItem = toggleExpandItem

        menu.addItem(NSMenuItem.separator())

        let micMenuItem = NSMenuItem(title: "输入麦克风", action: nil, keyEquivalent: "")
        let sub = NSMenu(title: "输入麦克风")
        micMenuItem.submenu = sub
        menu.addItem(micMenuItem)
        micSubmenu = sub

        let speakerMenuItem = NSMenuItem(title: "输出扬声器", action: nil, keyEquivalent: "")
        let spkSub = NSMenu(title: "输出扬声器")
        speakerMenuItem.submenu = spkSub
        menu.addItem(speakerMenuItem)
        speakerSubmenu = spkSub

        let voiceEngineMenuItem = NSMenuItem(title: "语音引擎 (ASR)", action: nil, keyEquivalent: "")
        let veSub = NSMenu(title: "语音引擎 (ASR)")
        voiceEngineMenuItem.submenu = veSub
        menu.addItem(voiceEngineMenuItem)
        voiceEngineSubmenu = veSub
        rebuildVoiceEngineSubmenu()

        let vlmSettingsItem = NSMenuItem(
            title: "🧠 VLM 大脑设置...",
            action: #selector(handleMenuOpenVLMSettings),
            keyEquivalent: ","
        )
        vlmSettingsItem.target = self
        menu.addItem(vlmSettingsItem)

        let permMenuItem = NSMenuItem(title: "🔐 权限状态（检测中...）", action: nil, keyEquivalent: "")
        let permSub = NSMenu(title: "🔐 权限设置与重新申请")
        permSub.delegate = self
        let reqAllItem = NSMenuItem(
            title: "一键重新申请缺失权限",
            action: #selector(handleMenuRequestPermissions),
            keyEquivalent: ""
        )
        reqAllItem.target = self
        permSub.addItem(reqAllItem)

        let resetReqItem = NSMenuItem(
            title: "重置旧记录并重新申请",
            action: #selector(handleMenuResetAndRequestPermissions),
            keyEquivalent: ""
        )
        resetReqItem.target = self
        permSub.addItem(resetReqItem)

        permSub.addItem(NSMenuItem.separator())

        let micPermItem = NSMenuItem(title: "麦克风权限：检测中...", action: #selector(handleMenuOpenMicPrivacy), keyEquivalent: "")
        micPermItem.target = self
        permSub.addItem(micPermItem)
        micPermMenuItem = micPermItem

        let screenPermItem = NSMenuItem(title: "录屏权限：检测中...", action: #selector(handleMenuOpenScreenPrivacy), keyEquivalent: "")
        screenPermItem.target = self
        permSub.addItem(screenPermItem)
        screenPermMenuItem = screenPermItem

        let axPermItem = NSMenuItem(title: "辅助功能权限：检测中...", action: #selector(handleMenuOpenAXPrivacy), keyEquivalent: "")
        axPermItem.target = self
        permSub.addItem(axPermItem)
        axPermMenuItem = axPermItem

        let speechPermItem = NSMenuItem(title: "语音识别权限：检测中...", action: #selector(handleMenuOpenSpeechPrivacy), keyEquivalent: "")
        speechPermItem.target = self
        permSub.addItem(speechPermItem)
        speechPermMenuItem = speechPermItem

        permMenuItem.submenu = permSub
        menu.addItem(permMenuItem)
        permParentMenuItem = permMenuItem
        refreshPermissionMenuItems()

        menu.addItem(NSMenuItem.separator())

        let cursorlessItem = NSMenuItem(
            title: "后台免移鼠模式 (Cursorless)",
            action: #selector(handleMenuToggleCursorless),
            keyEquivalent: ""
        )
        cursorlessItem.target = self
        cursorlessItem.state = isCursorless ? .on : .off
        menu.addItem(cursorlessItem)
        cursorlessMenuItem = cursorlessItem

        let dryRunItem = NSMenuItem(
            title: "安全预演模式 (Dry-Run)",
            action: #selector(handleMenuToggleDryRun),
            keyEquivalent: ""
        )
        dryRunItem.target = self
        dryRunItem.state = isDryRun ? .on : .off
        menu.addItem(dryRunItem)
        dryRunMenuItem = dryRunItem

        let continuousItem = NSMenuItem(
            title: "持续边说边做模式 (Continuous)",
            action: #selector(handleMenuToggleContinuousExecution),
            keyEquivalent: ""
        )
        continuousItem.target = self
        continuousItem.state = isContinuousExecution ? .on : .off
        menu.addItem(continuousItem)
        continuousMenuItem = continuousItem

        let takeoverItem = NSMenuItem(
            title: "动鼠标自动让权 (Mouse Takeover)",
            action: #selector(handleMenuToggleMouseTakeover),
            keyEquivalent: ""
        )
        takeoverItem.target = self
        takeoverItem.state = isMouseTakeoverEnabled ? .on : .off
        menu.addItem(takeoverItem)
        mouseTakeoverMenuItem = takeoverItem

        menu.addItem(NSMenuItem.separator())

        let muteItem = NSMenuItem(
            title: "静音 / 取消静音 (Option+Space)",
            action: #selector(handleMuteClicked),
            keyEquivalent: ""
        )
        muteItem.target = self
        muteItem.state = isMuted ? .on : .off
        menu.addItem(muteItem)
        muteMenuItem = muteItem

        let stopItem = NSMenuItem(
            title: "停止收音与执行 (Stop)",
            action: #selector(handleStopClicked),
            keyEquivalent: ""
        )
        stopItem.target = self
        menu.addItem(stopItem)
        stopMenuItem = stopItem

        menu.addItem(NSMenuItem.separator())

        let quitItem = NSMenuItem(
            title: "退出 Vokie Dive",
            action: #selector(handleMenuQuit),
            keyEquivalent: "q"
        )
        quitItem.target = self
        menu.addItem(quitItem)

        item.menu = menu
        statusItem = item
        refreshStatusBarTitle()
    }

    private func buildPanel() {
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let width = expandedSize.width
        let height = expandedSize.height
        let x = screenFrame.midX - width / 2
        let y = screenFrame.maxY - height - 12

        panel = KeyableHUDPanel(
            contentRect: NSRect(x: x, y: y, width: width, height: height),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.becomesKeyOnlyIfNeeded = true
        panel.level = .floating
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.isMovableByWindowBackground = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let container: NSView
        if #available(macOS 26.0, *) {
            let glass = NSGlassEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
            glass.cornerRadius = 14
            let contentHost = AdaptiveGlassHostView(frame: NSRect(x: 0, y: 0, width: width, height: height))
            contentHost.onAppearanceChanged = { [weak self] in
                self?.refreshAdaptiveLayerColors()
            }
            glass.contentView = contentHost
            panel.contentView = glass
            hudContainer = glass
            hudContentHost = contentHost
            container = contentHost
        } else {
            let fx = NSVisualEffectView(frame: NSRect(x: 0, y: 0, width: width, height: height))
            fx.material = .popover
            fx.blendingMode = .behindWindow
            fx.state = .active
            fx.wantsLayer = true
            fx.layer?.cornerRadius = 14
            fx.layer?.masksToBounds = true
            fx.layer?.borderWidth = 1
            let contentHost = AdaptiveGlassHostView(frame: NSRect(x: 0, y: 0, width: width, height: height))
            contentHost.onAppearanceChanged = { [weak self] in
                self?.refreshAdaptiveLayerColors()
            }
            fx.addSubview(contentHost)
            panel.contentView = fx
            hudContainer = fx
            hudContentHost = contentHost
            container = contentHost
        }

        // Row 1: Glowing VAD orb + Status + Permissions + Sleek pill buttons + Expand toggle
        vadDot = NSView(frame: NSRect(x: 16, y: height - 27, width: 8, height: 8))
        vadDot.wantsLayer = true
        vadDot.layer?.cornerRadius = 4
        vadDot.layer?.backgroundColor = NSColor.secondaryLabelColor.cgColor
        vadDot.layer?.shadowColor = NSColor.secondaryLabelColor.cgColor
        vadDot.layer?.shadowOpacity = 0.65
        vadDot.layer?.shadowRadius = 4
        vadDot.layer?.shadowOffset = .zero
        container.addSubview(vadDot)

        statusLabel = makeLabel("Vokie Dive · 连接中", size: 12, weight: .semibold, color: .labelColor)
        statusLabel.frame = NSRect(x: 32, y: height - 31, width: 156, height: 18)
        statusLabel.lineBreakMode = .byTruncatingTail
        container.addSubview(statusLabel)

        permLabel = makeLabel("Mic:? Screen:? AX:?", size: 10.5, weight: .medium, color: .secondaryLabelColor)
        permLabel.frame = NSRect(x: 192, y: height - 30, width: 118, height: 16)
        permLabel.toolTip = "点击重新申请缺失权限"
        let permClick = NSClickGestureRecognizer(target: self, action: #selector(handleMenuRequestPermissions))
        permLabel.addGestureRecognizer(permClick)
        container.addSubview(permLabel)

        micPopUpButton = NSPopUpButton(frame: NSRect(x: 314, y: height - 34, width: 132, height: 22), pullsDown: false)
        micPopUpButton.controlSize = .small
        micPopUpButton.font = NSFont.systemFont(ofSize: 11, weight: .medium)
        micPopUpButton.isBordered = false
        micPopUpButton.wantsLayer = true
        micPopUpButton.layer?.cornerRadius = 7
        micPopUpButton.target = self
        micPopUpButton.action = #selector(handleMicPopUpChanged(_:))
        container.addSubview(micPopUpButton)

        voiceprintButton = makePillButton(
            title: "录声纹",
            tint: .labelColor,
            bg: NSColor.labelColor.withAlphaComponent(0.08),
            action: #selector(handleVoiceprintClicked)
        )
        voiceprintButton.frame = NSRect(x: 454, y: height - 34, width: 58, height: 22)
        container.addSubview(voiceprintButton)

        muteButton = makePillButton(
            title: "Mute",
            tint: .labelColor,
            bg: NSColor.labelColor.withAlphaComponent(0.08),
            action: #selector(handleMuteClicked)
        )
        muteButton.frame = NSRect(x: 518, y: height - 34, width: 52, height: 22)
        container.addSubview(muteButton)

        stopButton = makePillButton(
            title: "Stop",
            tint: .systemRed,
            bg: NSColor.systemRed.withAlphaComponent(0.14),
            action: #selector(handleStopClicked)
        )
        stopButton.frame = NSRect(x: 576, y: height - 34, width: 56, height: 22)
        container.addSubview(stopButton)

        expandToggleButton = NSButton(frame: NSRect(x: width - 36, y: height - 35, width: 24, height: 24))
        expandToggleButton.isBordered = false
        expandToggleButton.title = ""
        expandToggleButton.wantsLayer = true
        expandToggleButton.layer?.cornerRadius = 10
        expandToggleButton.imagePosition = .imageOnly
        expandToggleButton.contentTintColor = .labelColor
        expandToggleButton.target = self
        expandToggleButton.action = #selector(handleToggleExpandClicked)
        expandToggleButton.toolTip = "展开 / 收缩悬浮窗"
        container.addSubview(expandToggleButton)

        compactDivider = NSView(frame: NSRect(x: 294, y: 13, width: 1, height: 16))
        compactDivider.wantsLayer = true
        container.addSubview(compactDivider)

        // Row 2: Live transcript
        transcriptLabel = makeLabel("聆听中...", size: 13, weight: .medium, color: .secondaryLabelColor)
        transcriptLabel.frame = NSRect(x: 16, y: height - 64, width: width - 32, height: 20)
        transcriptLabel.lineBreakMode = .byTruncatingHead
        container.addSubview(transcriptLabel)

        // Row 3: Active task & step
        taskLabel = makeLabel("空闲", size: 11.5, weight: .medium, color: .secondaryLabelColor)
        taskLabel.frame = NSRect(x: 16, y: height - 89, width: width - 32, height: 18)
        taskLabel.lineBreakMode = .byTruncatingTail
        container.addSubview(taskLabel)

        // Row 4: Queue info
        queueLabel = makeLabel("队列 0  ·  Option+Space 静音  ·  动鼠标让权  ·  Esc×2 中断", size: 10.5, weight: .regular, color: .tertiaryLabelColor)
        queueLabel.frame = NSRect(x: 16, y: height - 110, width: width - 32, height: 16)
        container.addSubview(queueLabel)

        // Row 5: Sleek rounded input container
        inputContainer = NSView(frame: NSRect(x: 16, y: 12, width: width - 32, height: 28))
        inputContainer.wantsLayer = true
        inputContainer.layer?.cornerRadius = 8
        inputContainer.layer?.borderWidth = 1
        container.addSubview(inputContainer)

        inputField = NSTextField(frame: NSRect(x: 10, y: 4, width: width - 52, height: 20))
        inputField.placeholderString = "输入指令，按回车执行..."
        inputField.font = NSFont.systemFont(ofSize: 12, weight: .regular)
        inputField.textColor = .labelColor
        inputField.isBezeled = false
        inputField.drawsBackground = false
        inputField.focusRingType = .none
        inputField.isEditable = true
        inputField.isSelectable = true
        inputField.delegate = self
        inputField.target = self
        inputField.action = #selector(handleInputSubmit)
        inputContainer.addSubview(inputField)

        refreshAdaptiveLayerColors()
        // Default to compact single-bar pill mode
        applyExpansionState(expanded: false, animate: false)
    }

    private func refreshAdaptiveLayerColors() {
        let appearance = panel?.effectiveAppearance ?? NSApp.effectiveAppearance
        appearance.performAsCurrentDrawingAppearance {
            let subtleFill = NSColor.labelColor.withAlphaComponent(0.08).cgColor
            let subtleBorder = NSColor.separatorColor.cgColor
            self.micPopUpButton?.layer?.backgroundColor = subtleFill
            self.voiceprintButton?.layer?.backgroundColor = subtleFill
            self.muteButton?.layer?.backgroundColor = subtleFill
            self.stopButton?.layer?.backgroundColor = NSColor.systemRed.withAlphaComponent(0.14).cgColor
            self.expandToggleButton?.layer?.backgroundColor = subtleFill
            self.compactDivider?.layer?.backgroundColor = subtleBorder
            self.inputContainer?.layer?.backgroundColor = NSColor.labelColor.withAlphaComponent(0.06).cgColor
            self.inputContainer?.layer?.borderColor = subtleBorder
            if !(self.hudContainer is NSVisualEffectView) {
                // NSGlassEffectView handles its own glass border natively
            } else {
                self.hudContainer?.layer?.borderColor = subtleBorder
            }
        }
    }

    private func makePillButton(title: String, tint: NSColor, bg: NSColor, action: Selector) -> NSButton {
        let btn = NSButton(title: title, target: self, action: action)
        btn.isBordered = false
        btn.font = NSFont.systemFont(ofSize: 11, weight: .medium)
        btn.contentTintColor = tint
        btn.wantsLayer = true
        btn.layer?.backgroundColor = bg.cgColor
        btn.layer?.cornerRadius = 7
        return btn
    }

    private func setExpandButtonSymbol(expanded: Bool) {
        let symbolName = expanded ? "chevron.up" : "chevron.down"
        if let img = NSImage(systemSymbolName: symbolName, accessibilityDescription: expanded ? "收缩" : "展开") {
            let cfg = NSImage.SymbolConfiguration(pointSize: 11, weight: .semibold)
            expandToggleButton.image = img.withSymbolConfiguration(cfg)
            expandToggleButton.title = ""
        } else {
            expandToggleButton.title = expanded ? "▴" : "▾"
        }
    }

    @objc private func handleToggleExpandClicked() {
        applyExpansionState(expanded: !isExpanded, animate: true)
    }

    private func applyExpansionState(expanded: Bool, animate: Bool) {
        isExpanded = expanded
        let targetSize = expanded ? expandedSize : compactSize
        let currentFrame = panel.frame
        let screenFrame = (panel.screen ?? NSScreen.main)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)

        var newX = currentFrame.midX - targetSize.width / 2
        var newY = currentFrame.maxY - targetSize.height
        newX = max(screenFrame.minX + 8, min(screenFrame.maxX - targetSize.width - 8, newX))
        newY = max(screenFrame.minY + 8, min(screenFrame.maxY - targetSize.height - 8, newY))
        let targetFrame = NSRect(x: newX, y: newY, width: targetSize.width, height: targetSize.height)

        let expandedOnlyViews: [NSView] = [
            statusLabel, permLabel, micPopUpButton, voiceprintButton,
            muteButton, stopButton, queueLabel, inputContainer,
        ]
        for v in expandedOnlyViews {
            v.isHidden = !expanded
        }
        compactDivider.isHidden = expanded
        setExpandButtonSymbol(expanded: expanded)
        expandMenuItem?.title = expanded ? "收缩为单条悬浮窗" : "展开完整悬浮窗"

        let cornerRadius: CGFloat = expanded ? 14 : (targetSize.height / 2)
        hudContainer.frame = NSRect(origin: .zero, size: targetSize)
        hudContentHost.frame = NSRect(origin: .zero, size: targetSize)
        if #available(macOS 26.0, *), let glass = hudContainer as? NSGlassEffectView {
            glass.cornerRadius = cornerRadius
        } else {
            hudContainer.layer?.cornerRadius = cornerRadius
        }

        if expanded {
            let w = targetSize.width
            let h = targetSize.height
            vadDot.frame = NSRect(x: 14, y: h - 22, width: 7, height: 7)
            vadDot.layer?.cornerRadius = 3.5
            statusLabel.frame = NSRect(x: 28, y: h - 27, width: 152, height: 17)
            permLabel.frame = NSRect(x: 184, y: h - 26, width: 116, height: 15)
            micPopUpButton.frame = NSRect(x: 304, y: h - 28, width: 128, height: 20)
            voiceprintButton.frame = NSRect(x: 438, y: h - 28, width: 56, height: 20)
            muteButton.frame = NSRect(x: 500, y: h - 28, width: 50, height: 20)
            stopButton.frame = NSRect(x: 556, y: h - 28, width: 54, height: 20)
            expandToggleButton.frame = NSRect(x: w - 32, y: h - 28, width: 20, height: 20)
            expandToggleButton.layer?.cornerRadius = 10
            transcriptLabel.font = NSFont.systemFont(ofSize: 13, weight: .medium)
            transcriptLabel.frame = NSRect(x: 14, y: h - 51, width: w - 28, height: 18)
            taskLabel.font = NSFont.systemFont(ofSize: 11.5, weight: .medium)
            taskLabel.frame = NSRect(x: 14, y: h - 71, width: w - 28, height: 16)
            queueLabel.font = NSFont.systemFont(ofSize: 10.5, weight: .regular)
            queueLabel.frame = NSRect(x: 14, y: h - 88, width: w - 28, height: 14)
            inputContainer.frame = NSRect(x: 14, y: 8, width: w - 28, height: 24)
            inputField.frame = NSRect(x: 9, y: 3, width: w - 46, height: 18)
        } else {
            let h = targetSize.height
            vadDot.frame = NSRect(x: 13, y: (h - 7) / 2, width: 7, height: 7)
            vadDot.layer?.cornerRadius = 3.5
            transcriptLabel.font = NSFont.systemFont(ofSize: 12, weight: .medium)
            transcriptLabel.frame = NSRect(x: 27, y: (h - 17) / 2, width: 248, height: 17)
            compactDivider.frame = NSRect(x: 281, y: (h - 12) / 2, width: 1, height: 12)
            taskLabel.font = NSFont.systemFont(ofSize: 11.5, weight: .medium)
            taskLabel.frame = NSRect(x: 290, y: (h - 16) / 2, width: 134, height: 16)
            expandToggleButton.frame = NSRect(x: targetSize.width - 27, y: (h - 20) / 2, width: 20, height: 20)
            expandToggleButton.layer?.cornerRadius = 10
        }

        panel.setFrame(targetFrame, display: true, animate: animate)
    }

    private func makeLabel(_ text: String, size: CGFloat, weight: NSFont.Weight, color: NSColor) -> NSTextField {
        let lbl = NSTextField(labelWithString: text)
        lbl.font = NSFont.systemFont(ofSize: size, weight: weight)
        lbl.textColor = color
        lbl.isBezeled = false
        lbl.drawsBackground = false
        lbl.isEditable = false
        lbl.isSelectable = false
        return lbl
    }

    private func installGlobalEscMonitor() {
        keyMonitor = NSEvent.addGlobalMonitorForEvents(matching: .keyDown) { [weak self] event in
            guard let self = self else { return }
            if event.keyCode == 53 {
                let now = Date().timeIntervalSince1970
                if now - self.lastEscTime < 0.55 {
                    self.lastEscTime = 0
                    Task { @MainActor in
                        self.onEmergencyStop?()
                    }
                } else {
                    self.lastEscTime = now
                }
            } else if event.keyCode == 49 {
                let mods = event.modifierFlags.intersection([.option, .command, .control, .shift])
                if mods == .option {
                    Task { @MainActor in
                        self.toggleMuteState()
                    }
                }
            }
        }
    }

    private func installPhysicalMouseTakeoverMonitor() {
        guard ProcessInfo.processInfo.environment["SKYDIVE_MOUSE_TAKEOVER"] != "0" else { return }
        mouseMonitor = NSEvent.addGlobalMonitorForEvents(
            matching: [.mouseMoved, .leftMouseDragged, .leftMouseDown, .rightMouseDown]
        ) { [weak self] event in
            let tag = event.cgEvent?.getIntegerValueField(.eventSourceUserData) ?? 0
            if tag == OverlayHUD.aiEventTag {
                return
            }
            let type = event.type
            let loc = NSEvent.mouseLocation
            Task { @MainActor [weak self] in
                self?.handlePossibleHumanMouseEvent(type: type, location: loc)
            }
        }
    }

    func markSyntheticActivity() {
        lastSyntheticEventTime = Date().timeIntervalSince1970
    }

    nonisolated static func shouldTriggerMouseTakeover(
        isAIRunningTask: Bool,
        isEnabled: Bool,
        isClick: Bool,
        now: TimeInterval,
        taskStartedTs: TimeInterval,
        lastSyntheticEventTime: TimeInterval,
        lastTakeoverFireTs: TimeInterval,
        inPanel: Bool,
        accumulatedMove: CGFloat,
        moveThreshold: CGFloat = 75.0,
        submitGraceSec: TimeInterval = 1.5,
        activeControlWindowSec: TimeInterval = 2.5
    ) -> Bool {
        guard isAIRunningTask && isEnabled else {
            return false
        }
        if now - lastTakeoverFireTs < 1.0 {
            return false
        }
        if now - taskStartedTs < submitGraceSec {
            return false
        }
        if now - lastSyntheticEventTime < 0.06 {
            return false
        }
        let aiActivelyControlling = lastSyntheticEventTime > taskStartedTs
            && (now - lastSyntheticEventTime) <= activeControlWindowSec
        guard aiActivelyControlling else {
            return false
        }
        if isClick {
            return !inPanel
        }
        return accumulatedMove >= moveThreshold
    }

    private func handlePossibleHumanMouseEvent(type: NSEvent.EventType, location: NSPoint) {
        guard isAIRunningTask && isMouseTakeoverEnabled else {
            humanMoveAccum = 0
            lastHumanMousePt = nil
            return
        }
        let now = Date().timeIntervalSince1970
        let isClick = (type == .leftMouseDown || type == .rightMouseDown)
        let inPanel = panel?.frame.contains(location) ?? false

        if !isClick {
            if now - lastSyntheticEventTime < 0.06 {
                return
            }
            if now - lastHumanMoveTs > 0.45 {
                humanMoveAccum = 0
                lastHumanMousePt = location
                lastHumanMoveTs = now
                return
            }
            if let prev = lastHumanMousePt {
                humanMoveAccum += hypot(location.x - prev.x, location.y - prev.y)
            }
            lastHumanMousePt = location
            lastHumanMoveTs = now
        }

        if OverlayHUD.shouldTriggerMouseTakeover(
            isAIRunningTask: isAIRunningTask,
            isEnabled: isMouseTakeoverEnabled,
            isClick: isClick,
            now: now,
            taskStartedTs: taskStartedTs,
            lastSyntheticEventTime: lastSyntheticEventTime,
            lastTakeoverFireTs: lastTakeoverFireTs,
            inPanel: inPanel,
            accumulatedMove: humanMoveAccum
        ) {
            lastTakeoverFireTs = now
            humanMoveAccum = 0
            lastHumanMousePt = nil
            onPhysicalMouseTakeover?()
        }
    }

    @MainActor
    func applyStoppedUI(_ stopped: Bool) {
        isStopped = stopped
        if stopped {
            stopSpeakingImmediate()
            clearAnnotations()
            hideCursorPill()
            stopButton?.title = "▶ 启动"
            stopButton?.contentTintColor = .systemGreen
            stopMenuItem?.title = "恢复启动收音 (▶ 启动)"
            vadDot?.layer?.backgroundColor = NSColor.systemGray.cgColor
            statusLabel?.stringValue = "Vokie Dive · ⏹ 已停止"
            transcriptLabel?.stringValue = "⏹ 已停止收音与执行（点击右上角「▶ 启动」恢复）"
            transcriptLabel?.textColor = .systemOrange
            refreshStatusBarTitle()
        } else {
            stopButton?.title = "Stop"
            stopButton?.contentTintColor = .systemRed
            stopMenuItem?.title = "停止收音与执行 (Stop)"
            transcriptLabel?.textColor = .systemCyan
            updateTranscript("")
            refreshStatusBarTitle()
        }
    }

    @objc private func handleStopClicked() {
        let targetStopped = !isStopped
        if !targetStopped && isMuted {
            isMuted = false
            muteButton?.title = "Mute"
            muteMenuItem?.state = .off
            onToggleMute?(false)
        }
        applyStoppedUI(targetStopped)
        playFeedbackSound(targetStopped ? "stopped" : "enqueued")
        onSetStopped?(targetStopped)
    }

    @objc private func handleVoiceprintClicked() {
        onToggleVoiceprint?()
    }

    @objc private func handleMuteClicked() {
        toggleMuteState()
    }

    @objc private func handleMenuTogglePanel() {
        togglePanelVisibility()
    }

    @objc private func handleMenuOpenVLMSettings() {
        let ws = ProcessInfo.processInfo.environment["SKYDIVE_ORCHESTRATOR_WS"] ?? "ws://127.0.0.1:18762/host"
        var settingsURLString = "http://127.0.0.1:18762/settings"
        if let comps = URLComponents(string: ws), let host = comps.host {
            let scheme = (comps.scheme == "wss") ? "https" : "http"
            let portPart = comps.port.map { ":\($0)" } ?? ""
            settingsURLString = "\(scheme)://\(host)\(portPart)/settings"
        }
        if let url = URL(string: settingsURLString) {
            VLMSettingsWindow.shared.show(url: url)
        }
    }

    @objc private func handleMenuRequestPermissions() {
        onRequestPermissions?(false)
    }

    @objc private func handleMenuResetAndRequestPermissions() {
        onRequestPermissions?(true)
    }

    private func openPrivacyPane(_ anchor: String) {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(anchor)") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func handleMenuOpenMicPrivacy() {
        openPrivacyPane("Privacy_Microphone")
    }

    @objc private func handleMenuOpenScreenPrivacy() {
        openPrivacyPane("Privacy_ScreenCapture")
    }

    @objc private func handleMenuOpenAXPrivacy() {
        openPrivacyPane("Privacy_Accessibility")
    }

    @objc private func handleMenuOpenSpeechPrivacy() {
        openPrivacyPane("Privacy_SpeechRecognition")
    }

    nonisolated func menuWillOpen(_ menu: NSMenu) {
        Task { @MainActor in
            self.refreshPermissionMenuItems()
        }
    }

    private func refreshPermissionMenuItems(mic: Bool? = nil, screen: Bool? = nil, ax: Bool? = nil) {
        let micOK = mic ?? (AVCaptureDevice.authorizationStatus(for: .audio) == .authorized)
        let screenOK = screen ?? CGPreflightScreenCaptureAccess()
        let axOK = ax ?? AXIsProcessTrusted()
        let speechOK = (SFSpeechRecognizer.authorizationStatus() == .authorized)

        func apply(_ item: NSMenuItem?, label: String, granted: Bool) {
            guard let item else { return }
            item.state = granted ? .on : .off
            item.title = granted ? "\(label)：已授权" : "\(label)：未授权（点击设置）"
        }

        apply(micPermMenuItem, label: "麦克风权限", granted: micOK)
        apply(screenPermMenuItem, label: "录屏权限", granted: screenOK)
        apply(axPermMenuItem, label: "辅助功能权限", granted: axOK)
        apply(speechPermMenuItem, label: "语音识别权限", granted: speechOK)

        let missing = [micOK, screenOK, axOK, speechOK].filter { !$0 }.count
        if missing == 0 {
            permParentMenuItem?.title = "🔐 权限状态（全部已授权 ✓）"
        } else {
            permParentMenuItem?.title = "🔐 权限状态（缺失 \(missing) 项）"
        }
    }

    @objc private func handleMenuToggleCursorless() {
        onToggleCursorless?(!isCursorless)
    }

    @objc private func handleMenuToggleDryRun() {
        onToggleDryRun?(!isDryRun)
    }

    @objc private func handleMenuToggleContinuousExecution() {
        onToggleContinuousExecution?(!isContinuousExecution)
    }

    @objc private func handleMenuToggleMouseTakeover() {
        isMouseTakeoverEnabled.toggle()
        mouseTakeoverMenuItem?.state = isMouseTakeoverEnabled ? .on : .off
        humanMoveAccum = 0
        lastHumanMousePt = nil
    }

    @objc private func handleMenuQuit() {
        NSApplication.shared.terminate(nil)
    }

    @objc private func handleMicPopUpChanged(_ sender: NSPopUpButton) {
        let uid = (sender.selectedItem?.representedObject as? String) ?? ""
        onSelectMicrophone?(uid)
    }

    @objc private func handleMicMenuItemSelected(_ sender: NSMenuItem) {
        let uid = (sender.representedObject as? String) ?? ""
        onSelectMicrophone?(uid)
    }

    @objc private func handleSpeakerMenuItemSelected(_ sender: NSMenuItem) {
        let uid = (sender.representedObject as? String) ?? ""
        onSelectOutputSpeaker?(uid)
    }

    @objc private func handleVoiceEngineMenuItemSelected(_ sender: NSMenuItem) {
        guard let raw = sender.representedObject as? String,
              let mode = VoiceEngineMode.parse(raw) else { return }
        updateVoiceEngineMode(mode)
        onSelectVoiceEngine?(mode)
    }

    private func rebuildVoiceEngineSubmenu() {
        guard let sub = voiceEngineSubmenu else { return }
        sub.removeAllItems()
        let entries: [(VoiceEngineMode, String)] = [
            (.vokie, "☁️ Vokie 云端语音 (QUIC + JEV)"),
            (.localDuplex, "⚡️ 本机全双工语音 (macOS 端侧)")
        ]
        for (mode, title) in entries {
            let item = NSMenuItem(
                title: title,
                action: #selector(handleVoiceEngineMenuItemSelected(_:)),
                keyEquivalent: ""
            )
            item.target = self
            item.representedObject = mode.rawValue
            item.state = (mode == currentVoiceEngineMode) ? .on : .off
            sub.addItem(item)
        }
    }

    func updateVoiceEngineMode(_ mode: VoiceEngineMode) {
        currentVoiceEngineMode = mode
        rebuildVoiceEngineSubmenu()
    }

    func updateOutputSpeakers(_ devices: [AudioOutputDeviceInfo]) {
        guard let sub = speakerSubmenu else { return }
        sub.removeAllItems()
        for dev in devices {
            let item = NSMenuItem(
                title: "🔊 \(dev.name)",
                action: #selector(handleSpeakerMenuItemSelected(_:)),
                keyEquivalent: ""
            )
            item.target = self
            item.representedObject = dev.uid
            item.state = dev.isDefault ? .on : .off
            sub.addItem(item)
        }
    }

    func updateMicrophones(_ devices: [AudioInputDeviceInfo], selectedUID: String) {
        let defaultName = devices.first(where: { $0.isDefault })?.name ?? "无可用设备"
        let hasSelected = !selectedUID.isEmpty && devices.contains(where: { $0.uid == selectedUID })
        let effectiveUID = hasSelected ? selectedUID : ""

        if let pop = micPopUpButton {
            pop.removeAllItems()
            let defaultItem = NSMenuItem(title: "🎙 系统默认 (\(defaultName))", action: nil, keyEquivalent: "")
            defaultItem.representedObject = ""
            pop.menu?.addItem(defaultItem)
            pop.menu?.addItem(NSMenuItem.separator())
            for dev in devices {
                let item = NSMenuItem(title: "🎙 \(dev.name)", action: nil, keyEquivalent: "")
                item.representedObject = dev.uid
                pop.menu?.addItem(item)
            }
            if let matchIdx = pop.itemArray.firstIndex(where: { ($0.representedObject as? String) == effectiveUID }) {
                pop.selectItem(at: matchIdx)
            } else {
                pop.selectItem(at: 0)
            }
        }

        if let sub = micSubmenu {
            sub.removeAllItems()
            let defaultMenu = NSMenuItem(
                title: "🎙 系统默认 (\(defaultName))",
                action: #selector(handleMicMenuItemSelected(_:)),
                keyEquivalent: ""
            )
            defaultMenu.target = self
            defaultMenu.representedObject = ""
            defaultMenu.state = effectiveUID.isEmpty ? .on : .off
            sub.addItem(defaultMenu)
            sub.addItem(NSMenuItem.separator())
            for dev in devices {
                let item = NSMenuItem(
                    title: "🎙 \(dev.name)",
                    action: #selector(handleMicMenuItemSelected(_:)),
                    keyEquivalent: ""
                )
                item.target = self
                item.representedObject = dev.uid
                item.state = (effectiveUID == dev.uid) ? .on : .off
                sub.addItem(item)
            }
        }
    }

    private func toggleMuteState() {
        isMuted.toggle()
        muteButton?.title = isMuted ? "Unmute" : "Mute"
        muteMenuItem?.state = isMuted ? .on : .off
        refreshStatusBarTitle()
        if isMuted {
            stopSpeakingImmediate()
        }
        onToggleMute?(isMuted)
        playFeedbackSound(isMuted ? "stopped" : "enqueued")
    }

    @objc private func handleInputSubmit() {
        if isAIRunningTask {
            return
        }
        let text = inputField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else { return }
        taskStartedTs = Date().timeIntervalSince1970
        humanMoveAccum = 0
        lastHumanMousePt = nil
        inputField.stringValue = ""
        onSubmitInstruction?(text)
    }

    func control(_ control: NSControl, textView: NSTextView, doCommandBy commandSelector: Selector) -> Bool {
        if commandSelector == #selector(NSResponder.insertNewline(_:)) {
            handleInputSubmit()
            return true
        }
        return false
    }

    func updatePermissions(mic: Bool, screen: Bool, ax: Bool) {
        let m = mic ? "✓" : "✗"
        let s = screen ? "✓" : "✗"
        let a = ax ? "✓" : "✗"
        permLabel?.stringValue = "Mic:\(m) Screen:\(s) AX:\(a)"
        permLabel?.textColor = (mic && screen && ax) ? .systemGreen : .systemOrange
        refreshPermissionMenuItems(mic: mic, screen: screen, ax: ax)
    }

    func updateConnectionStatus(_ text: String) {
        statusLabel?.stringValue = text
    }

    func updateVAD(speechProb: Double, inSpeech: Bool) {
        let color: NSColor
        if isStopped {
            color = .systemGray
        } else {
            if inSpeech {
                stopSpeakingImmediate()
            }
            if isMuted {
                color = .systemRed
            } else if inSpeech || speechProb >= 0.5 {
                color = .systemGreen
            } else if isAIRunningTask {
                color = .controlAccentColor
            } else {
                color = .tertiaryLabelColor
            }
        }
        let appearance = panel?.effectiveAppearance ?? NSApp.effectiveAppearance
        appearance.performAsCurrentDrawingAppearance {
            self.vadDot?.layer?.backgroundColor = color.cgColor
            self.vadDot?.layer?.shadowColor = color.cgColor
        }
    }

    func updateTranscript(_ text: String) {
        if isStopped {
            transcriptLabel?.stringValue = "已停止收音与执行"
            transcriptLabel?.textColor = .systemOrange
            return
        }
        if text.isEmpty {
            transcriptLabel?.stringValue = isMuted ? "已静音" : "聆听中..."
            transcriptLabel?.textColor = isMuted ? .systemRed : .secondaryLabelColor
        } else {
            transcriptLabel?.stringValue = text
            transcriptLabel?.textColor = .labelColor
        }
    }

    func updateVoiceprint(enrolled: Bool, armed: Bool) {
        if armed {
            voiceprintButton?.title = "请说话3s"
            voiceprintButton?.contentTintColor = .systemOrange
        } else if enrolled {
            voiceprintButton?.title = "声纹✓"
            voiceprintButton?.contentTintColor = .systemGreen
        } else {
            voiceprintButton?.title = "录声纹"
            voiceprintButton?.contentTintColor = nil
        }
    }

    func releaseKeyFocusForAI() {
        (panel as? KeyableHUDPanel)?.allowKeyFocus = false
        if let p = panel, p.isKeyWindow || p.firstResponder !== p {
            p.makeFirstResponder(nil)
            p.resignKey()
        }
    }

    func updateTasks(
        running: String?,
        stepText: String?,
        queuedCount: Int,
        queuedPreview: [String],
        pendingConfirmation: String? = nil
    ) {
        let wasRunning = isAIRunningTask
        isAIRunningTask = (running != nil)
        if !wasRunning && isAIRunningTask {
            taskStartedTs = Date().timeIntervalSince1970
            humanMoveAccum = 0
            lastHumanMousePt = nil
        }
        (panel as? KeyableHUDPanel)?.allowKeyFocus = !isAIRunningTask
        if isAIRunningTask {
            releaseKeyFocusForAI()
        }
        refreshStatusBarTitle()
        if !isAIRunningTask {
            humanMoveAccum = 0
            lastHumanMousePt = nil
            hideCursorPill()
        }
        if let warn = pendingConfirmation, !warn.isEmpty {
            taskLabel?.stringValue = "待确认: \(warn)"
            taskLabel?.textColor = .systemRed
        } else if let r = running {
            let s = stepText.map { " · \($0)" } ?? ""
            taskLabel?.stringValue = "\(r)\(s)"
            taskLabel?.textColor = .controlAccentColor
        } else {
            taskLabel?.stringValue = "空闲"
            taskLabel?.textColor = .secondaryLabelColor
        }
        let preview = queuedPreview.isEmpty ? "" : " (" + queuedPreview.prefix(2).joined(separator: " → ") + ")"
        queueLabel?.stringValue = "队列 \(queuedCount)\(preview)  ·  Option+Space 静音  ·  动鼠标让权  ·  Esc×2 中断"
    }

    func dodgeIfOverlapping(at cgPoint: CGPoint, duration: Double = 0.90) {
        guard let panel = panel, let primary = NSScreen.screens.first else { return }
        let cocoaPt = NSPoint(x: cgPoint.x, y: primary.frame.height - cgPoint.y)
        guard panel.frame.insetBy(dx: -18, dy: -18).contains(cocoaPt) else { return }

        dodgeRestoreWorkItem?.cancel()
        panel.ignoresMouseEvents = true
        panel.alphaValue = 0.18

        let work = DispatchWorkItem { [weak panel] in
            panel?.ignoresMouseEvents = false
            panel?.alphaValue = 1.0
        }
        dodgeRestoreWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + duration, execute: work)
    }

    func updateCursorPill(at cgPoint: CGPoint, label: String?) {
        guard let label = label, !label.isEmpty,
              let primary = NSScreen.screens.first else {
            return
        }
        let pillW: CGFloat = 176
        let pillH: CGFloat = 26
        let visible = primary.visibleFrame
        let rawX = cgPoint.x + 18
        let rawCocoaY = (primary.frame.height - cgPoint.y) - 32
        let clampedX = max(visible.minX + 6, min(visible.maxX - pillW - 6, rawX))
        let clampedY = max(visible.minY + 6, min(visible.maxY - pillH - 6, rawCocoaY))

        if cursorPillWindow == nil {
            let win = NSWindow(
                contentRect: NSRect(x: clampedX, y: clampedY, width: pillW, height: pillH),
                styleMask: .borderless,
                backing: .buffered,
                defer: false
            )
            win.level = .screenSaver
            win.sharingType = .none
            win.isOpaque = false
            win.backgroundColor = .clear
            win.ignoresMouseEvents = true
            win.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

            let bg = NSView(frame: NSRect(x: 0, y: 0, width: pillW, height: pillH))
            bg.wantsLayer = true
            bg.layer?.cornerRadius = 13
            bg.layer?.backgroundColor = NSColor(calibratedWhite: 0.08, alpha: 0.88).cgColor
            bg.layer?.borderWidth = 1.5
            bg.layer?.borderColor = NSColor.systemCyan.withAlphaComponent(0.85).cgColor

            let lbl = makeLabel("✦ \(label)", size: 11, weight: .semibold, color: .white)
            lbl.frame = NSRect(x: 10, y: 4, width: pillW - 20, height: 17)
            lbl.lineBreakMode = .byTruncatingTail
            bg.addSubview(lbl)
            win.contentView = bg

            cursorPillWindow = win
            cursorPillLabel = lbl
        } else {
            cursorPillLabel?.stringValue = "✦ \(label)"
            cursorPillWindow?.setFrameOrigin(NSPoint(x: clampedX, y: clampedY))
        }
        cursorPillWindow?.orderFrontRegardless()
    }

    func hideCursorPill() {
        cursorPillWindow?.orderOut(nil)
    }

    func showAnnotation(
        el: UIElement?,
        normX: Double?,
        normY: Double?,
        captureRect: CGRect,
        label: String,
        style: String = "circle",
        duration: Double = 4.5
    ) {
        guard let primary = NSScreen.screens.first else { return }
        let targetW: CGFloat = el.map { max(36.0, CGFloat($0.w) / 1000.0 * captureRect.width + 14.0) } ?? 56.0
        let targetH: CGFloat = el.map { max(36.0, CGFloat($0.h) / 1000.0 * captureRect.height + 14.0) } ?? 56.0
        let nx = el.map { Double($0.x) } ?? (normX ?? 500.0)
        let ny = el.map { Double($0.y) } ?? (normY ?? 500.0)
        let cgCenterX = captureRect.origin.x + CGFloat(nx) / 1000.0 * captureRect.width
        let cgCenterY = captureRect.origin.y + CGFloat(ny) / 1000.0 * captureRect.height

        let badgeH: CGFloat = 28
        let gap: CGFloat = 8
        let winW = max(targetW, min(260.0, CGFloat(label.count * 14 + 44)))
        let winH = targetH + badgeH + gap + 8
        let cgLeft = cgCenterX - winW / 2.0
        let cgTop = cgCenterY - targetH / 2.0 - badgeH - gap
        let cocoaY = primary.frame.height - (cgTop + winH)

        let win = NSWindow(
            contentRect: NSRect(x: cgLeft, y: cocoaY, width: winW, height: winH),
            styleMask: .borderless,
            backing: .buffered,
            defer: false
        )
        win.level = .screenSaver
        win.isOpaque = false
        win.backgroundColor = .clear
        win.ignoresMouseEvents = true
        win.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let root = NSView(frame: NSRect(x: 0, y: 0, width: winW, height: winH))
        let ringView = NSView(frame: NSRect(x: (winW - targetW) / 2.0, y: 4, width: targetW, height: targetH))
        ringView.wantsLayer = true
        ringView.layer?.cornerRadius = (style == "box") ? 8.0 : min(targetW, targetH) / 2.0
        ringView.layer?.borderWidth = 3.5
        ringView.layer?.borderColor = NSColor.systemGreen.cgColor
        ringView.layer?.backgroundColor = NSColor.systemGreen.withAlphaComponent(0.14).cgColor
        root.addSubview(ringView)

        let badge = NSView(frame: NSRect(x: 4, y: targetH + gap + 2, width: winW - 8, height: badgeH))
        badge.wantsLayer = true
        badge.layer?.cornerRadius = 10
        badge.layer?.backgroundColor = NSColor(calibratedRed: 0.05, green: 0.42, blue: 0.25, alpha: 0.94).cgColor
        badge.layer?.borderWidth = 1.5
        badge.layer?.borderColor = NSColor.systemGreen.cgColor

        let lbl = makeLabel("👉 \(label)", size: 12, weight: .bold, color: .white)
        lbl.alignment = .center
        lbl.frame = NSRect(x: 8, y: 5, width: badge.frame.width - 16, height: 18)
        lbl.lineBreakMode = .byTruncatingTail
        badge.addSubview(lbl)
        root.addSubview(badge)

        win.contentView = root
        win.orderFrontRegardless()
        annotationWindows.append(win)

        DispatchQueue.main.asyncAfter(deadline: .now() + max(1.0, min(12.0, duration))) { [weak self, weak win] in
            win?.orderOut(nil)
            if let win = win {
                self?.annotationWindows.removeAll(where: { $0 === win })
            }
        }
    }

    func clearAnnotations() {
        for win in annotationWindows {
            win.orderOut(nil)
        }
        annotationWindows.removeAll()
    }

    func speakShort(_ text: String) {
        guard ProcessInfo.processInfo.environment["SKYDIVE_VOICE_FEEDBACK"] != "0" else { return }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !isMuted else { return }
        if speechSynth.isSpeaking {
            speechSynth.stopSpeaking(at: .immediate)
        }
        let utt = AVSpeechUtterance(string: String(trimmed.prefix(36)))
        utt.voice = AVSpeechSynthesisVoice(language: "zh-CN")
        utt.rate = 0.54
        utt.volume = 0.72
        speechSynth.speak(utt)
    }

    func stopSpeakingImmediate() {
        if speechSynth.isSpeaking {
            speechSynth.stopSpeaking(at: .immediate)
        }
    }

    func playFeedbackSound(_ kind: String) {
        if ProcessInfo.processInfo.environment["SKYDIVE_SOUND_FEEDBACK"] == "0" {
            return
        }
        let soundFile: String
        let vol: Float
        switch kind {
        case "enqueued":
            soundFile = "Tink"
            vol = 0.30
        case "done", "enrolled":
            soundFile = "Glass"
            vol = 0.35
        case "confirm":
            soundFile = "Basso"
            vol = 0.45
        default:
            soundFile = "Pop"
            vol = 0.35
        }
        let player: AVAudioPlayer?
        if let cached = feedbackPlayers[soundFile] {
            player = cached
        } else {
            let url = URL(fileURLWithPath: "/System/Library/Sounds/\(soundFile).aiff")
            if let created = try? AVAudioPlayer(contentsOf: url) {
                created.prepareToPlay()
                feedbackPlayers[soundFile] = created
                player = created
            } else {
                player = nil
            }
        }
        if let player {
            player.volume = vol
            player.currentTime = 0
            player.play()
        }
    }

    func flashElementBox(_ el: UIElement, captureRect: CGRect, isWarning: Bool, duration: Double = 0.22) {
        guard let primary = NSScreen.screens.first else { return }
        let boxW = max(18.0, CGFloat(el.w) / 1000.0 * captureRect.width)
        let boxH = max(18.0, CGFloat(el.h) / 1000.0 * captureRect.height)
        let cgLeft = captureRect.origin.x + CGFloat(el.x) / 1000.0 * captureRect.width - boxW / 2.0
        let cgTop = captureRect.origin.y + CGFloat(el.y) / 1000.0 * captureRect.height - boxH / 2.0
        let cocoaY = primary.frame.height - (cgTop + boxH)

        let win = NSWindow(
            contentRect: NSRect(x: cgLeft, y: cocoaY, width: boxW, height: boxH),
            styleMask: .borderless,
            backing: .buffered,
            defer: false
        )
        win.level = .screenSaver
        win.isOpaque = false
        win.backgroundColor = .clear
        win.ignoresMouseEvents = true
        win.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let view = NSView(frame: NSRect(x: 0, y: 0, width: boxW, height: boxH))
        view.wantsLayer = true
        view.layer?.cornerRadius = 6
        view.layer?.borderWidth = isWarning ? 3.0 : 2.5
        let color: NSColor = isWarning ? .systemRed : .systemCyan
        view.layer?.borderColor = color.cgColor
        view.layer?.backgroundColor = color.withAlphaComponent(0.16).cgColor
        win.contentView = view
        win.orderFrontRegardless()

        DispatchQueue.main.asyncAfter(deadline: .now() + duration) {
            win.orderOut(nil)
        }
    }

    func flashClickIndicator(at cgPoint: CGPoint) {
        guard let primary = NSScreen.screens.first else { return }
        let radius: CGFloat = 22
        let cocoaX = cgPoint.x - radius
        let cocoaY = (primary.frame.height - cgPoint.y) - radius

        let win = NSWindow(
            contentRect: NSRect(x: cocoaX, y: cocoaY, width: radius * 2, height: radius * 2),
            styleMask: .borderless,
            backing: .buffered,
            defer: false
        )
        win.level = .screenSaver
        win.isOpaque = false
        win.backgroundColor = .clear
        win.ignoresMouseEvents = true
        win.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let ring = NSView(frame: NSRect(x: 0, y: 0, width: radius * 2, height: radius * 2))
        ring.wantsLayer = true
        ring.layer?.cornerRadius = radius
        ring.layer?.borderWidth = 3
        ring.layer?.borderColor = NSColor.systemOrange.cgColor
        ring.layer?.backgroundColor = NSColor.systemOrange.withAlphaComponent(0.25).cgColor
        win.contentView = ring
        win.orderFrontRegardless()

        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
            win.orderOut(nil)
        }
    }
}
