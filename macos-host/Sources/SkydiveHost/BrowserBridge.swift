import ApplicationServices
import Cocoa
import Foundation
import ScriptingBridge

private final class SBErrorDelegate: NSObject, SBApplicationDelegate {
    var lastError: NSError?

    func eventDidFail(_ event: UnsafePointer<AppleEvent>, withError error: Error) -> Any? {
        lastError = error as NSError
        return nil
    }
}

final class BrowserBridge: @unchecked Sendable {
    static let shared = BrowserBridge()

    private struct BrowserInfo {
        let canonicalName: String
        let bundleID: String
        let isSafari: Bool
    }

    private static let supportedBrowsers: [String: BrowserInfo] = [
        "google chrome": BrowserInfo(canonicalName: "Google Chrome", bundleID: "com.google.Chrome", isSafari: false),
        "arc": BrowserInfo(canonicalName: "Arc", bundleID: "company.thebrowser.Browser", isSafari: false),
        "microsoft edge": BrowserInfo(canonicalName: "Microsoft Edge", bundleID: "com.microsoft.edgemac", isSafari: false),
        "brave browser": BrowserInfo(canonicalName: "Brave Browser", bundleID: "com.brave.Browser", isSafari: false),
        "chromium": BrowserInfo(canonicalName: "Chromium", bundleID: "org.chromium.Chromium", isSafari: false),
        "safari": BrowserInfo(canonicalName: "Safari", bundleID: "com.apple.Safari", isSafari: true),
    ]

    private static let browsersByBundleID: [String: BrowserInfo] = {
        var map: [String: BrowserInfo] = [:]
        for info in supportedBrowsers.values {
            map[info.bundleID.lowercased()] = info
        }
        return map
    }()

    private static let domSnapshotJS = """
    (() => { try {
     const vs = Array.from(document.querySelectorAll('video')).slice(0, 2).map(v => ({
      paused: Boolean(v.paused),
      currentTime: Number.isFinite(v.currentTime) ? Math.round(v.currentTime) : 0,
      duration: Number.isFinite(v.duration) ? Math.round(v.duration) : 0
     }));
     return JSON.stringify({
      url: String(location.href || ''),
      title: String(document.title || '').slice(0, 120),
      videos: vs
     });
    } catch (e) { return ''; } })()
    """

    private static let jsDisabledTTL: TimeInterval = 60.0

    private let queue = DispatchQueue(label: "skydive.browser_bridge")
    private let cacheLock = NSLock()
    private var jsDisabledUntil: [pid_t: TimeInterval] = [:]

    private init() {}

    static func isSupportedBrowser(_ appName: String) -> Bool {
        let key = appName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return !key.isEmpty && supportedBrowsers[key] != nil
    }

    static func isRegularBrowserPolicy(_ policy: NSApplication.ActivationPolicy) -> Bool {
        return policy == .regular
    }

    static func isVideoWatchURL(_ url: String) -> Bool {
        let trimmed = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              (scheme == "http" || scheme == "https"),
              let host = components.host?.lowercased(),
              !host.isEmpty else {
            return false
        }

        func hostMatches(_ domain: String) -> Bool {
            return host == domain || host.hasSuffix("." + domain)
        }

        if hostMatches("youtube.com") {
            var path = components.path
            while path.hasSuffix("/") {
                path.removeLast()
            }
            guard path == "/watch" else {
                return false
            }
            return components.queryItems?.contains(where: {
                $0.name == "v" && !($0.value ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            }) == true
        }
        if hostMatches("youtu.be") {
            let slug = components.path.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            return !slug.isEmpty
        }
        if hostMatches("bilibili.com") {
            let path = components.path
            guard path.hasPrefix("/video/") else {
                return false
            }
            let rest = String(path.dropFirst("/video/".count)).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            return !rest.isEmpty
        }
        return false
    }

    private static func browserInfo(for app: NSRunningApplication) -> BrowserInfo? {
        if let bundleID = app.bundleIdentifier?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           let info = browsersByBundleID[bundleID] {
            return info
        }
        if let name = app.localizedName?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased(),
           let info = supportedBrowsers[name] {
            return info
        }
        return nil
    }

    func resolveBrowserPID(appName: String?, preferredPID: pid_t?) -> (pid: pid_t, appName: String, isSafari: Bool)? {
        let regularApps = NSWorkspace.shared.runningApplications.filter {
            Self.isRegularBrowserPolicy($0.activationPolicy)
        }

        if let pref = preferredPID, pref > 0 {
            if let app = regularApps.first(where: { $0.processIdentifier == pref }),
               let info = Self.browserInfo(for: app) {
                return (pid: app.processIdentifier, appName: app.localizedName ?? info.canonicalName, isSafari: info.isSafari)
            }
        }

        let trimmedName = appName?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !trimmedName.isEmpty {
            let key = trimmedName.lowercased()
            guard let target = Self.supportedBrowsers[key] else {
                return nil
            }
            let targetBundle = target.bundleID.lowercased()
            let matches = regularApps.filter { app in
                let bid = app.bundleIdentifier?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
                let lname = app.localizedName?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() ?? ""
                return bid == targetBundle || lname == key
            }
            let sorted = matches.sorted { lhs, rhs in
                if lhs.isActive != rhs.isActive {
                    return lhs.isActive && !rhs.isActive
                }
                return lhs.processIdentifier < rhs.processIdentifier
            }
            if let chosen = sorted.first {
                return (pid: chosen.processIdentifier, appName: chosen.localizedName ?? target.canonicalName, isSafari: target.isSafari)
            }
            return nil
        }

        if let front = NSWorkspace.shared.frontmostApplication,
           Self.isRegularBrowserPolicy(front.activationPolicy),
           let info = Self.browserInfo(for: front) {
            return (pid: front.processIdentifier, appName: front.localizedName ?? info.canonicalName, isSafari: info.isSafari)
        }
        return nil
    }

    private func isJSDisabledError(_ err: NSError) -> Bool {
        if err.code == 12 {
            return true
        }
        if (err.userInfo["ErrorNumber"] as? Int) == 12 {
            return true
        }
        let errStr = (err.userInfo["ErrorString"] as? String) ?? ""
        let combined = "\(err.localizedDescription) \(errStr)".lowercased()
        return combined.contains("javascript")
            || combined.contains("apple events")
            || combined.contains("apple 事件")
    }

    private func formatSBError(_ err: NSError) -> String {
        if let errStr = (err.userInfo["ErrorString"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
           !errStr.isEmpty {
            return errStr
        }
        return err.localizedDescription
    }

    private func activeTab(in sb: SBApplication, isSafari: Bool) -> SBObject? {
        if isSafari {
            if let tab = (sb.value(forKey: "windows") as? [SBObject])?.first?.value(forKey: "currentTab") as? SBObject {
                return tab
            }
            return (sb.value(forKey: "documents") as? [SBObject])?.first
        }
        return (sb.value(forKey: "windows") as? [SBObject])?.first?.value(forKey: "activeTab") as? SBObject
    }

    private func isJSDisabledCached(pid: pid_t) -> Bool {
        let now = Date().timeIntervalSince1970
        return cacheLock.withLock {
            if let until = jsDisabledUntil[pid], now < until {
                return true
            }
            jsDisabledUntil.removeValue(forKey: pid)
            return false
        }
    }

    private func cacheJSDisabled(pid: pid_t) {
        let until = Date().timeIntervalSince1970 + Self.jsDisabledTTL
        cacheLock.withLock {
            jsDisabledUntil[pid] = until
        }
    }

    func getActiveURLSync(appName: String?, preferredPID: pid_t?) -> [String: Any] {
        return queue.sync {
            autoreleasepool {
                getActiveURLLocked(appName: appName, preferredPID: preferredPID)
            }
        }
    }

    func setActiveURLSync(appName: String?, preferredPID: pid_t?, url: String) -> [String: Any] {
        return queue.sync {
            autoreleasepool {
                setActiveURLLocked(appName: appName, preferredPID: preferredPID, url: url)
            }
        }
    }

    func executeJSSync(appName: String?, preferredPID: pid_t?, js: String) -> [String: Any] {
        return queue.sync {
            autoreleasepool {
                executeJSLocked(appName: appName, preferredPID: preferredPID, js: js)
            }
        }
    }

    func getDOMSnapshotSync(appName: String?, preferredPID: pid_t?) -> [String: Any] {
        return queue.sync {
            autoreleasepool {
                getDOMSnapshotLocked(appName: appName, preferredPID: preferredPID)
            }
        }
    }

    func findFirstVideoURLSync(appName: String?, preferredPID: pid_t?) -> [String: Any] {
        return queue.sync {
            autoreleasepool {
                findFirstVideoURLLocked(appName: appName, preferredPID: preferredPID)
            }
        }
    }

    private func getActiveURLLocked(appName: String?, preferredPID: pid_t?) -> [String: Any] {
        guard let target = resolveBrowserPID(appName: appName, preferredPID: preferredPID) else {
            return ["ok": false, "url": "", "error": "browser_not_running"]
        }
        guard let sb = SBApplication(processIdentifier: target.pid) else {
            return ["ok": false, "url": "", "error": "sb_application_init_failed"]
        }
        let del = SBErrorDelegate()
        sb.delegate = del

        let tab = activeTab(in: sb, isSafari: target.isSafari)
        if let err = del.lastError {
            return ["ok": false, "url": "", "error": formatSBError(err)]
        }
        guard let tab else {
            return ["ok": false, "url": "", "error": "no_active_tab"]
        }

        let rawVal = tab.value(forKey: "URL")
        let urlRaw = (rawVal as? String) ?? ((rawVal as? SBObject)?.get() as? String) ?? ""
        if let err = del.lastError {
            return ["ok": false, "url": "", "error": formatSBError(err)]
        }
        let url = urlRaw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !url.isEmpty else {
            return ["ok": false, "url": "", "error": "empty_url"]
        }
        return [
            "ok": true,
            "url": url,
            "pid": Int(target.pid),
            "app": target.appName,
        ]
    }

    private func setActiveURLLocked(appName: String?, preferredPID: pid_t?, url: String) -> [String: Any] {
        let cleanURL = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanURL.isEmpty else {
            return ["ok": false, "error": "empty_url"]
        }
        guard let target = resolveBrowserPID(appName: appName, preferredPID: preferredPID) else {
            return ["ok": false, "error": "browser_not_running"]
        }
        guard let sb = SBApplication(processIdentifier: target.pid) else {
            return ["ok": false, "error": "sb_application_init_failed"]
        }
        let del = SBErrorDelegate()
        sb.delegate = del

        let tab = activeTab(in: sb, isSafari: target.isSafari)
        if let err = del.lastError {
            return ["ok": false, "error": formatSBError(err)]
        }
        guard let tab else {
            return ["ok": false, "error": "no_active_tab"]
        }

        if target.isSafari {
            tab.setValue(cleanURL, forKey: "URL")
        } else {
            let setURLSel = Selector(("setURL:"))
            if tab.responds(to: setURLSel) {
                _ = tab.perform(setURLSel, with: cleanURL)
            } else {
                tab.setValue(cleanURL, forKey: "URL")
            }
        }

        if let err = del.lastError {
            return ["ok": false, "error": formatSBError(err)]
        }
        return [
            "ok": true,
            "url": cleanURL,
            "pid": Int(target.pid),
            "method": "browser_url",
        ]
    }

    private func executeJSLocked(appName: String?, preferredPID: pid_t?, js: String) -> [String: Any] {
        guard let target = resolveBrowserPID(appName: appName, preferredPID: preferredPID) else {
            return ["ok": false, "error": "browser_not_running"]
        }
        if isJSDisabledCached(pid: target.pid) {
            return ["ok": false, "js_disabled": true, "error": "js_disabled_cached"]
        }
        guard let sb = SBApplication(processIdentifier: target.pid) else {
            return ["ok": false, "error": "sb_application_init_failed"]
        }
        let del = SBErrorDelegate()
        sb.delegate = del

        let tab = activeTab(in: sb, isSafari: target.isSafari)
        if let err = del.lastError {
            if isJSDisabledError(err) {
                cacheJSDisabled(pid: target.pid)
                return ["ok": false, "js_disabled": true, "error": formatSBError(err)]
            }
            return ["ok": false, "error": formatSBError(err)]
        }
        guard let tab else {
            return ["ok": false, "error": "no_active_tab"]
        }

        let ret: AnyObject?
        if target.isSafari {
            let sel = Selector(("doJavaScript:in:"))
            guard sb.responds(to: sel) else {
                return ["ok": false, "error": "doJavaScript_unsupported"]
            }
            ret = sb.perform(sel, with: js, with: tab)?.takeUnretainedValue()
        } else {
            let sel = Selector(("executeJavascript:"))
            guard tab.responds(to: sel) else {
                return ["ok": false, "error": "executeJavascript_unsupported"]
            }
            ret = tab.perform(sel, with: js)?.takeUnretainedValue()
        }

        if let err = del.lastError {
            if isJSDisabledError(err) {
                cacheJSDisabled(pid: target.pid)
                return ["ok": false, "js_disabled": true, "error": formatSBError(err)]
            }
            return ["ok": false, "error": formatSBError(err)]
        }

        let str = (ret as? String) ?? (ret != nil ? "\(ret!)" : "")
        return [
            "ok": true,
            "result": str,
            "pid": Int(target.pid),
        ]
    }

    private func getDOMSnapshotLocked(appName: String?, preferredPID: pid_t?) -> [String: Any] {
        guard let target = resolveBrowserPID(appName: appName, preferredPID: preferredPID) else {
            return ["ok": false, "error": "browser_not_running"]
        }
        if isJSDisabledCached(pid: target.pid) {
            return ["ok": false, "js_disabled": true, "error": "js_disabled_cached"]
        }

        let res = executeJSLocked(appName: appName, preferredPID: target.pid, js: Self.domSnapshotJS)
        guard (res["ok"] as? Bool) == true else {
            return res
        }
        let raw = ((res["result"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty,
              let data = raw.data(using: .utf8),
              let parsedDict = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return ["ok": false, "error": "invalid_dom_json"]
        }
        return [
            "ok": true,
            "dom": parsedDict,
            "pid": Int(target.pid),
        ]
    }

    private func axString(_ element: AXUIElement, _ attr: String) -> String {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, attr as CFString, &ref) == .success,
              let str = ref as? String else {
            return ""
        }
        return str.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private func axURLString(_ element: AXUIElement) -> String {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, "AXURL" as CFString, &ref) == .success,
              let value = ref else {
            return ""
        }
        if let url = value as? URL {
            return url.absoluteString.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if let str = value as? String {
            return str.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return ""
    }

    private func axSize(_ element: AXUIElement) -> CGSize? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, kAXSizeAttribute as CFString, &ref) == .success,
              let value = ref,
              CFGetTypeID(value) == AXValueGetTypeID() else {
            return nil
        }
        var size = CGSize.zero
        return AXValueGetValue(value as! AXValue, .cgSize, &size) ? size : nil
    }

    private func axChildren(_ element: AXUIElement) -> [AXUIElement] {
        var ref: CFTypeRef?
        if AXUIElementCopyAttributeValue(element, kAXChildrenAttribute as CFString, &ref) == .success,
           let children = ref as? [AXUIElement],
           !children.isEmpty {
            return children
        }
        ref = nil
        if AXUIElementCopyAttributeValue(element, kAXVisibleChildrenAttribute as CFString, &ref) == .success,
           let visible = ref as? [AXUIElement],
           !visible.isEmpty {
            return visible
        }
        return []
    }

    private func findFirstWebArea(in root: AXUIElement, maxVisited: Int = 300, maxDepth: Int = 16) -> AXUIElement? {
        var bfsQueue: [(AXUIElement, Int)] = [(root, 0)]
        var head = 0
        var visited = 0
        while head < bfsQueue.count && visited < maxVisited {
            let (el, depth) = bfsQueue[head]
            head += 1
            visited += 1
            if axString(el, kAXRoleAttribute) == "AXWebArea" {
                return el
            }
            if depth < maxDepth {
                for child in axChildren(el) {
                    bfsQueue.append((child, depth + 1))
                }
            }
        }
        return nil
    }

    private func findFirstVideoURLLocked(appName: String?, preferredPID: pid_t?) -> [String: Any] {
        guard let target = resolveBrowserPID(appName: appName, preferredPID: preferredPID) else {
            return ["ok": false, "error": "browser_not_running"]
        }
        let appEl = AXUIElementCreateApplication(target.pid)
        var winsRef: CFTypeRef?
        guard AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &winsRef) == .success,
              let windows = winsRef as? [AXUIElement],
              let frontWindow = windows.first,
              let webArea = findFirstWebArea(in: frontWindow) else {
            return ["ok": false, "error": "no_video_link_found", "pid": Int(target.pid)]
        }

        let maxVisited = 3500
        let maxDepth = 30
        let timeBudget: CFAbsoluteTime = 0.35
        let startTime = CFAbsoluteTimeGetCurrent()
        var stack: [(AXUIElement, Int)] = [(webArea, 0)]
        var visited = 0

        while let (el, depth) = stack.popLast() {
            if visited >= maxVisited || (CFAbsoluteTimeGetCurrent() - startTime) >= timeBudget {
                break
            }
            visited += 1
            if axString(el, kAXRoleAttribute) == "AXLink" {
                let urlStr = axURLString(el)
                if !urlStr.isEmpty {
                    let isHidden: Bool
                    if let size = axSize(el), (size.width <= 0 || size.height <= 0) {
                        isHidden = true
                    } else {
                        isHidden = false
                    }
                    if !isHidden {
                        let rawTitle = axString(el, kAXTitleAttribute)
                        let rawDesc = axString(el, kAXDescriptionAttribute)
                        let combinedLow = "\(rawTitle) \(rawDesc)".lowercased()
                        if !combinedLow.contains("sponsored") && !combinedLow.contains("广告") {
                            if Self.isVideoWatchURL(urlStr) {
                                let title = rawTitle.isEmpty ? rawDesc : rawTitle
                                return [
                                    "ok": true,
                                    "url": urlStr,
                                    "title": title,
                                    "pid": Int(target.pid),
                                    "method": "browser_ax_dom",
                                ]
                            }
                        }
                    }
                }
            }
            if depth < maxDepth {
                for child in axChildren(el).reversed() {
                    stack.append((child, depth + 1))
                }
            }
        }
        return ["ok": false, "error": "no_video_link_found", "pid": Int(target.pid)]
    }

    func handleRPC(_ req: [String: Any]) async -> [String: Any] {
        let op = (req["op"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let appName = req["app"] as? String
        let preferredPID: pid_t? = {
            if let num = req["pid"] as? NSNumber {
                return pid_t(num.int32Value)
            }
            if let intVal = req["pid"] as? Int {
                return pid_t(intVal)
            }
            if let int32Val = req["pid"] as? Int32 {
                return pid_t(int32Val)
            }
            return nil
        }()
        let url = req["url"] as? String ?? ""
        let js = req["js"] as? String ?? ""

        return await withCheckedContinuation { continuation in
            queue.async {
                let result: [String: Any] = autoreleasepool {
                    switch op {
                    case "get_url":
                        return self.getActiveURLLocked(appName: appName, preferredPID: preferredPID)
                    case "set_url":
                        return self.setActiveURLLocked(appName: appName, preferredPID: preferredPID, url: url)
                    case "exec_js":
                        return self.executeJSLocked(appName: appName, preferredPID: preferredPID, js: js)
                    case "get_dom":
                        return self.getDOMSnapshotLocked(appName: appName, preferredPID: preferredPID)
                    case "find_first_video":
                        return self.findFirstVideoURLLocked(appName: appName, preferredPID: preferredPID)
                    default:
                        return ["ok": false, "error": "unsupported_op: \(op)"]
                    }
                }
                continuation.resume(returning: result)
            }
        }
    }
}
