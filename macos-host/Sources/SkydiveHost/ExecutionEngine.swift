import Foundation
import FlashCUAEngine

enum ExecutionEngineMode: String, CaseIterable, Sendable {
    case classic = "classic"
    case flashcua = "flashcua"

    static let defaultsKey = "skydive.executionEngineMode"

    static func parse(_ raw: String?) -> ExecutionEngineMode? {
        guard let norm = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
              !norm.isEmpty else {
            return nil
        }
        switch norm {
        case "flashcua", "flash", "ril", "live":
            return .flashcua
        case "classic", "vokie", "som", "default":
            return .classic
        default:
            return nil
        }
    }

    static func resolveInitial() -> ExecutionEngineMode {
        if let env = parse(ProcessInfo.processInfo.environment["SKYDIVE_EXECUTION_ENGINE"]) {
            return env
        }
        if let stored = parse(UserDefaults.standard.string(forKey: defaultsKey)) {
            return stored
        }
        return .classic
    }

    var displayName: String {
        switch self {
        case .classic: return "Vokie Dive 原生 (Classic)"
        case .flashcua: return "FlashCUA (RIL/QUIC)"
        }
    }
}

/// Coordinates exclusive lifecycle handoff between Classic (`ScreenObserver` + `ActionExecutor`)
/// and FlashCUA (`FlashCUAEngine`). Keeps both engines strictly decoupled while sharing one HUD & SpeechEngine.
@MainActor
final class ExecutionEngineRouter {
    private(set) var currentMode: ExecutionEngineMode
    private(set) var flashConfig: FlashCUARuntimeConfig

    init(initialMode: ExecutionEngineMode = .resolveInitial()) {
        self.currentMode = initialMode
        self.flashConfig = FlashCUARuntimeConfig.loadFallbackEndpointJSON()
        wireFlashHooks()
    }

    private func wireFlashHooks() {
        FlashCUAEngine.shared.onSyntheticActivity = {
            OverlayHUD.shared.markSyntheticActivity()
        }
        FlashCUAEngine.shared.onBeforeAct = { _, pts in
            Task { @MainActor in
                OverlayHUD.shared.releaseKeyFocusForAI()
                if let p = pts.first {
                    OverlayHUD.shared.dodgeIfOverlapping(at: p)
                }
            }
        }
    }

    func updateFlashConfig(_ dict: [String: Any], applyIfActive: Bool = true) async {
        flashConfig = FlashCUARuntimeConfig.fromDictionary(dict, fallback: flashConfig)
        if applyIfActive && currentMode == .flashcua {
            await FlashCUAEngine.shared.applyConfig(flashConfig)
        }
    }

    func setDryRun(_ enabled: Bool) {
        flashConfig.dryRun = enabled
        if currentMode == .flashcua {
            FlashCUAEngine.shared.setDryRun(enabled)
        }
    }

    func persistMode(_ mode: ExecutionEngineMode) {
        UserDefaults.standard.set(mode.rawValue, forKey: ExecutionEngineMode.defaultsKey)
    }

    func startInitial(isStopped: Bool) async {
        OverlayHUD.shared.updateExecutionEngineMode(currentMode)
        if currentMode == .flashcua {
            ScreenObserver.shared.setPreindexSuppressed(true)
            ScreenObserver.shared.stopLiveStream()
            if !isStopped {
                await FlashCUAEngine.shared.activate(config: flashConfig)
            }
        } else {
            ScreenObserver.shared.setPreindexSuppressed(false)
            if !isStopped && ScreenObserver.shared.hasScreenCapturePermission() {
                await ScreenObserver.shared.startLiveStream()
            }
        }
    }

    func switchEngine(to target: ExecutionEngineMode, isStopped: Bool) async {
        guard target != currentMode else {
            OverlayHUD.shared.updateExecutionEngineMode(target)
            return
        }
        currentMode = target
        persistMode(target)
        OverlayHUD.shared.updateExecutionEngineMode(target)

        if target == .flashcua {
            ActionExecutor.shared.cancelActiveExecutionAndReleaseInputs()
            OverlayHUD.shared.clearAnnotations()
            OverlayHUD.shared.hideCursorPill()
            ScreenObserver.shared.setPreindexSuppressed(true)
            ScreenObserver.shared.stopLiveStream()
            if !isStopped {
                await FlashCUAEngine.shared.activate(config: flashConfig)
            } else {
                OverlayHUD.shared.updateConnectionStatus("Vokie Dive · FlashCUA (已停止)")
            }
        } else {
            FlashCUAEngine.shared.deactivate()
            ScreenObserver.shared.setPreindexSuppressed(false)
            if !isStopped && ScreenObserver.shared.hasScreenCapturePermission() {
                await ScreenObserver.shared.startLiveStream()
            }
            OverlayHUD.shared.updateConnectionStatus("Vokie Dive · Classic")
        }
    }

    func handleStoppedChanged(_ stopped: Bool) async {
        if currentMode == .flashcua {
            if stopped {
                FlashCUAEngine.shared.deactivate()
            } else {
                await FlashCUAEngine.shared.activate(config: flashConfig)
            }
        } else {
            if !stopped && ScreenObserver.shared.hasScreenCapturePermission() {
                await ScreenObserver.shared.startLiveStream()
            }
        }
    }
}
