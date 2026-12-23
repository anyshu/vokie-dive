import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

final class ActionExecutor {
    static let shared = ActionExecutor()

    private let cancelLock = NSLock()
    private var _cancelGen: UInt64 = 0
    private var _isMouseDown = false

    private init() {}

    private func currentCancelGen() -> UInt64 {
        cancelLock.lock()
        defer { cancelLock.unlock() }
        return _cancelGen
    }

    private func isCancelled(since gen: UInt64) -> Bool {
        cancelLock.lock()
        defer { cancelLock.unlock() }
        return _cancelGen != gen
    }

    private func setMouseDown(_ down: Bool) {
        cancelLock.lock()
        _isMouseDown = down
        cancelLock.unlock()
    }

    private func consumeMouseDownIfHeld() -> Bool {
        cancelLock.lock()
        defer { cancelLock.unlock() }
        let wasDown = _isMouseDown
        _isMouseDown = false
        return wasDown
    }

    private func abortedResult() -> [String: Any] {
        return ["ok": false, "error": "aborted"]
    }

    func cancelActiveExecutionAndReleaseInputs() {
        let shouldReleaseMouse: Bool = {
            cancelLock.lock()
            defer { cancelLock.unlock() }
            _cancelGen &+= 1
            let wasDown = _isMouseDown
            _isMouseDown = false
            return wasDown
        }()

        let src = makeAIEventSource()
        if shouldReleaseMouse {
            let loc = CGEvent(source: nil)?.location ?? .zero
            let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: loc, mouseButton: .left)
            postAIEvent(up)
        }
        if let flagsEv = CGEvent(keyboardEventSource: src, virtualKey: 55, keyDown: false) {
            flagsEv.type = .flagsChanged
            flagsEv.flags = []
            postAIEvent(flagsEv)
        }
    }

    func hasAccessibilityPermission() -> Bool {
        return AXIsProcessTrusted()
    }

    func requestAccessibilityPermission() {
        let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
        _ = AXIsProcessTrustedWithOptions(opts)
    }

    func normalizedToScreenPoint(x: Double, y: Double) -> CGPoint {
        let rect = ScreenObserver.shared.latestCaptureRect
        let px = rect.origin.x + max(0.0, min(1000.0, x)) / 1000.0 * rect.width
        let py = rect.origin.y + max(0.0, min(1000.0, y)) / 1000.0 * rect.height
        return CGPoint(x: px, y: py)
    }

    private func makeAIEventSource() -> CGEventSource? {
        let src = CGEventSource(stateID: .hidSystemState)
        src?.userData = OverlayHUD.aiEventTag
        return src
    }

    private func postAIEvent(_ event: CGEvent?) {
        guard let ev = event else { return }
        ev.setIntegerValueField(.eventSourceUserData, value: OverlayHUD.aiEventTag)
        Task { @MainActor in
            OverlayHUD.shared.markSyntheticActivity()
        }
        ev.post(tap: .cghidEventTap)
    }

    func execute(_ actionDict: [String: Any]) async -> [String: Any] {
        guard let action = actionDict["action"] as? String else {
            return ["ok": false, "error": "Missing action field"]
        }
        ScreenObserver.shared.beginAction()
        defer { ScreenObserver.shared.endAction() }

        let waitSettle = (actionDict["wait_settle"] as? Bool) ?? false
        let hasTargetID = numberValue(actionDict["id"]) != nil
        let requiresFreshObservation = (
            action == "click_id"
            || action == "click_text"
            || action == "click"
            || action == "right_click"
            || action == "drag"
            || (action == "type_text" && hasTargetID)
        )
        if requiresFreshObservation && (actionDict["allow_stale"] as? Bool) != true {
            let check = ScreenObserver.shared.validateLiveActionTarget()
            if !check.valid {
                return [
                    "ok": false,
                    "error": check.reason ?? "stale_observation",
                    "stale_observation": true
                ]
            }
        }

        let result: [String: Any]

        switch action {
        case "open_app":
            let rawName = (actionDict["name"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            result = await openApp(name: rawName, waitSettle: waitSettle)

        case "open_url":
            let url = (actionDict["url"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            result = await openURL(url, waitSettle: waitSettle)

        case "click":
            let x = numberValue(actionDict["x"]) ?? 500.0
            let y = numberValue(actionDict["y"]) ?? 500.0
            let count = Int(numberValue(actionDict["count"]) ?? 1.0)
            result = await clickNormalized(x: x, y: y, count: max(1, min(3, count)), waitSettle: waitSettle, pillText: "点击")

        case "click_id":
            guard let idVal = numberValue(actionDict["id"]) else {
                return ["ok": false, "error": "Missing id for click_id"]
            }
            let count = Int(numberValue(actionDict["count"]) ?? 1.0)
            let cursorless = (actionDict["cursorless"] as? Bool) ?? false
            let preferAX = (actionDict["prefer_ax"] as? Bool) ?? (ProcessInfo.processInfo.environment["SKYDIVE_PREFER_AX_PRESS"] == "1")
            result = await clickByID(Int(idVal), count: max(1, min(3, count)), waitSettle: waitSettle, preferAX: preferAX, cursorless: cursorless)

        case "click_text":
            let query = (actionDict["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let index = Int(numberValue(actionDict["index"]) ?? 0.0)
            result = await clickText(query: query, index: max(0, index), waitSettle: waitSettle)

        case "hover":
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let x = numberValue(actionDict["x"])
            let y = numberValue(actionDict["y"])
            let durationMs = Int(numberValue(actionDict["duration_ms"]) ?? 220.0)
            result = await hoverTarget(targetID: targetID, x: x, y: y, durationMs: max(60, min(1500, durationMs)), waitSettle: waitSettle)

        case "right_click":
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let x = numberValue(actionDict["x"])
            let y = numberValue(actionDict["y"])
            result = await rightClickTarget(targetID: targetID, x: x, y: y, waitSettle: waitSettle)

        case "drag":
            let x1 = numberValue(actionDict["x1"]) ?? 500.0
            let y1 = numberValue(actionDict["y1"]) ?? 500.0
            let x2 = numberValue(actionDict["x2"]) ?? 500.0
            let y2 = numberValue(actionDict["y2"]) ?? 500.0
            result = await dragNormalized(x1: x1, y1: y1, x2: x2, y2: y2, waitSettle: waitSettle)

        case "annotate":
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let x = numberValue(actionDict["x"])
            let y = numberValue(actionDict["y"])
            let label = (actionDict["label"] as? String ?? "在这里").trimmingCharacters(in: .whitespacesAndNewlines)
            let style = (actionDict["style"] as? String ?? "circle").trimmingCharacters(in: .whitespacesAndNewlines)
            let duration = numberValue(actionDict["duration"]) ?? 4.5
            result = await annotateTarget(targetID: targetID, x: x, y: y, label: label, style: style, duration: duration)

        case "type_text":
            let text = actionDict["text"] as? String ?? ""
            let submit = (actionDict["submit"] as? Bool) ?? false
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let replaceExplicit = actionDict["replace"] as? Bool
            let cursorless = (actionDict["cursorless"] as? Bool) ?? false
            let allowSecure = (actionDict["allow_secure"] as? Bool) ?? false
            let expectedPID = numberValue(actionDict["expected_pid"]).map { pid_t(Int($0)) }
            result = await typeText(text: text, submit: submit, targetID: targetID, replaceExplicit: replaceExplicit, cursorless: cursorless, waitSettle: waitSettle, allowSecure: allowSecure, expectedPID: expectedPID)

        case "hotkey":
            let keys = actionDict["keys"] as? [String] ?? []
            result = await sendHotkey(keys: keys, waitSettle: waitSettle)

        case "scroll":
            let dy = Int32(numberValue(actionDict["dy"]) ?? -300.0)
            let dx = Int32(numberValue(actionDict["dx"]) ?? 0.0)
            result = scroll(dx: dx, dy: dy)

        case "scroll_until":
            let query = (actionDict["query"] as? String ?? actionDict["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let direction = (actionDict["direction"] as? String ?? "down").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            let amount = Int32(max(120, min(1200, Int(numberValue(actionDict["amount"]) ?? 420.0))))
            let maxScrolls = max(1, min(12, Int(numberValue(actionDict["max_scrolls"]) ?? 6.0)))
            result = await scrollUntil(query: query, direction: direction, amount: amount, maxScrolls: maxScrolls)

        case "system_volume":
            let mute = actionDict["mute"] as? Bool
            let delta = numberValue(actionDict["delta"]).map { Int($0.rounded()) }
            result = await setSystemVolume(delta: delta, mute: mute)

        case "window_tile":
            let layout = (actionDict["layout"] as? String ?? "maximize").trimmingCharacters(in: .whitespacesAndNewlines)
            result = await tileFrontmostWindow(layout: layout, waitSettle: waitSettle)

        case "wait":
            let secs = min(5.0, max(0.1, numberValue(actionDict["seconds"]) ?? 1.0))
            try? await Task.sleep(nanoseconds: UInt64(secs * 1_000_000_000))
            result = ["ok": true, "detail": "waited \(secs)s"]

        case "done":
            result = ["ok": true, "detail": actionDict["summary"] as? String ?? "done"]

        default:
            result = ["ok": false, "error": "Unsupported action: \(action)"]
        }

        let mutatingActions: Set<String> = [
            "open_app", "open_url", "click", "click_id", "click_text",
            "hover", "right_click", "drag", "type_text", "hotkey",
            "scroll", "scroll_until", "system_volume", "window_tile"
        ]
        if mutatingActions.contains(action) {
            ScreenObserver.shared.invalidateObservationCache()
        }
        return result
    }

    private func numberValue(_ val: Any?) -> Double? {
        if let d = val as? Double { return d }
        if let i = val as? Int { return Double(i) }
        if let s = val as? String, let d = Double(s) { return d }
        return nil
    }

    private func stripAppModifiers(_ raw: String) -> String {
        var cur = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let prefixes = [
            "本机上的", "本机的", "本机", "本地上的", "本地的", "本地",
            "电脑版的", "电脑版", "桌面版的", "桌面版", "客户端的", "客户端",
            "系统的", "系统", "自带的", "自带"
        ]
        let suffixes = ["客户端", "桌面版", "电脑版", "应用", "软件", "app", "APP"]
        var changed = true
        while changed {
            changed = false
            for p in prefixes {
                if cur.hasPrefix(p) {
                    cur = String(cur.dropFirst(p.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                    changed = true
                }
            }
            for s in suffixes {
                if cur.hasSuffix(s) && cur.count > s.count {
                    cur = String(cur.dropLast(s.count)).trimmingCharacters(in: .whitespacesAndNewlines)
                    changed = true
                }
            }
        }
        return cur.isEmpty ? raw.trimmingCharacters(in: .whitespacesAndNewlines) : cur
    }

    private func isAppAlreadyFrontmost(names: [String], bundlePath: String? = nil) -> Bool {
        guard let front = NSWorkspace.shared.frontmostApplication else { return false }
        if let bp = bundlePath, !bp.isEmpty, front.bundleURL?.path == bp {
            return true
        }
        let frontName = (front.localizedName ?? "").trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let frontBundleName = front.bundleURL?.deletingPathExtension().lastPathComponent
            .trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
        for raw in names {
            let cand = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            guard !cand.isEmpty else { continue }
            if cand == frontName || cand == frontBundleName {
                return true
            }
        }
        return false
    }

    private func openApp(name: String, waitSettle: Bool = false) async -> [String: Any] {
        let cleanedName = stripAppModifiers(name)
        let lower = cleanedName.lowercased()

        // Smart alias handling
        if lower.contains("网易") || lower.contains("netease") {
            if let resolved = SpeechContextCatalog.resolveApp(named: "网易云音乐")
                ?? SpeechContextCatalog.resolveApp(named: "NeteaseMusic") {
                if isAppAlreadyFrontmost(names: [resolved.displayName, "NeteaseMusic", "网易云音乐"], bundlePath: resolved.bundlePath) {
                    return ["ok": true, "detail": "already_frontmost(\(resolved.displayName))", "settled": true]
                }
                return await runOpenProcess(
                    args: ["-a", resolved.bundlePath],
                    minWaitMs: 350,
                    maxWaitMs: 1600,
                    waitSettle: waitSettle,
                    label: "open_app(\(resolved.displayName))",
                    expectedAppNames: [resolved.displayName, "NeteaseMusic", "网易云音乐"]
                )
            }
            for candidatePath in ["/Applications/NeteaseMusic.app", NSHomeDirectory() + "/Applications/NeteaseMusic.app"] {
                if FileManager.default.fileExists(atPath: candidatePath) {
                    if isAppAlreadyFrontmost(names: ["NeteaseMusic", "网易云音乐"], bundlePath: candidatePath) {
                        return ["ok": true, "detail": "already_frontmost(NeteaseMusic)", "settled": true]
                    }
                    return await runOpenProcess(
                        args: ["-a", candidatePath],
                        minWaitMs: 350,
                        maxWaitMs: 1600,
                        waitSettle: waitSettle,
                        label: "open_app(NeteaseMusic)",
                        expectedAppNames: ["NeteaseMusic", "网易云音乐"]
                    )
                }
            }
            return await openURL("https://music.163.com", waitSettle: waitSettle)
        }

        if lower == "浏览器" || lower == "browser" || lower == "chrome" || lower == "谷歌浏览器" {
            if let resolved = SpeechContextCatalog.resolveApp(named: "Google Chrome")
                ?? SpeechContextCatalog.resolveApp(named: "Safari") {
                if isAppAlreadyFrontmost(names: [resolved.displayName], bundlePath: resolved.bundlePath) {
                    return ["ok": true, "detail": "already_frontmost(\(resolved.displayName))", "settled": true]
                }
                return await runOpenProcess(
                    args: ["-a", resolved.bundlePath],
                    minWaitMs: 350,
                    maxWaitMs: 1600,
                    waitSettle: waitSettle,
                    label: "open_app(\(resolved.displayName))",
                    expectedAppNames: [resolved.displayName]
                )
            }
            if isAppAlreadyFrontmost(names: ["Safari"]) {
                return ["ok": true, "detail": "already_frontmost(Safari)", "settled": true]
            }
            return await runOpenProcess(
                args: ["-a", "Safari"],
                minWaitMs: 350,
                maxWaitMs: 1600,
                waitSettle: waitSettle,
                label: "open_app(Safari)",
                expectedAppNames: ["Safari"]
            )
        }

        if let resolved = SpeechContextCatalog.resolveApp(named: cleanedName) {
            if isAppAlreadyFrontmost(names: [resolved.displayName, cleanedName], bundlePath: resolved.bundlePath) {
                return ["ok": true, "detail": "already_frontmost(\(resolved.displayName))", "settled": true]
            }
            return await runOpenProcess(
                args: ["-a", resolved.bundlePath],
                minWaitMs: 350,
                maxWaitMs: 1600,
                waitSettle: waitSettle,
                label: "open_app(\(resolved.displayName))",
                expectedAppNames: [resolved.displayName, cleanedName]
            )
        }

        if isAppAlreadyFrontmost(names: [cleanedName]) {
            return ["ok": true, "detail": "already_frontmost(\(cleanedName))", "settled": true]
        }

        let res = await runOpenProcess(
            args: ["-a", cleanedName],
            minWaitMs: 350,
            maxWaitMs: 1600,
            waitSettle: waitSettle,
            label: "open_app(\(cleanedName))",
            expectedAppNames: [cleanedName]
        )
        if (res["ok"] as? Bool) != true {
            let closest = SpeechContextCatalog.closestAppNames(to: cleanedName, limit: 5)
            let hint = closest.isEmpty ? "none" : closest.joined(separator: ", ")
            return [
                "ok": false,
                "error": "App '\(cleanedName)' not installed. Closest installed apps: [\(hint)]. Do NOT retry '\(cleanedName)'."
            ]
        }
        return res
    }

    private func openURL(_ urlString: String, waitSettle: Bool = false) async -> [String: Any] {
        guard !urlString.isEmpty else {
            return ["ok": false, "error": "Empty URL"]
        }
        let normalized = (urlString.hasPrefix("http://") || urlString.hasPrefix("https://"))
            ? urlString
            : "https://\(urlString)"
        return await runOpenProcess(args: [normalized], minWaitMs: 450, maxWaitMs: 2000, waitSettle: waitSettle, label: "open_url(\(normalized))")
    }

    private func runOpenProcess(
        args: [String],
        minWaitMs: Int,
        maxWaitMs: Int,
        waitSettle: Bool,
        label: String,
        expectedAppNames: [String] = []
    ) async -> [String: Any] {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        proc.arguments = args
        let errPipe = Pipe()
        proc.standardError = errPipe
        do {
            try proc.run()
            proc.waitUntilExit()
            if proc.terminationStatus != 0 {
                let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                let errText = String(data: errData, encoding: .utf8) ?? "open failed"
                return ["ok": false, "error": errText.trimmingCharacters(in: .whitespacesAndNewlines)]
            }
            if !expectedAppNames.isEmpty {
                let deadline = CFAbsoluteTimeGetCurrent() + 1.4
                while CFAbsoluteTimeGetCurrent() < deadline {
                    if isAppAlreadyFrontmost(names: expectedAppNames) {
                        break
                    }
                    try? await Task.sleep(nanoseconds: 80_000_000)
                }
            }
            if waitSettle {
                let settled = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: minWaitMs, maxWaitMs: maxWaitMs)
                return ["ok": true, "detail": label, "settled": settled]
            } else {
                try? await Task.sleep(nanoseconds: UInt64(max(minWaitMs, 800)) * 1_000_000)
                return ["ok": true, "detail": label, "settled": false]
            }
        } catch {
            return ["ok": false, "error": error.localizedDescription]
        }
    }

    @discardableResult
    private func glideCursor(to target: CGPoint, durationMs: Int = 55, pillText: String? = nil, cancelGen: UInt64? = nil) async -> Bool {
        let gen = cancelGen ?? currentCancelGen()
        if isCancelled(since: gen) { return false }
        await MainActor.run {
            OverlayHUD.shared.dodgeIfOverlapping(at: target)
            if let pill = pillText {
                OverlayHUD.shared.updateCursorPill(at: target, label: pill)
            }
        }
        let src = makeAIEventSource()
        let current = CGEvent(source: nil)?.location ?? target
        let dx = target.x - current.x
        let dy = target.y - current.y
        let dist = hypot(dx, dy)
        if dist > 12.0 && durationMs > 0 {
            let steps = 5
            let stepNs = UInt64((Double(durationMs) / Double(steps)) * 1_000_000.0)
            for i in 1...steps {
                if isCancelled(since: gen) { return false }
                let t = Double(i) / Double(steps)
                let eased = 1.0 - pow(1.0 - t, 3.0)
                let pt = CGPoint(x: current.x + dx * eased, y: current.y + dy * eased)
                postAIEvent(CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left))
                if let pill = pillText {
                    await MainActor.run {
                        OverlayHUD.shared.updateCursorPill(at: pt, label: pill)
                    }
                }
                if i < steps {
                    try? await Task.sleep(nanoseconds: stepNs)
                }
            }
        } else {
            if isCancelled(since: gen) { return false }
            postAIEvent(CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: target, mouseButton: .left))
        }
        return !isCancelled(since: gen)
    }

    private func clickNormalized(
        x: Double,
        y: Double,
        count: Int,
        waitSettle: Bool = false,
        pillText: String? = nil,
        cancelGen: UInt64? = nil
    ) async -> [String: Any] {
        let gen = cancelGen ?? currentCancelGen()
        if isCancelled(since: gen) {
            return abortedResult()
        }
        let pt = normalizedToScreenPoint(x: x, y: y)
        await MainActor.run {
            OverlayHUD.shared.dodgeIfOverlapping(at: pt)
            OverlayHUD.shared.flashClickIndicator(at: pt)
        }
        let glided = await glideCursor(to: pt, durationMs: 35, pillText: pillText ?? "点击", cancelGen: gen)
        if !glided || isCancelled(since: gen) {
            return abortedResult()
        }
        let src = makeAIEventSource()
        // Explicit hover settle before click (prevents missed clicks on Chromium/Electron hover-revealed targets)
        postAIEvent(CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left))
        let frontBundle = NSWorkspace.shared.frontmostApplication?.bundleIdentifier?.lowercased() ?? ""
        let isChromiumOrElectron = frontBundle.contains("chrome") || frontBundle.contains("chromium") || frontBundle.contains("edge") || frontBundle.contains("brave") || frontBundle.contains("arc") || frontBundle.contains("dia") || frontBundle.contains("electron") || frontBundle.contains("vscode") || frontBundle.contains("cursor")
        try? await Task.sleep(nanoseconds: isChromiumOrElectron ? 35_000_000 : 14_000_000)
        for clickIdx in 1...count {
            if isCancelled(since: gen) {
                return abortedResult()
            }
            let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left)
            down?.flags = []
            down?.setIntegerValueField(.mouseEventClickState, value: Int64(clickIdx))
            let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left)
            up?.flags = []
            up?.setIntegerValueField(.mouseEventClickState, value: Int64(clickIdx))
            setMouseDown(true)
            postAIEvent(down)
            try? await Task.sleep(nanoseconds: 18_000_000)
            postAIEvent(up)
            setMouseDown(false)
            try? await Task.sleep(nanoseconds: 15_000_000)
        }
        if isCancelled(since: gen) {
            return abortedResult()
        }
        var out: [String: Any] = ["ok": true, "detail": "clicked (\(Int(x)), \(Int(y)))"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 90, maxWaitMs: 450)
        }
        return out
    }

    private func hoverTarget(targetID: Int?, x: Double?, y: Double?, durationMs: Int, waitSettle: Bool) async -> [String: Any] {
        let gen = currentCancelGen()
        let normX: Double
        let normY: Double
        var desc = ""
        if let tid = targetID {
            guard let el = ScreenObserver.shared.latestElement(for: tid) else {
                return ["ok": false, "error": "UI element id \(tid) not found for hover"]
            }
            normX = Double(el.x)
            normY = Double(el.y)
            desc = "#\(tid) \(el.text)"
            let capRect = ScreenObserver.shared.latestCaptureRect
            await MainActor.run {
                OverlayHUD.shared.flashElementBox(el, captureRect: capRect, isWarning: false, duration: 0.25)
            }
        } else if let nx = x, let ny = y {
            normX = nx
            normY = ny
            desc = "(\(Int(nx)), \(Int(ny)))"
        } else {
            return ["ok": false, "error": "hover requires id or x/y"]
        }

        let pt = normalizedToScreenPoint(x: normX, y: normY)
        let glided = await glideCursor(to: pt, durationMs: 60, pillText: "悬停 \(desc)", cancelGen: gen)
        if !glided || isCancelled(since: gen) {
            return abortedResult()
        }
        try? await Task.sleep(nanoseconds: UInt64(durationMs) * 1_000_000)
        if isCancelled(since: gen) {
            return abortedResult()
        }
        var out: [String: Any] = ["ok": true, "detail": "hovered \(desc)"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 100, maxWaitMs: 450)
        }
        return out
    }

    private func rightClickTarget(targetID: Int?, x: Double?, y: Double?, waitSettle: Bool) async -> [String: Any] {
        let gen = currentCancelGen()
        let normX: Double
        let normY: Double
        var desc = ""
        if let tid = targetID {
            guard let el = ScreenObserver.shared.latestElement(for: tid) else {
                return ["ok": false, "error": "UI element id \(tid) not found for right_click"]
            }
            normX = Double(el.x)
            normY = Double(el.y)
            desc = "#\(tid) \(el.text)"
        } else if let nx = x, let ny = y {
            normX = nx
            normY = ny
            desc = "(\(Int(nx)), \(Int(ny)))"
        } else {
            return ["ok": false, "error": "right_click requires id or x/y"]
        }

        let pt = normalizedToScreenPoint(x: normX, y: normY)
        await MainActor.run {
            OverlayHUD.shared.dodgeIfOverlapping(at: pt)
            OverlayHUD.shared.flashClickIndicator(at: pt)
        }
        let glided = await glideCursor(to: pt, durationMs: 50, pillText: "右键 \(desc)", cancelGen: gen)
        if !glided || isCancelled(since: gen) {
            return abortedResult()
        }
        let src = makeAIEventSource()
        let down = CGEvent(mouseEventSource: src, mouseType: .rightMouseDown, mouseCursorPosition: pt, mouseButton: .right)
        let up = CGEvent(mouseEventSource: src, mouseType: .rightMouseUp, mouseCursorPosition: pt, mouseButton: .right)
        postAIEvent(down)
        postAIEvent(up)
        try? await Task.sleep(nanoseconds: 40_000_000)
        var out: [String: Any] = ["ok": true, "detail": "right_clicked \(desc)"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 120, maxWaitMs: 550)
        }
        return out
    }

    private func releaseDraggedMouseIfNeeded(at fallbackPt: CGPoint, source src: CGEventSource?) {
        if consumeMouseDownIfHeld() {
            let loc = CGEvent(source: nil)?.location ?? fallbackPt
            postAIEvent(CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: loc, mouseButton: .left))
        }
    }

    private func dragNormalized(x1: Double, y1: Double, x2: Double, y2: Double, waitSettle: Bool) async -> [String: Any] {
        let gen = currentCancelGen()
        let p1 = normalizedToScreenPoint(x: x1, y: y1)
        let p2 = normalizedToScreenPoint(x: x2, y: y2)
        let glided = await glideCursor(to: p1, durationMs: 45, pillText: "拖拽", cancelGen: gen)
        if !glided || isCancelled(since: gen) {
            return abortedResult()
        }
        let src = makeAIEventSource()
        setMouseDown(true)
        postAIEvent(CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: p1, mouseButton: .left))
        try? await Task.sleep(nanoseconds: 30_000_000)
        if isCancelled(since: gen) {
            releaseDraggedMouseIfNeeded(at: p1, source: src)
            return abortedResult()
        }
        let steps = 8
        for i in 1...steps {
            if isCancelled(since: gen) {
                releaseDraggedMouseIfNeeded(at: p1, source: src)
                return abortedResult()
            }
            let t = Double(i) / Double(steps)
            let cur = CGPoint(x: p1.x + (p2.x - p1.x) * t, y: p1.y + (p2.y - p1.y) * t)
            postAIEvent(CGEvent(mouseEventSource: src, mouseType: .leftMouseDragged, mouseCursorPosition: cur, mouseButton: .left))
            await MainActor.run {
                OverlayHUD.shared.updateCursorPill(at: cur, label: "拖拽中...")
            }
            try? await Task.sleep(nanoseconds: 15_000_000)
        }
        if isCancelled(since: gen) {
            releaseDraggedMouseIfNeeded(at: p2, source: src)
            return abortedResult()
        }
        postAIEvent(CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: p2, mouseButton: .left))
        setMouseDown(false)
        var out: [String: Any] = ["ok": true, "detail": "dragged (\(Int(x1)),\(Int(y1)))->(\(Int(x2)),\(Int(y2)))"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 150, maxWaitMs: 650)
        }
        return out
    }

    private func annotateTarget(
        targetID: Int?,
        x: Double?,
        y: Double?,
        label: String,
        style: String,
        duration: Double
    ) async -> [String: Any] {
        let capRect = ScreenObserver.shared.latestCaptureRect
        let el = targetID.flatMap { ScreenObserver.shared.latestElement(for: $0) }
        if targetID != nil && el == nil && (x == nil || y == nil) {
            return ["ok": false, "error": "UI element id \(targetID!) not found for annotate"]
        }
        let cleanLabel = label.isEmpty ? "看这里" : label
        await MainActor.run {
            OverlayHUD.shared.showAnnotation(
                el: el,
                normX: x,
                normY: y,
                captureRect: capRect,
                label: cleanLabel,
                style: style,
                duration: duration
            )
        }
        return ["ok": true, "detail": "annotated \(cleanLabel)", "settled": true]
    }

    private func clickByID(
        _ targetID: Int,
        count: Int,
        waitSettle: Bool = false,
        preferAX: Bool = false,
        cursorless: Bool = false,
        cancelGen: UInt64? = nil
    ) async -> [String: Any] {
        let gen = cancelGen ?? currentCancelGen()
        if isCancelled(since: gen) {
            return abortedResult()
        }
        let allElements = ScreenObserver.shared.latestUIElements
        var resolvedEl = ScreenObserver.shared.latestElement(for: targetID)
        var healTag: String? = nil
        if resolvedEl == nil && targetID > allElements.count {
            let idStr = "\(targetID)"
            if let matched = allElements.first(where: { $0.text.trimmingCharacters(in: .whitespacesAndNewlines) == idStr }) {
                resolvedEl = matched
                healTag = "healed_text_match(\(targetID)->#\(matched.id))"
            }
        }
        guard let el = resolvedEl else {
            return ["ok": false, "error": "UI element id \(targetID) not found"]
        }
        let effectiveID = el.id
        let healSuffix = healTag.map { " \($0)" } ?? ""
        let capRect = ScreenObserver.shared.latestCaptureRect
        let pt = normalizedToScreenPoint(x: Double(el.x), y: Double(el.y))
        await MainActor.run {
            OverlayHUD.shared.dodgeIfOverlapping(at: pt)
            OverlayHUD.shared.flashElementBox(el, captureRect: capRect, isWarning: false, duration: 0.22)
        }

        let roleAllowedForAX = cursorless || ["button", "link", "menu", "tab", "checkbox", "radio"].contains(el.role)
        if (cursorless || preferAX),
           count == 1,
           roleAllowedForAX,
           let axRef = ScreenObserver.shared.latestAXRef(for: effectiveID) {
            if isCancelled(since: gen) {
                return abortedResult()
            }
            AXUIElementSetMessagingTimeout(axRef, 0.20)
            if AXUIElementPerformAction(axRef, kAXPressAction as CFString) == .success {
                await MainActor.run {
                    OverlayHUD.shared.flashClickIndicator(at: pt)
                    let pillPrefix = cursorless ? "后台直触 " : "直触 "
                    OverlayHUD.shared.updateCursorPill(at: pt, label: pillPrefix + (el.text.isEmpty ? "#\(effectiveID)" : el.text))
                }
                var settled = false
                if waitSettle {
                    settled = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 120, maxWaitMs: 600)
                }
                let detailPrefix = cursorless ? "cursorless_ax_pressed" : "ax_pressed"
                return [
                    "ok": true,
                    "detail": "\(detailPrefix) #\(effectiveID) [\(el.role)] \(el.text)\(healSuffix)",
                    "settled": settled
                ]
            }
        }

        try? await Task.sleep(nanoseconds: 25_000_000)
        if isCancelled(since: gen) {
            return abortedResult()
        }

        if (el.role == "input" || el.role == "search"),
           let axRef = ScreenObserver.shared.latestAXRef(for: effectiveID) {
            AXUIElementSetMessagingTimeout(axRef, 0.20)
            AXUIElementSetAttributeValue(axRef, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        }

        let shortLabel = el.text.isEmpty ? "#\(effectiveID)" : el.text
        let res = await clickNormalized(
            x: Double(el.x),
            y: Double(el.y),
            count: count,
            waitSettle: waitSettle,
            pillText: "点击 \(shortLabel)",
            cancelGen: gen
        )
        if (res["ok"] as? Bool) == true {
            return [
                "ok": true,
                "detail": "clicked #\(effectiveID) [\(el.role)] \(el.text)\(healSuffix)",
                "settled": res["settled"] ?? false
            ]
        }
        return res
    }

    private func clickText(query: String, index: Int, waitSettle: Bool = false) async -> [String: Any] {
        guard !query.isEmpty else {
            return ["ok": false, "error": "Empty click_text query"]
        }
        let qLower = query.lowercased()
        func rankMatches(_ raw: [UIElement]) -> [UIElement] {
            return raw.sorted { a, b in
                let ta = a.text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let tb = b.text.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                let exactA = (ta == qLower) ? 0 : 1
                let exactB = (tb == qLower) ? 0 : 1
                if exactA != exactB { return exactA < exactB }
                let prefixA = ta.hasPrefix(qLower) ? 0 : 1
                let prefixB = tb.hasPrefix(qLower) ? 0 : 1
                if prefixA != prefixB { return prefixA < prefixB }
                if ta.count != tb.count { return ta.count < tb.count }
                return a.y < b.y
            }
        }
        let interactiveMatches = ScreenObserver.shared.latestUIElements.filter {
            ScreenObserver.isInteractiveAX($0) && $0.text.localizedCaseInsensitiveContains(query)
        }
        let matches: [UIElement]
        if !interactiveMatches.isEmpty {
            matches = rankMatches(interactiveMatches)
        } else {
            let fallbackUI = ScreenObserver.shared.latestUIElements.filter { $0.text.localizedCaseInsensitiveContains(query) }
            if !fallbackUI.isEmpty {
                matches = rankMatches(fallbackUI)
            } else {
                let ocrMatches = ScreenObserver.shared.latestOCRElements.filter { $0.text.localizedCaseInsensitiveContains(query) }
                matches = rankMatches(ocrMatches)
            }
        }
        guard !matches.isEmpty else {
            return ["ok": false, "error": "UI text not found: \(query)"]
        }
        let chosen = matches[min(index, matches.count - 1)]
        return await clickNormalized(x: Double(chosen.x), y: Double(chosen.y), count: 1, waitSettle: waitSettle, pillText: "点击 \(chosen.text)")
    }

    private func restoreClipboardIfUnchanged(_ pbInfo: (prev: String?, changeCount: Int)) {
        guard let prev = pbInfo.prev else { return }
        let expectedChangeCount = pbInfo.changeCount
        Task { @MainActor in
            let pb = NSPasteboard.general
            if pb.changeCount == expectedChangeCount {
                pb.clearContents()
                pb.setString(prev, forType: .string)
            }
        }
    }

    private func postModifierCombo(keyCode: CGKeyCode, modifiers: CGEventFlags, source: CGEventSource?) async {
        let modifierOrder: [(flag: CGEventFlags, keyCode: CGKeyCode)] = [
            (.maskControl, 59),
            (.maskAlternate, 58),
            (.maskShift, 56),
            (.maskCommand, 55),
        ].filter { modifiers.contains($0.flag) }

        var runningFlags = CGEventFlags()
        var releaseOrder: [(keyCode: CGKeyCode, flags: CGEventFlags)] = []
        for mod in modifierOrder {
            let previousFlags = runningFlags
            runningFlags.insert(mod.flag)
            if let modDown = CGEvent(keyboardEventSource: source, virtualKey: mod.keyCode, keyDown: true) {
                modDown.flags = runningFlags
                postAIEvent(modDown)
            }
            releaseOrder.append((mod.keyCode, previousFlags))
        }
        try? await Task.sleep(nanoseconds: 10_000_000)

        if let down = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: true) {
            down.flags = runningFlags
            postAIEvent(down)
        }
        try? await Task.sleep(nanoseconds: 12_000_000)
        if let up = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: false) {
            up.flags = runningFlags
            postAIEvent(up)
        }
        try? await Task.sleep(nanoseconds: 10_000_000)

        for mod in releaseOrder.reversed() {
            if let modUp = CGEvent(keyboardEventSource: source, virtualKey: mod.keyCode, keyDown: false) {
                modUp.flags = mod.flags
                postAIEvent(modUp)
            }
        }
    }

    private func postKeyTap(keyCode: CGKeyCode, flags: CGEventFlags = [], source: CGEventSource?) async {
        if let down = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: true) {
            down.flags = flags
            postAIEvent(down)
        }
        try? await Task.sleep(nanoseconds: 15_000_000)
        if let up = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: false) {
            up.flags = flags
            postAIEvent(up)
        }
    }

    private func typeUnicodeDirect(_ text: String, source: CGEventSource?, cancelGen: UInt64) async -> Bool {
        let units = Array(text.utf16)
        guard !units.isEmpty else { return true }
        var idx = 0
        while idx < units.count {
            if isCancelled(since: cancelGen) {
                return false
            }
            let end = min(units.count, idx + 8)
            var chunk = Array(units[idx..<end])
            if let down = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: true) {
                down.flags = []
                down.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: &chunk)
                postAIEvent(down)
            }
            try? await Task.sleep(nanoseconds: 8_000_000)
            if let up = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: false) {
                up.flags = []
                up.keyboardSetUnicodeString(stringLength: chunk.count, unicodeString: &chunk)
                postAIEvent(up)
            }
            try? await Task.sleep(nanoseconds: 10_000_000)
            idx = end
        }
        return !isCancelled(since: cancelGen)
    }

    /// Verify whether typed text landed in the target control's AXValue.
    /// Returns `nil` when AXValue is unavailable (e.g. WebView/Canvas) so we never false-alarm;
    /// returns `true` if expected text (or a normalized prefix) is present; `false` if readable but missing.
    static func verifyTypedText(expected: String, actualAXValue: String?) -> Bool? {
        guard let actual = actualAXValue else { return nil }
        let expClean = expected.trimmingCharacters(in: .whitespacesAndNewlines)
        guard expClean.count >= 2 else { return true }
        let actLow = actual.lowercased()
        let expLow = expClean.lowercased()
        if actLow.contains(expLow) {
            return true
        }
        let prefixLen = min(8, expLow.count)
        let prefix = String(expLow.prefix(prefixLen))
        if !prefix.isEmpty && actLow.contains(prefix) {
            return true
        }
        return false
    }

    private func readAXStringValue(targetID: Int?) -> String? {
        var el: AXUIElement? = nil
        if let tid = targetID {
            el = ScreenObserver.shared.latestAXRef(for: tid)
        }
        if el == nil {
            let sys = AXUIElementCreateSystemWide()
            var focusedRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(sys, kAXFocusedUIElementAttribute as CFString, &focusedRef) == .success,
               let raw = focusedRef,
               CFGetTypeID(raw) == AXUIElementGetTypeID() {
                el = unsafeBitCast(raw, to: AXUIElement.self)
            }
        }
        guard let target = el else { return nil }
        AXUIElementSetMessagingTimeout(target, 0.15)
        var valRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(target, kAXValueAttribute as CFString, &valRef) == .success,
              let s = valRef as? String else {
            return nil
        }
        return s
    }

    private func typeText(
        text: String,
        submit: Bool,
        targetID: Int? = nil,
        replaceExplicit: Bool? = nil,
        cursorless: Bool = false,
        waitSettle: Bool = false,
        allowSecure: Bool = false,
        expectedPID: pid_t? = nil
    ) async -> [String: Any] {
        // Pre-type frontmost-window drift guard (adapted from opensky guard.js & best-agent #1026):
        // if the foreground app changed since observation, refuse to spray keystrokes into the wrong window.
        if let expPID = expectedPID, expPID > 0,
           let frontPID = NSWorkspace.shared.frontmostApplication?.processIdentifier,
           frontPID != ProcessInfo.processInfo.processIdentifier,
           frontPID != expPID {
            return [
                "ok": false,
                "stale_target": true,
                "error": "stale_target: 目标窗口在输入前已切换 (expected_pid=\(expPID), frontmost_pid=\(frontPID))，已中止键盘输入"
            ]
        }
        let targetIsSecure: Bool
        if let tid = targetID, let axRef = ScreenObserver.shared.latestAXRef(for: tid) {
            targetIsSecure = ScreenObserver.isElementOrAncestorSecure(axRef)
        } else {
            targetIsSecure = ScreenObserver.shared.focusedElementIsSecure()
        }
        if targetIsSecure && !allowSecure {
            return [
                "ok": false,
                "error": "blocked_secure_field: 未检测到明确的登录意图，拒绝向密码框输入",
                "secure_field": true,
                "blocked": true
            ]
        }
        let result = await typeTextCore(
            text: text,
            submit: submit,
            targetID: targetID,
            replaceExplicit: replaceExplicit,
            cursorless: cursorless,
            waitSettle: waitSettle,
            maskForHUD: targetIsSecure
        )
        if targetIsSecure {
            var masked = result
            masked["secure_field"] = true
            return masked
        }
        return result
    }

    private func typeTextCore(
        text: String,
        submit: Bool,
        targetID: Int? = nil,
        replaceExplicit: Bool? = nil,
        cursorless: Bool = false,
        waitSettle: Bool = false,
        maskForHUD: Bool = false
    ) async -> [String: Any] {
        let gen = currentCancelGen()
        await MainActor.run {
            OverlayHUD.shared.releaseKeyFocusForAI()
        }
        if let frontApp = NSWorkspace.shared.frontmostApplication,
           frontApp.processIdentifier != ProcessInfo.processInfo.processIdentifier {
            frontApp.activate(options: [])
        }
        if cursorless,
           let tid = targetID,
           let axRef = ScreenObserver.shared.latestAXRef(for: tid) {
            if isCancelled(since: gen) {
                return abortedResult()
            }
            AXUIElementSetMessagingTimeout(axRef, 0.25)
            AXUIElementSetAttributeValue(axRef, kAXFocusedAttribute as CFString, kCFBooleanTrue)
            let setErr = AXUIElementSetAttributeValue(axRef, kAXValueAttribute as CFString, text as CFTypeRef)
            if setErr == .success {
                if let el = ScreenObserver.shared.latestElement(for: tid) {
                    let pt = normalizedToScreenPoint(x: Double(el.x), y: Double(el.y))
                    let capRect = ScreenObserver.shared.latestCaptureRect
                    let pillLabel = maskForHUD ? "后台输入 ••••" : "后台输入 \(text.prefix(12))"
                    await MainActor.run {
                        OverlayHUD.shared.flashElementBox(el, captureRect: capRect, isWarning: false, duration: 0.22)
                        OverlayHUD.shared.updateCursorPill(at: pt, label: pillLabel)
                    }
                }
                if submit {
                    if isCancelled(since: gen) {
                        return abortedResult()
                    }
                    if AXUIElementPerformAction(axRef, kAXConfirmAction as CFString) != .success {
                        let src = makeAIEventSource()
                        await postKeyTap(keyCode: 36, flags: [], source: src)
                    }
                    try? await Task.sleep(nanoseconds: 60_000_000)
                }
                return ["ok": true, "detail": "cursorless_ax_typed #\(tid) (\(text.count) chars, submit=\(submit))"]
            }
        }

        var shouldReplace = replaceExplicit ?? false
        if let tid = targetID {
            var effectiveTID = tid
            if let el = ScreenObserver.shared.latestElement(for: tid),
               el.role == "button", el.w <= 65, el.h <= 65 {
                let sameRowInputs = ScreenObserver.shared.latestUIElements
                    .filter { ($0.role == "input" || $0.role == "search") && abs($0.y - el.y) <= 35 }
                    .sorted { abs($0.x - el.x) < abs($1.x - el.x) }
                if let healedInput = sameRowInputs.first {
                    effectiveTID = healedInput.id
                }
            }
            if replaceExplicit == nil,
               let el = ScreenObserver.shared.latestElement(for: effectiveTID),
               (el.role == "search" || (el.role == "input" && submit)) {
                shouldReplace = true
            }
            let clickRes = await clickByID(effectiveTID, count: 1, waitSettle: false, cancelGen: gen)
            if (clickRes["ok"] as? Bool) != true {
                return clickRes
            }
            if isCancelled(since: gen) {
                return abortedResult()
            }
            try? await Task.sleep(nanoseconds: 45_000_000)
        }
        if isCancelled(since: gen) {
            return abortedResult()
        }

        let src = makeAIEventSource()
        if shouldReplace {
            // Cmd+A + Backspace to atomically replace existing search/input content without pressing Esc
            await postModifierCombo(keyCode: 0, modifiers: .maskCommand, source: src)
            try? await Task.sleep(nanoseconds: 20_000_000)
            await postKeyTap(keyCode: 51, flags: [], source: src)
            try? await Task.sleep(nanoseconds: 25_000_000)
        }

        if isCancelled(since: gen) {
            return abortedResult()
        }

        let typeMode = (ProcessInfo.processInfo.environment["SKYDIVE_TYPE_MODE"] ?? "auto")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        // Safe clipboard-backed paste for CJK/non-ASCII or long (>20 UTF-16) text (adapted from BestWay Actions.swift)
        let isShortASCII = !text.isEmpty
            && text.utf16.count <= 20
            && text.unicodeScalars.allSatisfy { $0.isASCII }
            && !text.contains("\n")
            && !text.contains("\r")
        let useUnicodeDirect = (typeMode != "paste" && isShortASCII)

        var pbInfo: (prev: String?, changeCount: Int)? = nil
        if useUnicodeDirect {
            let ok = await typeUnicodeDirect(text, source: src, cancelGen: gen)
            if !ok || isCancelled(since: gen) {
                return abortedResult()
            }
        } else {
            let savedPB: (prev: String?, changeCount: Int) = await MainActor.run {
                let pb = NSPasteboard.general
                let old = pb.string(forType: .string)
                pb.clearContents()
                pb.setString(text, forType: .string)
                return (old, pb.changeCount)
            }
            pbInfo = savedPB
            try? await Task.sleep(nanoseconds: 30_000_000)
            if isCancelled(since: gen) {
                restoreClipboardIfUnchanged(savedPB)
                return abortedResult()
            }
            await postModifierCombo(keyCode: 9, modifiers: .maskCommand, source: src)
        }

        try? await Task.sleep(nanoseconds: 150_000_000)

        if submit {
            if isCancelled(since: gen) {
                if let savedPB = pbInfo {
                    restoreClipboardIfUnchanged(savedPB)
                }
                return abortedResult()
            }
            await postKeyTap(keyCode: 36, flags: [], source: src)
            try? await Task.sleep(nanoseconds: 60_000_000)
        }

        if let savedPB = pbInfo, let prev = savedPB.prev {
            let expectedChangeCount = savedPB.changeCount
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.65) {
                let pb = NSPasteboard.general
                if pb.changeCount == expectedChangeCount {
                    pb.clearContents()
                    pb.setString(prev, forType: .string)
                }
            }
        }

        var out: [String: Any] = ["ok": true, "detail": "typed \(text.count) chars (submit=\(submit), replace=\(shouldReplace))"]
        if !submit && !maskForHUD && !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let axVal = readAXStringValue(targetID: targetID)
            if Self.verifyTypedText(expected: text, actualAXValue: axVal) == false {
                out["type_unverified"] = true
                out["note"] = "Post-type AX readback did not confirm text in target field; inspect screenshot and verify focus/field label before continuing."
            }
        }
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(
                minWaitMs: submit ? 160 : 80,
                maxWaitMs: submit ? 700 : 350
            )
        }
        return out
    }

    private func sendHotkey(keys: [String], waitSettle: Bool = false) async -> [String: Any] {
        await MainActor.run {
            OverlayHUD.shared.releaseKeyFocusForAI()
        }
        var modifiers: CGEventFlags = []
        var mainKey: CGKeyCode?
        for raw in keys {
            let k = raw.lowercased().trimmingCharacters(in: .whitespacesAndNewlines)
            switch k {
            case "cmd", "command", "meta": modifiers.insert(.maskCommand)
            case "shift": modifiers.insert(.maskShift)
            case "alt", "option": modifiers.insert(.maskAlternate)
            case "ctrl", "control": modifiers.insert(.maskControl)
            default:
                mainKey = keyCodeMap[k]
            }
        }
        guard let code = mainKey else {
            return ["ok": false, "error": "Unknown hotkey keys: \(keys)"]
        }

        let modifierOrder: [(flag: CGEventFlags, keyCode: CGKeyCode)] = [
            (.maskControl, 59),
            (.maskAlternate, 58),
            (.maskShift, 56),
            (.maskCommand, 55),
        ].filter { modifiers.contains($0.flag) }

        let src = makeAIEventSource()
        var runningFlags = CGEventFlags()
        var releaseOrder: [(keyCode: CGKeyCode, flags: CGEventFlags)] = []

        for mod in modifierOrder {
            let previousFlags = runningFlags
            runningFlags.insert(mod.flag)
            if let modDown = CGEvent(keyboardEventSource: src, virtualKey: mod.keyCode, keyDown: true) {
                modDown.flags = runningFlags
                postAIEvent(modDown)
            }
            releaseOrder.append((mod.keyCode, previousFlags))
        }

        if let down = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: true) {
            down.flags = runningFlags
            postAIEvent(down)
        }
        if let up = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false) {
            up.flags = runningFlags
            postAIEvent(up)
        }

        for mod in releaseOrder.reversed() {
            if let modUp = CGEvent(keyboardEventSource: src, virtualKey: mod.keyCode, keyDown: false) {
                modUp.flags = mod.flags
                postAIEvent(modUp)
            }
        }

        try? await Task.sleep(nanoseconds: 30_000_000)
        var out: [String: Any] = ["ok": true, "detail": "hotkey \(keys.joined(separator: "+"))"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 90, maxWaitMs: 400)
        }
        return out
    }

    private func preferredScrollLocation() -> CGPoint? {
        guard let frontPID = NSWorkspace.shared.frontmostApplication?.processIdentifier,
              let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
                as? [[String: Any]] else {
            return nil
        }
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let cursor = CGEvent(source: nil)?.location
        var frontCandidates: [(rect: CGRect, title: String)] = []
        var cursorOverOwnWindow = false

        for window in windows {
            guard let ownerPID = window[kCGWindowOwnerPID as String] as? pid_t,
                  let bounds = window[kCGWindowBounds as String] as? [String: Any],
                  let rect = CGRect(dictionaryRepresentation: bounds as CFDictionary),
                  !rect.isEmpty else {
                continue
            }
            // SkydiveHost HUD/pill windows use elevated levels (.floating / .screenSaver), so match ownPID across all layers.
            if ownerPID == ownPID, let cursor, rect.contains(cursor) {
                cursorOverOwnWindow = true
            }
            if ownerPID == frontPID,
               (window[kCGWindowLayer as String] as? Int) == 0 {
                let title = window[kCGWindowName as String] as? String ?? ""
                frontCandidates.append((rect: rect, title: title))
            }
        }

        guard let frontRect = ScreenObserver.selectPrimaryWindow(candidates: frontCandidates)?.rect else { return nil }
        if let cursor, !cursorOverOwnWindow, frontRect.contains(cursor) {
            return nil
        }
        return CGPoint(x: frontRect.midX, y: frontRect.midY)
    }

    private func scroll(dx: Int32, dy: Int32) -> [String: Any] {
        let src = makeAIEventSource()
        guard let ev = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2, wheel1: dy, wheel2: dx, wheel3: 0) else {
            return ["ok": false, "error": "Failed to create scroll CGEvent"]
        }
        if let targetLocation = preferredScrollLocation() {
            ev.location = targetLocation
        }
        postAIEvent(ev)
        return ["ok": true, "detail": "scroll dy=\(dy)"]
    }

    private func scrollUntil(query: String, direction: String, amount: Int32, maxScrolls: Int) async -> [String: Any] {
        guard !query.isEmpty else {
            return ["ok": false, "error": "scroll_until requires non-empty query"]
        }
        let gen = currentCancelGen()
        let qLower = query.lowercased()
        let dy: Int32 = (direction == "up") ? abs(amount) : -abs(amount)

        func findMatch(in elements: [UIElement]) -> UIElement? {
            if let exact = elements.first(where: { $0.text.lowercased().contains(qLower) }) {
                return exact
            }
            return nil
        }

        if let hit = findMatch(in: ScreenObserver.shared.latestUIElements) {
            return [
                "ok": true,
                "found": true,
                "scrolls": 0,
                "element_id": hit.id,
                "element_text": hit.text,
                "x": hit.x,
                "y": hit.y,
                "detail": "scroll_until found '\(query)' already visible as #\(hit.id)"
            ]
        }

        var consecutiveNoMotion = 0
        for step in 1...maxScrolls {
            if isCancelled(since: gen) {
                return abortedResult()
            }
            let beforeImg = ScreenObserver.shared.latestCGImageSnapshot()
            _ = scroll(dx: 0, dy: dy)
            let pointerAfterScroll = NSEvent.mouseLocation
            ScreenObserver.shared.invalidateObservationCache()
            try? await Task.sleep(nanoseconds: 220_000_000)
            if isCancelled(since: gen) {
                return abortedResult()
            }
            // User pointer takeover guard (adapted from opensky 8b67db9):
            // if the user physically moved the mouse during auto-scroll, yield control immediately.
            let pointerNow = NSEvent.mouseLocation
            let pointerDist = hypot(pointerNow.x - pointerAfterScroll.x, pointerNow.y - pointerAfterScroll.y)
            if pointerDist > 24.0 {
                return [
                    "ok": true,
                    "found": false,
                    "user_takeover": true,
                    "scrolls": step,
                    "detail": "scroll_until paused: 用户接管了鼠标，已中止自动滚动"
                ]
            }
            if let _ = try? await ScreenObserver.shared.captureAndObserve(roiFocus: nil) {
                if let hit = findMatch(in: ScreenObserver.shared.latestUIElements) {
                    return [
                        "ok": true,
                        "found": true,
                        "scrolls": step,
                        "element_id": hit.id,
                        "element_text": hit.text,
                        "x": hit.x,
                        "y": hit.y,
                        "detail": "scroll_until found '\(query)' as #\(hit.id) after \(step) scroll(s)"
                    ]
                }
                if let bImg = beforeImg, let aImg = ScreenObserver.shared.latestCGImageSnapshot() {
                    let moved = ScreenObserver.scrollMoved(before: bImg, after: aImg, normX: 500.0, normY: 500.0, dy: dy)
                    if moved {
                        consecutiveNoMotion = 0
                    } else {
                        consecutiveNoMotion += 1
                        if consecutiveNoMotion >= 2 {
                            return [
                                "ok": true,
                                "found": false,
                                "scroll_stalled": true,
                                "scrolls": step,
                                "detail": "scroll_until stopped early after \(step) scroll(s): 页面未发生有效滚动（可能已到底部或不可滚动）"
                            ]
                        }
                    }
                }
            }
        }
        return [
            "ok": true,
            "found": false,
            "scrolls": maxScrolls,
            "detail": "scroll_until did not find '\(query)' after \(maxScrolls) scroll(s)"
        ]
    }

    private func runOsascript(_ script: String) async -> (ok: Bool, stdout: String, error: String) {
        await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .userInitiated).async {
                let proc = Process()
                proc.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
                proc.arguments = ["-e", script]
                let outPipe = Pipe()
                let errPipe = Pipe()
                proc.standardOutput = outPipe
                proc.standardError = errPipe
                do {
                    try proc.run()
                    proc.waitUntilExit()
                    let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                    let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                    let outStr = String(data: outData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                    let errStr = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                    cont.resume(returning: (proc.terminationStatus == 0, outStr, errStr))
                } catch {
                    cont.resume(returning: (false, "", error.localizedDescription))
                }
            }
        }
    }

    private func setSystemVolume(delta: Int?, mute: Bool?) async -> [String: Any] {
        guard delta != nil || mute != nil else {
            return ["ok": false, "error": "system_volume requires delta or mute"]
        }
        var details: [String] = []
        if let m = mute {
            let res = await runOsascript("set volume output muted \(m ? "true" : "false")")
            if !res.ok {
                return ["ok": false, "error": res.error.isEmpty ? "osascript mute failed" : res.error]
            }
            details.append("muted=\(m)")
        }
        if let d = delta {
            let curRes = await runOsascript("output volume of (get volume settings)")
            if !curRes.ok {
                return ["ok": false, "error": curRes.error.isEmpty ? "osascript read volume failed" : curRes.error]
            }
            let currentVol = Int(curRes.stdout) ?? 50
            let nextVol = max(0, min(100, currentVol + d))
            let setRes = await runOsascript("set volume output volume \(nextVol)")
            if !setRes.ok {
                return ["ok": false, "error": setRes.error.isEmpty ? "osascript set volume failed" : setRes.error]
            }
            details.append("volume=\(currentVol)->\(nextVol)")
        }
        return ["ok": true, "detail": "system_volume \(details.joined(separator: ", "))"]
    }

    private func tileFrontmostWindow(layout: String, waitSettle: Bool = false) async -> [String: Any] {
        guard hasAccessibilityPermission() else {
            return ["ok": false, "error": "Accessibility permission required for window_tile"]
        }
        guard let frontApp = NSWorkspace.shared.frontmostApplication else {
            return ["ok": false, "error": "No frontmost application"]
        }
        let screenMetrics: (vis: CGRect, primaryHeight: CGFloat)? = await MainActor.run {
            guard let targetScreen = NSScreen.main ?? NSScreen.screens.first,
                  let primaryScreen = NSScreen.screens.first ?? NSScreen.main else {
                return nil
            }
            return (targetScreen.visibleFrame, primaryScreen.frame.height)
        }
        guard let metrics = screenMetrics else {
            return ["ok": false, "error": "No active screen available"]
        }

        let vis = metrics.vis
        let cgTopY = metrics.primaryHeight - vis.maxY
        let targetRect: CGRect
        switch layout.lowercased() {
        case "left_half":
            targetRect = CGRect(x: vis.minX, y: cgTopY, width: floor(vis.width / 2.0), height: vis.height)
        case "right_half":
            let halfW = floor(vis.width / 2.0)
            targetRect = CGRect(x: vis.minX + halfW, y: cgTopY, width: vis.width - halfW, height: vis.height)
        case "maximize":
            targetRect = CGRect(x: vis.minX, y: cgTopY, width: vis.width, height: vis.height)
        case "center":
            let w = (vis.width * 0.75).rounded()
            let h = (vis.height * 0.80).rounded()
            let x = vis.minX + ((vis.width - w) / 2.0).rounded()
            let y = cgTopY + ((vis.height - h) / 2.0).rounded()
            targetRect = CGRect(x: x, y: y, width: w, height: h)
        default:
            return ["ok": false, "error": "Unsupported window_tile layout: \(layout)"]
        }

        let appEl = AXUIElementCreateApplication(frontApp.processIdentifier)
        AXUIElementSetMessagingTimeout(appEl, 0.25)

        var focusedWinRef: CFTypeRef?
        var winEl: AXUIElement?
        if AXUIElementCopyAttributeValue(appEl, kAXFocusedWindowAttribute as CFString, &focusedWinRef) == .success,
           let fw = focusedWinRef,
           CFGetTypeID(fw) == AXUIElementGetTypeID() {
            winEl = (fw as! AXUIElement)
        } else {
            var windowsRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &windowsRef) == .success,
               let wins = windowsRef as? [AXUIElement],
               let firstWin = wins.first {
                winEl = firstWin
            }
        }
        guard let window = winEl else {
            return ["ok": false, "error": "No accessible window for \(frontApp.localizedName ?? "frontmost app")"]
        }
        AXUIElementSetMessagingTimeout(window, 0.25)

        var pos = CGPoint(x: targetRect.origin.x, y: targetRect.origin.y)
        var size = CGSize(width: targetRect.size.width, height: targetRect.size.height)
        guard let posVal = AXValueCreate(.cgPoint, &pos),
              let sizeVal = AXValueCreate(.cgSize, &size) else {
            return ["ok": false, "error": "Failed to create AXValue for window_tile"]
        }
        let errPos1 = AXUIElementSetAttributeValue(window, kAXPositionAttribute as CFString, posVal)
        let errSize = AXUIElementSetAttributeValue(window, kAXSizeAttribute as CFString, sizeVal)
        let errPos2 = AXUIElementSetAttributeValue(window, kAXPositionAttribute as CFString, posVal)
        if errPos1 != .success && errSize != .success && errPos2 != .success {
            return ["ok": false, "error": "AX window_tile failed (pos=\(errPos1.rawValue), size=\(errSize.rawValue))"]
        }

        var out: [String: Any] = [
            "ok": true,
            "detail": "window_tile \(layout) -> \(Int(pos.x)),\(Int(pos.y)) \(Int(size.width))x\(Int(size.height))"
        ]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 80, maxWaitMs: 400)
        }
        return out
    }

    private let keyCodeMap: [String: CGKeyCode] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
        "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19,
        "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28,
        "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "enter": 36, "return": 36,
        "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45,
        "m": 46, ".": 47, "tab": 48, "space": 49, "`": 50, "backspace": 51, "delete": 51,
        "esc": 53, "escape": 53, "left": 123, "right": 124, "down": 125, "up": 126
    ]
}
