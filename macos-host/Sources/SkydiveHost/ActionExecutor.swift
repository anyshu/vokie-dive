import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

final class ActionExecutor {
    static let shared = ActionExecutor()

    private init() {}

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

        let waitSettle = (actionDict["wait_settle"] as? Bool) ?? false

        switch action {
        case "open_app":
            let rawName = (actionDict["name"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return await openApp(name: rawName, waitSettle: waitSettle)

        case "open_url":
            let url = (actionDict["url"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            return await openURL(url, waitSettle: waitSettle)

        case "click":
            let x = numberValue(actionDict["x"]) ?? 500.0
            let y = numberValue(actionDict["y"]) ?? 500.0
            let count = Int(numberValue(actionDict["count"]) ?? 1.0)
            return await clickNormalized(x: x, y: y, count: max(1, min(3, count)), waitSettle: waitSettle, pillText: "点击")

        case "click_id":
            guard let idVal = numberValue(actionDict["id"]) else {
                return ["ok": false, "error": "Missing id for click_id"]
            }
            let count = Int(numberValue(actionDict["count"]) ?? 1.0)
            let preferAX = (actionDict["prefer_ax"] as? Bool) ?? (ProcessInfo.processInfo.environment["SKYDIVE_PREFER_AX_PRESS"] == "1")
            return await clickByID(Int(idVal), count: max(1, min(3, count)), waitSettle: waitSettle, preferAX: preferAX)

        case "click_text":
            let query = (actionDict["text"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let index = Int(numberValue(actionDict["index"]) ?? 0.0)
            return await clickText(query: query, index: max(0, index), waitSettle: waitSettle)

        case "hover":
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let x = numberValue(actionDict["x"])
            let y = numberValue(actionDict["y"])
            let durationMs = Int(numberValue(actionDict["duration_ms"]) ?? 220.0)
            return await hoverTarget(targetID: targetID, x: x, y: y, durationMs: max(60, min(1500, durationMs)), waitSettle: waitSettle)

        case "right_click":
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let x = numberValue(actionDict["x"])
            let y = numberValue(actionDict["y"])
            return await rightClickTarget(targetID: targetID, x: x, y: y, waitSettle: waitSettle)

        case "drag":
            let x1 = numberValue(actionDict["x1"]) ?? 500.0
            let y1 = numberValue(actionDict["y1"]) ?? 500.0
            let x2 = numberValue(actionDict["x2"]) ?? 500.0
            let y2 = numberValue(actionDict["y2"]) ?? 500.0
            return await dragNormalized(x1: x1, y1: y1, x2: x2, y2: y2, waitSettle: waitSettle)

        case "annotate":
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let x = numberValue(actionDict["x"])
            let y = numberValue(actionDict["y"])
            let label = (actionDict["label"] as? String ?? "在这里").trimmingCharacters(in: .whitespacesAndNewlines)
            let style = (actionDict["style"] as? String ?? "circle").trimmingCharacters(in: .whitespacesAndNewlines)
            let duration = numberValue(actionDict["duration"]) ?? 4.5
            return await annotateTarget(targetID: targetID, x: x, y: y, label: label, style: style, duration: duration)

        case "type_text":
            let text = actionDict["text"] as? String ?? ""
            let submit = (actionDict["submit"] as? Bool) ?? false
            let targetID = numberValue(actionDict["id"]).map { Int($0) }
            let replaceExplicit = actionDict["replace"] as? Bool
            return await typeText(text: text, submit: submit, targetID: targetID, replaceExplicit: replaceExplicit)

        case "hotkey":
            let keys = actionDict["keys"] as? [String] ?? []
            return await sendHotkey(keys: keys, waitSettle: waitSettle)

        case "scroll":
            let dy = Int32(numberValue(actionDict["dy"]) ?? -300.0)
            let dx = Int32(numberValue(actionDict["dx"]) ?? 0.0)
            return scroll(dx: dx, dy: dy)

        case "wait":
            let secs = min(5.0, max(0.1, numberValue(actionDict["seconds"]) ?? 1.0))
            try? await Task.sleep(nanoseconds: UInt64(secs * 1_000_000_000))
            return ["ok": true, "detail": "waited \(secs)s"]

        case "done":
            return ["ok": true, "detail": actionDict["summary"] as? String ?? "done"]

        default:
            return ["ok": false, "error": "Unsupported action: \(action)"]
        }
    }

    private func numberValue(_ val: Any?) -> Double? {
        if let d = val as? Double { return d }
        if let i = val as? Int { return Double(i) }
        if let s = val as? String, let d = Double(s) { return d }
        return nil
    }

    private func openApp(name: String, waitSettle: Bool = false) async -> [String: Any] {
        let lower = name.lowercased()
        let installed = ScreenObserver.shared.installedApps

        // Smart alias handling
        if lower.contains("网易") || lower.contains("netease") {
            if let app = installed.first(where: { $0.lowercased().contains("netease") || $0.contains("网易") }) {
                return await runOpenProcess(args: ["-a", app], minWaitMs: 350, maxWaitMs: 1600, waitSettle: waitSettle, label: "open_app(\(app))")
            } else {
                return await openURL("https://music.163.com", waitSettle: waitSettle)
            }
        }

        if lower == "浏览器" || lower == "browser" || lower == "chrome" || lower == "谷歌浏览器" {
            let target = installed.contains("Google Chrome") ? "Google Chrome" : "Safari"
            return await runOpenProcess(args: ["-a", target], minWaitMs: 350, maxWaitMs: 1600, waitSettle: waitSettle, label: "open_app(\(target))")
        }

        if let matched = installed.first(where: { $0.caseInsensitiveCompare(name) == .orderedSame })
            ?? installed.first(where: { $0.localizedCaseInsensitiveContains(name) }) {
            return await runOpenProcess(args: ["-a", matched], minWaitMs: 350, maxWaitMs: 1600, waitSettle: waitSettle, label: "open_app(\(matched))")
        }

        return await runOpenProcess(args: ["-a", name], minWaitMs: 350, maxWaitMs: 1600, waitSettle: waitSettle, label: "open_app(\(name))")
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
        label: String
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

    private func glideCursor(to target: CGPoint, durationMs: Int = 55, pillText: String? = nil) async {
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
            postAIEvent(CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: target, mouseButton: .left))
        }
    }

    private func clickNormalized(
        x: Double,
        y: Double,
        count: Int,
        waitSettle: Bool = false,
        pillText: String? = nil
    ) async -> [String: Any] {
        let pt = normalizedToScreenPoint(x: x, y: y)
        await MainActor.run {
            OverlayHUD.shared.dodgeIfOverlapping(at: pt)
            OverlayHUD.shared.flashClickIndicator(at: pt)
        }
        await glideCursor(to: pt, durationMs: 50, pillText: pillText ?? "点击")
        let src = makeAIEventSource()
        try? await Task.sleep(nanoseconds: 25_000_000)
        for clickIdx in 1...count {
            let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: pt, mouseButton: .left)
            down?.setIntegerValueField(.mouseEventClickState, value: Int64(clickIdx))
            let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: pt, mouseButton: .left)
            up?.setIntegerValueField(.mouseEventClickState, value: Int64(clickIdx))
            postAIEvent(down)
            postAIEvent(up)
            try? await Task.sleep(nanoseconds: 30_000_000)
        }
        var out: [String: Any] = ["ok": true, "detail": "clicked (\(Int(x)), \(Int(y)))"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 140, maxWaitMs: 700)
        }
        return out
    }

    private func hoverTarget(targetID: Int?, x: Double?, y: Double?, durationMs: Int, waitSettle: Bool) async -> [String: Any] {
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
        await glideCursor(to: pt, durationMs: 60, pillText: "悬停 \(desc)")
        try? await Task.sleep(nanoseconds: UInt64(durationMs) * 1_000_000)
        var out: [String: Any] = ["ok": true, "detail": "hovered \(desc)"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 100, maxWaitMs: 450)
        }
        return out
    }

    private func rightClickTarget(targetID: Int?, x: Double?, y: Double?, waitSettle: Bool) async -> [String: Any] {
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
        await glideCursor(to: pt, durationMs: 50, pillText: "右键 \(desc)")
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

    private func dragNormalized(x1: Double, y1: Double, x2: Double, y2: Double, waitSettle: Bool) async -> [String: Any] {
        let p1 = normalizedToScreenPoint(x: x1, y: y1)
        let p2 = normalizedToScreenPoint(x: x2, y: y2)
        await glideCursor(to: p1, durationMs: 45, pillText: "拖拽")
        let src = makeAIEventSource()
        postAIEvent(CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: p1, mouseButton: .left))
        try? await Task.sleep(nanoseconds: 30_000_000)
        let steps = 8
        for i in 1...steps {
            let t = Double(i) / Double(steps)
            let cur = CGPoint(x: p1.x + (p2.x - p1.x) * t, y: p1.y + (p2.y - p1.y) * t)
            postAIEvent(CGEvent(mouseEventSource: src, mouseType: .leftMouseDragged, mouseCursorPosition: cur, mouseButton: .left))
            await MainActor.run {
                OverlayHUD.shared.updateCursorPill(at: cur, label: "拖拽中...")
            }
            try? await Task.sleep(nanoseconds: 15_000_000)
        }
        postAIEvent(CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: p2, mouseButton: .left))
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

    private func clickByID(_ targetID: Int, count: Int, waitSettle: Bool = false, preferAX: Bool = false) async -> [String: Any] {
        guard let el = ScreenObserver.shared.latestElement(for: targetID) else {
            return ["ok": false, "error": "UI element id \(targetID) not found"]
        }
        let capRect = ScreenObserver.shared.latestCaptureRect
        let pt = normalizedToScreenPoint(x: Double(el.x), y: Double(el.y))
        await MainActor.run {
            OverlayHUD.shared.dodgeIfOverlapping(at: pt)
            OverlayHUD.shared.flashElementBox(el, captureRect: capRect, isWarning: false, duration: 0.22)
        }

        if preferAX,
           count == 1,
           ["button", "link", "menu", "tab", "checkbox", "radio"].contains(el.role),
           let axRef = ScreenObserver.shared.latestAXRef(for: targetID) {
            AXUIElementSetMessagingTimeout(axRef, 0.20)
            if AXUIElementPerformAction(axRef, kAXPressAction as CFString) == .success {
                await MainActor.run {
                    OverlayHUD.shared.flashClickIndicator(at: pt)
                    OverlayHUD.shared.updateCursorPill(at: pt, label: "直触 \(el.text.isEmpty ? "#\(targetID)" : el.text)")
                }
                var settled = false
                if waitSettle {
                    settled = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 120, maxWaitMs: 600)
                }
                return [
                    "ok": true,
                    "detail": "ax_pressed #\(targetID) [\(el.role)] \(el.text)",
                    "settled": settled
                ]
            }
        }

        try? await Task.sleep(nanoseconds: 75_000_000)

        if (el.role == "input" || el.role == "search"),
           let axRef = ScreenObserver.shared.latestAXRef(for: targetID) {
            AXUIElementSetMessagingTimeout(axRef, 0.20)
            AXUIElementSetAttributeValue(axRef, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        }

        let shortLabel = el.text.isEmpty ? "#\(targetID)" : el.text
        let res = await clickNormalized(x: Double(el.x), y: Double(el.y), count: count, waitSettle: waitSettle, pillText: "点击 \(shortLabel)")
        if (res["ok"] as? Bool) == true {
            return [
                "ok": true,
                "detail": "clicked #\(targetID) [\(el.role)] \(el.text)",
                "settled": res["settled"] ?? false
            ]
        }
        return res
    }

    private func clickText(query: String, index: Int, waitSettle: Bool = false) async -> [String: Any] {
        guard !query.isEmpty else {
            return ["ok": false, "error": "Empty click_text query"]
        }
        let elements = ScreenObserver.shared.latestUIElements
        let matches = elements.filter { $0.text.localizedCaseInsensitiveContains(query) }
        guard !matches.isEmpty else {
            return ["ok": false, "error": "UI text not found: \(query)"]
        }
        let chosen = matches[min(index, matches.count - 1)]
        return await clickNormalized(x: Double(chosen.x), y: Double(chosen.y), count: 1, waitSettle: waitSettle, pillText: "点击 \(chosen.text)")
    }

    private func typeText(text: String, submit: Bool, targetID: Int? = nil, replaceExplicit: Bool? = nil) async -> [String: Any] {
        var shouldReplace = replaceExplicit ?? false
        if let tid = targetID {
            if replaceExplicit == nil,
               let el = ScreenObserver.shared.latestElement(for: tid),
               el.role == "search" {
                shouldReplace = true
            }
            let clickRes = await clickByID(tid, count: 1, waitSettle: false)
            if (clickRes["ok"] as? Bool) != true {
                return clickRes
            }
            try? await Task.sleep(nanoseconds: 90_000_000)
        }
        let pbInfo: (prev: String?, changeCount: Int) = await MainActor.run {
            let pb = NSPasteboard.general
            let old = pb.string(forType: .string)
            pb.clearContents()
            pb.setString(text, forType: .string)
            return (old, pb.changeCount)
        }
        try? await Task.sleep(nanoseconds: 45_000_000)

        let src = makeAIEventSource()
        if shouldReplace {
            // Cmd+A to atomically replace existing search/input content without pressing Esc
            let aDown = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: true)
            aDown?.flags = .maskCommand
            let aUp = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: false)
            aUp?.flags = .maskCommand
            postAIEvent(aDown)
            postAIEvent(aUp)
            try? await Task.sleep(nanoseconds: 35_000_000)
        }

        // Cmd+V (keyCode 9 = 'v')
        let vDown = CGEvent(keyboardEventSource: src, virtualKey: 9, keyDown: true)
        vDown?.flags = .maskCommand
        let vUp = CGEvent(keyboardEventSource: src, virtualKey: 9, keyDown: false)
        vUp?.flags = .maskCommand
        postAIEvent(vDown)
        postAIEvent(vUp)

        try? await Task.sleep(nanoseconds: 180_000_000)

        if submit {
            postAIEvent(CGEvent(keyboardEventSource: src, virtualKey: 36, keyDown: true))
            postAIEvent(CGEvent(keyboardEventSource: src, virtualKey: 36, keyDown: false))
            try? await Task.sleep(nanoseconds: 60_000_000)
        }

        if let prev = pbInfo.prev {
            let expectedChangeCount = pbInfo.changeCount
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.65) {
                let pb = NSPasteboard.general
                if pb.changeCount == expectedChangeCount {
                    pb.clearContents()
                    pb.setString(prev, forType: .string)
                }
            }
        }
        return ["ok": true, "detail": "typed \(text.count) chars (submit=\(submit), replace=\(shouldReplace))"]
    }

    private func sendHotkey(keys: [String], waitSettle: Bool = false) async -> [String: Any] {
        var flags: CGEventFlags = []
        var mainKey: CGKeyCode?
        for raw in keys {
            let k = raw.lowercased().trimmingCharacters(in: .whitespacesAndNewlines)
            switch k {
            case "cmd", "command", "meta": flags.insert(.maskCommand)
            case "shift": flags.insert(.maskShift)
            case "alt", "option": flags.insert(.maskAlternate)
            case "ctrl", "control": flags.insert(.maskControl)
            default:
                mainKey = keyCodeMap[k]
            }
        }
        guard let code = mainKey else {
            return ["ok": false, "error": "Unknown hotkey keys: \(keys)"]
        }
        let src = makeAIEventSource()
        let down = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: true)
        down?.flags = flags
        let up = CGEvent(keyboardEventSource: src, virtualKey: code, keyDown: false)
        up?.flags = flags
        postAIEvent(down)
        postAIEvent(up)
        try? await Task.sleep(nanoseconds: 60_000_000)
        var out: [String: Any] = ["ok": true, "detail": "hotkey \(keys.joined(separator: "+"))"]
        if waitSettle {
            out["settled"] = await ScreenObserver.shared.waitForScreenSettle(minWaitMs: 150, maxWaitMs: 600)
        }
        return out
    }

    private func scroll(dx: Int32, dy: Int32) -> [String: Any] {
        let src = makeAIEventSource()
        postAIEvent(CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 2, wheel1: dy, wheel2: dx, wheel3: 0))
        return ["ok": true, "detail": "scroll dy=\(dy)"]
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
