import AppKit
import ApplicationServices
import Carbon.HIToolbox

/// Carries out RIL steps in order on its own serial queue.
/// Preserves the GitLab-customized hybrid Cocoa AX direct insert + coalesced session-tap Cmd+V paste.
public final class FlashHands {
    public let area: () -> CGRect
    public var units: (Double, Double) = (999.0, 999.0)
    public let pid: pid_t?
    public var dry: Bool
    /// Defaults to OverlayHUD.aiEventTag ("SKYD" = 0x534B5944) so the host mouse-takeover monitor ignores synthetic events.
    public var eventMark: Int64 = 0x534B5944
    private static let transientType = NSPasteboard.PasteboardType("org.nspasteboard.TransientType")

    private let q = DispatchQueue(label: "flashcua.hands", qos: .userInteractive)
    private let src = CGEventSource(stateID: .hidSystemState)
    private var at = CGPoint.zero
    private var epoch = 0
    private var heldKeys: [(String, CGKeyCode)] = []
    private var heldFlags: CGEventFlags = []
    private var mouseHeld = false
    private var repeating: DispatchSourceTimer?
    private let lock = NSLock()
    private var pasteGen: UInt64 = 0
    private var savedPasteboard: String?
    private var pasteBuf = ""
    private var pasteTimer: DispatchSourceTimer?
    private var webRuntimeCache: [URL: Bool] = [:]

    public var show: ((String, [CGPoint], String) -> Void)?
    public var onSyntheticActivity: (() -> Void)?
    public var onBeforeAct: ((String, [CGPoint]) -> Void)?
    public var keepPointer = true
    public var lead = 0.0
    public var pointer: CGPoint { at }
    private var userAt: CGPoint?
    private var steps = 0

    private static let pointing: Set<String> = ["click", "right", "middle", "double", "triple", "move", "mousedown", "drag", "scroll"]
    private static let restoring: Set<String> = ["click", "right", "middle", "double", "triple", "drag", "scroll"]

    public init(area: @escaping () -> CGRect, pid: pid_t? = nil, dry: Bool = false) {
        self.area = area
        self.pid = pid
        self.dry = dry
        self.at = CGEvent(source: nil)?.location ?? .zero
        src?.localEventsSuppressionInterval = 0
    }

    public func drop() {
        lock.lock()
        epoch += 1
        lock.unlock()
        q.async {
            self.cancelPasteBuf()
            self.letGo()
        }
    }

    public func run(_ s: FlashRilStep, done: @escaping (Double) -> Void) {
        lock.lock()
        let e = epoch
        lock.unlock()
        q.async {
            self.lock.lock()
            let ok = e == self.epoch
            self.lock.unlock()
            if ok {
                if self.dry {
                    self.preview(s)
                } else {
                    self.perform(s)
                }
                done(FlashClock.ms())
            }
        }
    }

    private func post(_ e: CGEvent?) {
        guard let e else { return }
        onSyntheticActivity?()
        e.setIntegerValueField(.eventSourceUserData, value: eventMark)
        if let pid {
            e.postToPid(pid)
        } else {
            e.post(tap: .cghidEventTap)
        }
    }

    private func gap(_ ms: Double) {
        usleep(UInt32(ms * 1000))
    }

    private func point(_ a: [String], _ i: Int) -> CGPoint? {
        guard a.count >= i + 2, let x = Double(a[i]), let y = Double(a[i + 1]) else { return nil }
        let r = area()
        return CGPoint(
            x: r.minX + min(max(x, 0), units.0) / units.0 * (r.width - 1),
            y: r.minY + min(max(y, 0), units.1) / units.1 * (r.height - 1)
        )
    }

    private func mouse(_ t: CGEventType, _ b: CGMouseButton = .left, _ n: Int64 = 1, _ f: CGEventFlags = []) {
        let e = CGEvent(mouseEventSource: src, mouseType: t, mouseCursorPosition: at, mouseButton: b)
        e?.setIntegerValueField(.mouseEventClickState, value: n)
        e?.flags = f
        post(e)
    }

    private func click(_ p: CGPoint?, _ b: CGMouseButton, _ n: Int, _ f: CGEventFlags) {
        let (d, u): (CGEventType, CGEventType) = b == .left ? (.leftMouseDown, .leftMouseUp) : b == .right ? (.rightMouseDown, .rightMouseUp) : (.otherMouseDown, .otherMouseUp)
        if let p {
            at = p
            mouse(.mouseMoved, .left, 0, f)
            gap(1)
        }
        for k in 1...n {
            mouse(d, b, Int64(k), f)
            gap(4)
            mouse(u, b, Int64(k), f)
            if k < n { gap(20) }
        }
    }

    public static func problem(_ s: FlashRilStep) -> String? {
        if case .bad(let t) = s { return "\(t) is not a RIL event" }
        guard case .event(let n, let a, let held) = s else { return nil }

        func numbers(_ k: ClosedRange<Int>, _ what: String) -> String? {
            let ok = k.contains(a.count) && a.allSatisfy { Double($0).map { $0.isFinite && abs($0) < 1e5 } ?? false }
            if ok { return nil }
            let bad = a.first { Double($0).map { !$0.isFinite || abs($0) >= 1e5 } ?? true }.map { ": \"\($0)\" is not a number" } ?? ""
            return "\(n)!\(a.joined(separator: ",")) is not valid\(bad), \(n) takes \(what)"
        }

        if let h = held.first(where: { modifiers[$0.lowercased()] == nil }) {
            return "\(h) is not a key that can be held"
        }
        switch n {
        case "click", "right": return a.isEmpty ? nil : numbers(2...2, "X,Y")
        case "middle", "double", "triple", "move": return numbers(2...2, "X,Y")
        case "drag": return numbers(4...4, "X1,Y1,X2,Y2")
        case "scroll": return a.count == 1 || a.count == 3 ? numbers(1...3, "N or N,X,Y") : "scroll takes N or N,X,Y"
        case "key": return a.isEmpty ? "key needs the name of a key" : a.first { modifiers[$0.lowercased()] == nil && codes[$0.lowercased()] == nil && character($0) == nil }.map { "there is no key \($0)" }
        case "keydown": return a.isEmpty ? "keydown needs the name of a key" : a.first { modifiers[$0.lowercased()] == nil && codes[$0.lowercased()] == nil && character($0) == nil }.map { "there is no key \($0)" }
        case "keyup": return a.first { modifiers[$0.lowercased()] == nil && codes[$0.lowercased()] == nil && character($0) == nil }.map { "there is no key \($0)" }
        case "mousedown", "mouseup": return a.isEmpty ? nil : numbers(2...2, "X,Y")
        case "point": return numbers(2...2, "X,Y")
        case "note": return a.count == 3 && Double(a[0]) != nil && Double(a[1]) != nil ? nil : "note takes X,Y,\"text\""
        case "mark", "arrow": return numbers(4...4, "X1,Y1,X2,Y2")
        case "type", "answer", "pause", "noop", "done", "fail", "clear": return nil
        default: return "there is no event \(n)"
        }
    }

    public func perform(_ s: FlashRilStep) {
        steps += 1
        guard case .event(let name, let a, let held) = s else {
            if case .text(let t) = s {
                tell("type", [], t)
                type(t)
            }
            return
        }
        flushPaste()
        let p = places(name, a)
        if let onBeforeAct, FlashHands.pointing.contains(name) || name == "key" {
            DispatchQueue.main.async { onBeforeAct(name, p) }
        }
        tell(name, p, label(name, a, held))
        if lead > 0, !p.isEmpty, FlashHands.pointing.contains(name) { gap(lead) }
        let user = keepPointer && FlashHands.restoring.contains(name) ? userPointer() : nil
        let f = flags(held).union(heldFlags)
        if !held.isEmpty, name != "key" {
            hold(f) { act(name, a, f) }
        } else {
            act(name, a, f)
        }
        if let user { giveBack(user) }
    }

    private func preview(_ s: FlashRilStep) {
        guard case .event(let name, let a, let held) = s else {
            if case .text(let t) = s { tell("type", [], t) }
            return
        }
        let p = places(name, a)
        tell(name, p, label(name, a, held))
        if FlashHands.pointing.contains(name), let l = p.last { at = l }
    }

    private func label(_ n: String, _ a: [String], _ held: [String]) -> String {
        n == "note" ? (a.count > 2 ? a[2] : "") : (n == "key" || n == "keydown") ? (held + a).joined(separator: "+") : (a.first ?? "")
    }

    private func tell(_ n: String, _ p: [CGPoint], _ t: String) {
        if let show {
            DispatchQueue.main.async { show(n, p, t) }
        }
    }

    private func places(_ n: String, _ a: [String]) -> [CGPoint] {
        switch n {
        case "click", "right", "middle", "double", "triple", "move", "mousedown", "mouseup", "point", "note":
            return [point(a, 0) ?? at]
        case "drag", "mark", "arrow":
            return [point(a, 0), point(a, 2)].compactMap { $0 }
        case "scroll":
            return [a.count == 3 ? (point(a, 1) ?? at) : at]
        default:
            return []
        }
    }

    private func userPointer() -> CGPoint? {
        guard !mouseHeld, let now = CGEvent(source: nil)?.location else { return nil }
        if userAt == nil || hypot(now.x - at.x, now.y - at.y) > 2 { userAt = now }
        return userAt
    }

    private func giveBack(_ u: CGPoint) {
        let k = steps
        q.asyncAfter(deadline: .now() + .milliseconds(60)) { [self] in
            guard k == steps, !mouseHeld,
                  let now = CGEvent(source: nil)?.location,
                  hypot(now.x - at.x, now.y - at.y) <= 2 else {
                return
            }
            onSyntheticActivity?()
            CGWarpMouseCursorPosition(u)
            CGAssociateMouseAndMouseCursorPosition(1)
        }
    }

    private func act(_ name: String, _ a: [String], _ f: CGEventFlags) {
        switch name {
        case "click": click(point(a, 0), .left, 1, f)
        case "right": click(point(a, 0), .right, 1, f)
        case "middle": click(point(a, 0), .center, 1, f)
        case "double": click(point(a, 0), .left, 2, f)
        case "triple": click(point(a, 0), .left, 3, f)
        case "move":
            if let p = point(a, 0) {
                if mouseHeld { glide(p, f) } else { at = p; mouse(.mouseMoved, .left, 0, f) }
            }
        case "mousedown":
            if let p = point(a, 0) { at = p; mouse(.mouseMoved, .left, 0, f); gap(1) }
            mouse(.leftMouseDown, .left, 1, f)
            mouseHeld = true
        case "mouseup":
            if let p = point(a, 0) { glide(p, f) }
            mouse(.leftMouseUp, .left, 1, f)
            mouseHeld = false
        case "keydown": keyDown(a)
        case "keyup": keyUp(a)
        case "done", "fail": letGo()
        case "drag":
            guard let p = point(a, 0), let to = point(a, 2) else { return }
            at = p
            mouse(.mouseMoved, .left, 0, f)
            gap(2)
            mouse(.leftMouseDown, .left, 1, f)
            gap(10)
            for k in 1...10 {
                at = CGPoint(x: p.x + (to.x - p.x) * Double(k) / 10, y: p.y + (to.y - p.y) * Double(k) / 10)
                mouse(.leftMouseDragged, .left, 1, f)
                gap(4)
            }
            gap(10)
            mouse(.leftMouseUp, .left, 1, f)
        case "scroll":
            guard let n = a.first.flatMap(Double.init) else { return }
            if let p = point(a, 1) { at = p; mouse(.mouseMoved, .left, 0, f); gap(1) }
            let e = CGEvent(
                scrollWheelEvent2Source: src,
                units: .line,
                wheelCount: 1,
                wheel1: Int32(min(max(n * 3, -300), 300)),
                wheel2: 0,
                wheel3: 0
            )
            e?.location = at
            e?.flags = f
            post(e)
        case "key": press(a)
        default: break
        }
    }

    private func isWebRuntimeApp(_ app: NSRunningApplication) -> Bool {
        if let bid = app.bundleIdentifier, bid == "com.apple.Safari" || bid == "org.mozilla.firefox" {
            return true
        }
        guard let url = app.bundleURL else { return false }
        if let cached = webRuntimeCache[url] { return cached }
        let fm = FileManager.default
        var isWeb = fm.fileExists(atPath: url.appendingPathComponent("Contents/Resources/app.asar").path)
        if !isWeb {
            let fwDir = url.appendingPathComponent("Contents/Frameworks")
            let fws = (try? fm.contentsOfDirectory(atPath: fwDir.path)) ?? []
            if fws.contains("Electron Framework.framework") || fws.contains("Chromium Embedded Framework.framework") {
                isWeb = true
            } else {
                for name in fws where name.hasSuffix(".framework") {
                    let fw = fwDir.appendingPathComponent(name)
                    for sub in ["Versions/Current/Resources", "Resources"] {
                        let d = fw.appendingPathComponent(sub)
                        if fm.fileExists(atPath: d.appendingPathComponent("chrome_100_percent.pak").path)
                            || (fm.fileExists(atPath: d.appendingPathComponent("icudtl.dat").path)
                                && fm.fileExists(atPath: d.appendingPathComponent("resources.pak").path)) {
                            isWeb = true
                            break
                        }
                    }
                    if isWeb { break }
                }
            }
        }
        webRuntimeCache[url] = isWeb
        return isWeb
    }

    /// Native Cocoa fast path: direct kAXSelectedTextAttribute write for native Cocoa text inputs only.
    private func tryAXInsert(_ t: String) -> Bool {
        guard pid == nil, !dry, !t.isEmpty, AXIsProcessTrusted() else { return false }
        guard let front = NSWorkspace.shared.frontmostApplication,
              front.processIdentifier != getpid(),
              !isWebRuntimeApp(front) else {
            return false
        }
        let sys = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(sys, 0.15)
        var focusedRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(sys, kAXFocusedUIElementAttribute as CFString, &focusedRef) == .success,
              let focusedRef else {
            return false
        }
        let el = focusedRef as! AXUIElement
        var elPid: pid_t = 0
        AXUIElementGetPid(el, &elPid)
        guard elPid != getpid() else { return false }
        var roleRef: CFTypeRef?
        AXUIElementCopyAttributeValue(el, kAXRoleAttribute as CFString, &roleRef)
        let role = roleRef as? String ?? ""
        guard role == "AXTextField" || role == "AXTextArea" || role == "AXComboBox" || role == "AXSearchField" else {
            return false
        }
        var subroleRef: CFTypeRef?
        AXUIElementCopyAttributeValue(el, kAXSubroleAttribute as CFString, &subroleRef)
        if (subroleRef as? String) == "AXSecureTextField" { return false }
        var settable: DarwinBoolean = false
        guard AXUIElementIsAttributeSettable(el, kAXSelectedTextAttribute as CFString, &settable) == .success,
              settable.boolValue else {
            return false
        }
        return AXUIElementSetAttributeValue(el, kAXSelectedTextAttribute as CFString, t as CFString) == .success
    }

    /// Paced Cmd+V posted to `.cgSessionEventTap` for Electron/Chromium compatibility.
    private func postCommandV() {
        let s = CGEventSource(stateID: .hidSystemState)
        guard let cmdDown = CGEvent(keyboardEventSource: s, virtualKey: CGKeyCode(kVK_Command), keyDown: true),
              let vDown = CGEvent(keyboardEventSource: s, virtualKey: CGKeyCode(kVK_ANSI_V), keyDown: true),
              let vUp = CGEvent(keyboardEventSource: s, virtualKey: CGKeyCode(kVK_ANSI_V), keyDown: false),
              let cmdUp = CGEvent(keyboardEventSource: s, virtualKey: CGKeyCode(kVK_Command), keyDown: false) else {
            return
        }
        cmdDown.type = .flagsChanged
        cmdDown.flags = .maskCommand
        vDown.flags = .maskCommand
        vUp.flags = .maskCommand
        cmdUp.type = .flagsChanged
        cmdUp.flags = []
        for e in [cmdDown, vDown, vUp, cmdUp] {
            onSyntheticActivity?()
            e.setIntegerValueField(.eventSourceUserData, value: eventMark)
        }
        cmdDown.post(tap: .cgSessionEventTap); gap(10)
        vDown.post(tap: .cgSessionEventTap); gap(10)
        vUp.post(tap: .cgSessionEventTap); gap(10)
        cmdUp.post(tap: .cgSessionEventTap)
    }

    private func pasteChunk(_ t: String) {
        var gen: UInt64 = 0
        let setOnMain = {
            let pb = NSPasteboard.general
            if self.savedPasteboard == nil {
                self.savedPasteboard = pb.string(forType: .string)
            }
            self.pasteGen &+= 1
            gen = self.pasteGen
            pb.prepareForNewContents(with: .currentHostOnly)
            let item = NSPasteboardItem()
            item.setString(t, forType: .string)
            item.setData(Data(), forType: FlashHands.transientType)
            pb.writeObjects([item])
        }
        if Thread.isMainThread { setOnMain() } else { DispatchQueue.main.sync(execute: setOnMain) }
        gap(10)
        postCommandV()
        gap(45)
        DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(400)) { [weak self] in
            guard let self, self.pasteGen == gen else { return }
            if let prev = self.savedPasteboard {
                let pb = NSPasteboard.general
                pb.prepareForNewContents(with: .currentHostOnly)
                pb.setString(prev, forType: .string)
            }
            self.savedPasteboard = nil
        }
    }

    private func cancelPasteBuf() {
        pasteTimer?.cancel()
        pasteTimer = nil
        pasteBuf = ""
    }

    private func flushPaste() {
        pasteTimer?.cancel()
        pasteTimer = nil
        guard !pasteBuf.isEmpty else { return }
        let s = pasteBuf
        pasteBuf = ""
        pasteChunk(s)
    }

    private func enqueuePaste(_ t: String) {
        pasteBuf += t
        if pasteBuf.count >= 8 {
            flushPaste()
            return
        }
        if pasteTimer == nil {
            let timer = DispatchSource.makeTimerSource(queue: q)
            timer.schedule(deadline: .now() + .milliseconds(80))
            timer.setEventHandler { [weak self] in self?.flushPaste() }
            timer.resume()
            pasteTimer = timer
        }
    }

    private func type(_ t: String) {
        let usePaste = pid == nil && !dry && ProcessInfo.processInfo.environment["LIVE_PASTE_TYPE"] != "0"
        let hasNonASCII = t.unicodeScalars.contains(where: { !$0.isASCII })
        if usePaste && (!pasteBuf.isEmpty || hasNonASCII) {
            for line in t.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
                if line.offset > 0 { flushPaste(); tap(CGKeyCode(kVK_Return), []) }
                let s = String(line.element)
                if s.isEmpty { continue }
                if pasteBuf.isEmpty, tryAXInsert(s) { continue }
                enqueuePaste(s)
            }
            return
        }
        for line in t.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
            if line.offset > 0 { tap(CGKeyCode(kVK_Return), []) }
            let s = String(line.element)
            if !s.isEmpty, tryAXInsert(s) { continue }
            var u = Array(line.element.utf16)[...]
            while !u.isEmpty {
                var n = min(20, u.count)
                if n < u.count, UTF16.isLeadSurrogate(u[u.startIndex + n - 1]) { n -= 1 }
                let c = Array(u.prefix(n))
                u = u.dropFirst(n)
                for down in [true, false] {
                    let e = CGEvent(keyboardEventSource: src, virtualKey: 0, keyDown: down)
                    e?.flags = []
                    if down { e?.keyboardSetUnicodeString(stringLength: c.count, unicodeString: c) }
                    post(e)
                }
                gap(1)
            }
        }
    }

    private func glide(_ p: CGPoint, _ f: CGEventFlags) {
        let s = at
        for k in 1...10 {
            at = CGPoint(x: s.x + (p.x - s.x) * Double(k) / 10, y: s.y + (p.y - s.y) * Double(k) / 10)
            mouse(.leftMouseDragged, .left, 1, f)
            gap(4)
        }
    }

    private func keyCode(_ x: String) -> CGKeyCode? {
        FlashHands.codes[x.lowercased()] ?? FlashHands.character(x)?.0
    }

    private func modifierDown(_ m: CGEventFlags, _ down: Bool) {
        guard let k = FlashHands.modifierKeys.first(where: { $0.0 == m })?.1 else { return }
        if down { heldFlags.insert(m) } else { heldFlags.remove(m) }
        let e = CGEvent(keyboardEventSource: src, virtualKey: k, keyDown: down)
        e?.type = .flagsChanged
        e?.flags = heldFlags
        post(e)
    }

    private func keyDown(_ a: [String]) {
        for x in a {
            if let m = FlashHands.modifiers[x.lowercased()] {
                if !heldFlags.contains(m) { modifierDown(m, true) }
                continue
            }
            guard let c = keyCode(x), !heldKeys.contains(where: { $0.1 == c }) else { continue }
            let e = CGEvent(keyboardEventSource: src, virtualKey: c, keyDown: true)
            e?.flags = heldFlags
            post(e)
            heldKeys.append((x.lowercased(), c))
        }
        autorepeat()
    }

    private func keyUp(_ a: [String]) {
        let all = a.isEmpty
        let codes = a.compactMap { FlashHands.modifiers[$0.lowercased()] == nil ? keyCode($0) : nil }
        let mods = a.compactMap { FlashHands.modifiers[$0.lowercased()] }
        for (_, c) in heldKeys.reversed() where all || codes.contains(c) {
            let e = CGEvent(keyboardEventSource: src, virtualKey: c, keyDown: false)
            e?.flags = heldFlags
            post(e)
        }
        heldKeys.removeAll { all || codes.contains($0.1) }
        for (m, _) in FlashHands.modifierKeys.reversed() where heldFlags.contains(m) && (all || mods.contains(m)) {
            modifierDown(m, false)
        }
        autorepeat()
    }

    private func autorepeat() {
        repeating?.cancel()
        repeating = nil
        guard let c = heldKeys.last?.1 else { return }
        let t = DispatchSource.makeTimerSource(queue: q)
        t.schedule(deadline: .now() + .milliseconds(300), repeating: .milliseconds(33))
        t.setEventHandler { [weak self] in
            guard let self else { return }
            let e = CGEvent(keyboardEventSource: self.src, virtualKey: c, keyDown: true)
            e?.flags = self.heldFlags
            e?.setIntegerValueField(.keyboardEventAutorepeat, value: 1)
            self.post(e)
        }
        t.resume()
        repeating = t
    }

    private func letGo() {
        keyUp([])
        if mouseHeld {
            mouse(.leftMouseUp, .left, 1, heldFlags)
            mouseHeld = false
        }
    }

    private func tap(_ k: CGKeyCode, _ f: CGEventFlags) {
        hold(f) {
            for down in [true, false] {
                let e = CGEvent(keyboardEventSource: src, virtualKey: k, keyDown: down)
                e?.flags = f
                post(e)
                if down { gap(4) }
            }
        }
    }

    private static let modifierKeys: [(CGEventFlags, CGKeyCode)] = [
        (.maskControl, 59), (.maskAlternate, 58), (.maskShift, 56), (.maskCommand, 55), (.maskSecondaryFn, 63),
    ]

    private func hold(_ f: CGEventFlags, _ body: () -> Void) {
        let m = FlashHands.modifierKeys.filter { f.contains($0.0) && !heldFlags.contains($0.0) }
        var now = heldFlags
        for (g, k) in m {
            now.insert(g)
            let e = CGEvent(keyboardEventSource: src, virtualKey: k, keyDown: true)
            e?.type = .flagsChanged
            e?.flags = now
            post(e)
        }
        if !m.isEmpty { gap(1) }
        body()
        for (g, k) in m.reversed() {
            now.remove(g)
            let e = CGEvent(keyboardEventSource: src, virtualKey: k, keyDown: false)
            e?.type = .flagsChanged
            e?.flags = now
            post(e)
        }
    }

    private func flags(_ k: [String]) -> CGEventFlags {
        var f: CGEventFlags = []
        for x in k {
            if let m = FlashHands.modifiers[x.lowercased()] { f.insert(m) }
        }
        return f
    }

    private func press(_ k: [String]) {
        let f = flags(k).union(heldFlags)
        let plain = k.filter { FlashHands.modifiers[$0.lowercased()] == nil }
        for x in plain {
            if let c = FlashHands.codes[x.lowercased()] {
                tap(c, f)
            } else if let (c, shift) = FlashHands.character(x) {
                tap(c, shift ? f.union(.maskShift) : f)
            } else {
                type(x)
            }
        }
    }

    public static let modifiers: [String: CGEventFlags] = [
        "ctrl": .maskControl, "control": .maskControl, "control_l": .maskControl,
        "shift": .maskShift, "shift_l": .maskShift,
        "alt": .maskAlternate, "alt_l": .maskAlternate, "option": .maskAlternate,
        "cmd": .maskCommand, "command": .maskCommand, "super": .maskCommand, "super_l": .maskCommand,
        "win": .maskCommand, "meta": .maskCommand, "fn": .maskSecondaryFn,
    ]
    public static let codes: [String: CGKeyCode] = [
        "return": 36, "enter": 36, "kp_enter": 76, "tab": 48, "space": 49,
        "backspace": 51, "delete": 117, "forwarddelete": 117, "escape": 53, "esc": 53,
        "left": 123, "right": 124, "down": 125, "up": 126,
        "home": 115, "end": 119, "page_up": 116, "pageup": 116, "page_down": 121, "pagedown": 121,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101,
        "f10": 109, "f11": 103, "f12": 111, "f13": 105, "f14": 107, "f15": 113, "f16": 106, "f17": 64, "f18": 79, "f19": 80,
    ]
    public static let names: [String: String] = [
        "minus": "-", "hyphen": "-", "plus": "+", "equal": "=", "equals": "=", "underscore": "_",
        "period": ".", "dot": ".", "comma": ",", "slash": "/", "backslash": "\\",
        "semicolon": ";", "colon": ":", "apostrophe": "'", "quote": "'", "quotedbl": "\"",
        "grave": "`", "backtick": "`", "asciitilde": "~", "tilde": "~",
        "bracketleft": "[", "bracketright": "]", "braceleft": "{", "braceright": "}",
        "parenleft": "(", "parenright": ")", "asterisk": "*", "ampersand": "&", "percent": "%",
        "dollar": "$", "numbersign": "#", "at": "@", "exclam": "!", "question": "?",
        "less": "<", "greater": ">", "bar": "|", "pipe": "|", "asciicircum": "^",
    ]

    public static func character(_ key: String) -> (CGKeyCode, Bool)? {
        let s = names[key.lowercased()] ?? key
        layoutLock.lock()
        defer { layoutLock.unlock() }
        return s.count == 1 ? (layout[s] ?? layout[s.lowercased()].map { ($0.0, true) }) : nil
    }

    nonisolated(unsafe) private static var layout: [String: (CGKeyCode, Bool)] = [:]
    private static let layoutLock = NSLock()
    nonisolated(unsafe) private static var didReadLayout = false

    @MainActor
    public static func readLayout(watch: Bool = true) {
        if watch && didReadLayout { return }
        didReadLayout = true
        var t: [String: (CGKeyCode, Bool)] = [:]
        if let src = TISCopyCurrentASCIICapableKeyboardLayoutInputSource()?.takeRetainedValue(),
           let p = TISGetInputSourceProperty(src, kTISPropertyUnicodeKeyLayoutData) {
            let d = Unmanaged<CFData>.fromOpaque(p).takeUnretainedValue() as Data
            let kind = UInt32(LMGetKbdType())
            d.withUnsafeBytes { b in
                let l = b.bindMemory(to: UCKeyboardLayout.self).baseAddress!
                for shift in [false, true] {
                    for k in 0..<UInt16(51) {
                        var dead: UInt32 = 0
                        var n = 0
                        var c = [UniChar](repeating: 0, count: 4)
                        if UCKeyTranslate(
                            l, k, UInt16(kUCKeyActionDown), shift ? 2 : 0, kind,
                            OptionBits(kUCKeyTranslateNoDeadKeysBit), &dead, 4, &n, &c
                        ) == noErr, n == 1 {
                            let s = String(utf16CodeUnits: c, count: 1)
                            if t[s] == nil { t[s] = (k, shift) }
                        }
                    }
                }
            }
        }
        layoutLock.lock()
        layout = t
        layoutLock.unlock()
        if watch {
            DistributedNotificationCenter.default().addObserver(
                forName: .init(kTISNotifySelectedKeyboardInputSourceChanged as String),
                object: nil,
                queue: .main
            ) { _ in
                MainActor.assumeIsolated { readLayout(watch: false) }
            }
        }
    }
}

public enum FlashClock {
    private static let base: Double = {
        var t = mach_timebase_info()
        mach_timebase_info(&t)
        return Double(t.numer) / Double(t.denom) / 1e6
    }()
    public static func ms() -> Double { Double(mach_absolute_time()) * base }
    public static func ms(_ t: UInt64) -> Double { Double(t) * base }
}
