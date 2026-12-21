import AppKit
import ApplicationServices
import CoreGraphics
import CoreImage
import CoreMedia
import Foundation
import ScreenCaptureKit
import Vision

struct UIElement: Codable, Sendable {
    let id: Int          // 1-based SoM ID
    let source: String   // "ax" or "ocr"
    let role: String     // "button", "input", "link", "tab", "menu", "text", etc.
    let text: String
    let x: Int           // 0..1000 center X relative to captureRect
    let y: Int           // 0..1000 center Y relative to captureRect
    let w: Int           // 0..1000 width relative to captureRect
    let h: Int           // 0..1000 height relative to captureRect
    let href: String?

    init(
        id: Int,
        source: String,
        role: String,
        text: String,
        x: Int,
        y: Int,
        w: Int,
        h: Int,
        href: String? = nil
    ) {
        self.id = id
        self.source = source
        self.role = role
        self.text = text
        self.x = x
        self.y = y
        self.w = w
        self.h = h
        self.href = href
    }
}

struct OCRTileGrid: Sendable {
    static let cols = 32
    static let rows = 18
    let width: Int
    let height: Int
    let tiles: [UInt8]
}

struct OSFocusContext: Codable, Equatable, Sendable {
    let frontmost_app: String
    let frontmost_pid: Int32
    let window_title: String
    let focused_role: String
    let focused_subrole: String
    let focused_element_hash: UInt64
    let is_editable: Bool
    let is_single_line: Bool
    let is_secure: Bool
    let selected_range_loc: Int?
    let selected_range_len: Int?
    let selected_text: String
    let prefix_context: String
    let suffix_context: String
    let active_url: String
    let human_cursor_xy: [Int]?
}

struct ObservationResult: Codable {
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
}

enum SpeechContextCatalog {
    private struct Snapshot {
        let timestamp: TimeInterval
        let strings: [String]
        let appAliases: [String]
        let aliasToPath: [String: String]
        let entries: [(alias: String, path: String)]
    }

    private static let lock = NSLock()
    private static var cache: Snapshot?
    private static var warming = false

    static func warm() {
        let shouldStart: Bool = {
            lock.lock()
            defer { lock.unlock() }
            let now = ProcessInfo.processInfo.systemUptime
            if let cache, now - cache.timestamp < 120 { return false }
            if warming { return false }
            warming = true
            return true
        }()
        guard shouldStart else { return }
        Task.detached(priority: .utility) {
            let snapshot = buildSnapshot()
            lock.withLock {
                cache = snapshot
                warming = false
            }
        }
    }

    private static func currentSnapshot(forceRefresh: Bool = false) -> Snapshot {
        if !forceRefresh {
            let cached: Snapshot? = {
                lock.lock()
                defer { lock.unlock() }
                return cache
            }()
            if let cached {
                if ProcessInfo.processInfo.systemUptime - cached.timestamp >= 120 {
                    warm()
                }
                return cached
            }
        }
        let snapshot = buildSnapshot()
        lock.lock()
        cache = snapshot
        warming = false
        lock.unlock()
        return snapshot
    }

    static func contextualStrings() -> [String] {
        return currentSnapshot().strings
    }

    static func installedAppAliases() -> [String] {
        return currentSnapshot().appAliases
    }

    private static func normalizeCompact(_ text: String) -> String {
        let lower = text.lowercased()
        var out = String()
        out.reserveCapacity(lower.count)
        for ch in lower {
            if ch == " " || ch == "-" || ch == "_" || ch == "." || ch == "\t" {
                continue
            }
            out.append(ch)
        }
        return out
    }

    private static func levenshtein(_ lhs: String, _ rhs: String) -> Int {
        let a = Array(lhs)
        let b = Array(rhs)
        if a.isEmpty { return b.count }
        if b.isEmpty { return a.count }
        var prev = Array(0...b.count)
        var curr = [Int](repeating: 0, count: b.count + 1)
        for i in 1...a.count {
            curr[0] = i
            for j in 1...b.count {
                let cost = a[i - 1] == b[j - 1] ? 0 : 1
                curr[j] = min(
                    prev[j] + 1,
                    curr[j - 1] + 1,
                    prev[j - 1] + cost
                )
            }
            swap(&prev, &curr)
        }
        return prev[b.count]
    }

    private static func resolveInSnapshot(_ cleaned: String, snapshot: Snapshot) -> (displayName: String, bundlePath: String)? {
        let lowerKey = cleaned.lowercased()
        if let path = snapshot.aliasToPath[lowerKey] {
            let display = snapshot.entries.first(where: { $0.path == path && $0.alias.lowercased() == lowerKey })?.alias ?? cleaned
            return (display, path)
        }

        let normQuery = normalizeCompact(cleaned)
        guard !normQuery.isEmpty else { return nil }

        if let exactNorm = snapshot.entries.first(where: { normalizeCompact($0.alias) == normQuery }) {
            return (exactNorm.alias, exactNorm.path)
        }

        if normQuery.count >= 4 {
            struct Candidate {
                let alias: String
                let path: String
                let dist: Int
                let maxLen: Int
                let similarity: Double
            }
            var bestByPath: [String: Candidate] = [:]
            for entry in snapshot.entries {
                let normAlias = normalizeCompact(entry.alias)
                guard !normAlias.isEmpty, abs(normAlias.count - normQuery.count) <= 3 else { continue }
                let dist = levenshtein(normQuery, normAlias)
                let maxLen = max(normQuery.count, normAlias.count)
                let sim = 1.0 - Double(dist) / Double(maxLen)
                let cand = Candidate(alias: entry.alias, path: entry.path, dist: dist, maxLen: maxLen, similarity: sim)
                if let existing = bestByPath[entry.path] {
                    if cand.dist < existing.dist || (cand.dist == existing.dist && cand.similarity > existing.similarity) {
                        bestByPath[entry.path] = cand
                    }
                } else {
                    bestByPath[entry.path] = cand
                }
            }
            let sorted = bestByPath.values.sorted {
                if $0.dist != $1.dist { return $0.dist < $1.dist }
                return $0.similarity > $1.similarity
            }
            if let best = sorted.first {
                let qualifies = (best.dist <= 1) || (best.maxLen >= 7 && best.similarity >= 0.85)
                let clearlyBetter = sorted.count < 2
                    || best.dist < sorted[1].dist
                    || (best.similarity - sorted[1].similarity >= 0.08)
                if qualifies && clearlyBetter {
                    return (best.alias, best.path)
                }
            }
        }

        if cleaned.count >= 2 {
            var matchedEntries: [(alias: String, path: String)] = []
            var distinctPaths = Set<String>()
            for entry in snapshot.entries {
                let normAlias = normalizeCompact(entry.alias)
                if entry.alias.localizedCaseInsensitiveContains(cleaned) || normAlias.contains(normQuery) {
                    matchedEntries.append(entry)
                    distinctPaths.insert(entry.path)
                }
            }
            if distinctPaths.count == 1, let firstMatch = matchedEntries.first {
                return (firstMatch.alias, firstMatch.path)
            }
        }

        return nil
    }

    static func resolveApp(named query: String) -> (displayName: String, bundlePath: String)? {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        if trimmed.hasPrefix("/"), trimmed.lowercased().hasSuffix(".app"),
           FileManager.default.fileExists(atPath: trimmed) {
            let display = URL(fileURLWithPath: trimmed).deletingPathExtension().lastPathComponent
            return (display, trimmed)
        }
        var cleaned = trimmed
        if cleaned.lowercased().hasSuffix(".app"), cleaned.count > 4 {
            cleaned = String(cleaned.dropLast(4)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        guard !cleaned.isEmpty else { return nil }

        let snap = currentSnapshot()
        if let resolved = resolveInSnapshot(cleaned, snapshot: snap) {
            return resolved
        }
        if ProcessInfo.processInfo.systemUptime - snap.timestamp > 5.0 {
            let refreshed = currentSnapshot(forceRefresh: true)
            return resolveInSnapshot(cleaned, snapshot: refreshed)
        }
        return nil
    }

    static func closestAppNames(to query: String, limit: Int = 5) -> [String] {
        guard limit > 0 else { return [] }
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let normQuery = normalizeCompact(trimmed)
        let snap = currentSnapshot()

        struct Ranked {
            let alias: String
            let path: String
            let containsRank: Int
            let dist: Int
            let lenDiff: Int
        }
        var bestByPath: [String: Ranked] = [:]
        for entry in snap.entries {
            let normAlias = normalizeCompact(entry.alias)
            let contains = !trimmed.isEmpty && (
                entry.alias.localizedCaseInsensitiveContains(trimmed)
                || (!normQuery.isEmpty && (normAlias.contains(normQuery) || normQuery.contains(normAlias)))
            )
            let containsRank = contains ? 0 : 1
            let dist = normQuery.isEmpty ? normAlias.count : levenshtein(normQuery, normAlias)
            let lenDiff = abs(normAlias.count - normQuery.count)
            let item = Ranked(alias: entry.alias, path: entry.path, containsRank: containsRank, dist: dist, lenDiff: lenDiff)
            if let existing = bestByPath[entry.path] {
                if (item.containsRank, item.dist, item.lenDiff) < (existing.containsRank, existing.dist, existing.lenDiff) {
                    bestByPath[entry.path] = item
                }
            } else {
                bestByPath[entry.path] = item
            }
        }

        let sorted = bestByPath.values.sorted {
            if $0.containsRank != $1.containsRank { return $0.containsRank < $1.containsRank }
            if $0.dist != $1.dist { return $0.dist < $1.dist }
            if $0.lenDiff != $1.lenDiff { return $0.lenDiff < $1.lenDiff }
            return $0.alias.localizedCaseInsensitiveCompare($1.alias) == .orderedAscending
        }

        var result: [String] = []
        var seen = Set<String>()
        for item in sorted {
            if seen.insert(item.alias.lowercased()).inserted {
                result.append(item.alias)
                if result.count >= limit { break }
            }
        }
        return result
    }

    private static func localizedPlistKeys() -> [String] {
        var keys = ["zh_CN", "zh-Hans", "zh_Hans", "en"]
        let current = Locale.current.identifier
        if !keys.contains(current) {
            keys.insert(current, at: 0)
        }
        return keys
    }

    private static func buildSnapshot() -> Snapshot {
        let fm = FileManager.default
        let home = NSHomeDirectory()
        let appDirs = [
            "/Applications",
            home + "/Applications",
            "/Applications/Utilities",
            "/System/Applications",
            "/System/Applications/Utilities"
        ]

        var appAliases = [String]()
        var seenAppAliases = Set<String>()
        var aliasToPath = [String: String]()
        var entries = [(alias: String, path: String)]()
        var seenEntries = Set<String>()
        var terms = [String]()
        var seenTerms = Set<String>()

        func addTerm(_ raw: String) {
            let clean = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard clean.count >= 2, clean.count <= 40, seenTerms.insert(clean.lowercased()).inserted else { return }
            terms.append(clean)
        }

        func addAlias(_ raw: String?, bundlePath: String) {
            guard let raw else { return }
            var name = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            if name.hasSuffix(".app") {
                name = String(name.dropLast(4))
            }
            guard name.count >= 2, name.count <= 48 else { return }
            let lower = name.lowercased()
            if aliasToPath[lower] == nil {
                aliasToPath[lower] = bundlePath
            }
            if seenEntries.insert("\(lower)|\(bundlePath)").inserted {
                entries.append((alias: name, path: bundlePath))
            }
            guard seenAppAliases.insert(lower).inserted else { return }
            appAliases.append(name)
            addTerm(name)
        }

        let localeKeys = localizedPlistKeys()
        for dir in appDirs {
            guard let items = try? fm.contentsOfDirectory(
                at: URL(fileURLWithPath: dir, isDirectory: true),
                includingPropertiesForKeys: nil,
                options: [.skipsHiddenFiles]
            ) else { continue }
            for url in items where url.pathExtension == "app" {
                let bundlePath = url.path
                addAlias(url.deletingPathExtension().lastPathComponent, bundlePath: bundlePath)

                let plistURL = url.appendingPathComponent("Contents/Info.plist")
                if let data = try? Data(contentsOf: plistURL),
                   let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any] {
                    addAlias(plist["CFBundleDisplayName"] as? String, bundlePath: bundlePath)
                    addAlias(plist["CFBundleName"] as? String, bundlePath: bundlePath)
                }

                let loctableURL = url.appendingPathComponent("Contents/Resources/InfoPlist.loctable")
                if let data = try? Data(contentsOf: loctableURL),
                   let table = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any] {
                    for key in localeKeys {
                        if let entry = table[key] as? [String: Any] {
                            addAlias(entry["CFBundleDisplayName"] as? String, bundlePath: bundlePath)
                            addAlias(entry["CFBundleName"] as? String, bundlePath: bundlePath)
                        }
                    }
                }

                for lproj in ["zh_CN.lproj", "zh-Hans.lproj", "en.lproj"] {
                    let stringsURL = url.appendingPathComponent("Contents/Resources/\(lproj)/InfoPlist.strings")
                    if let data = try? Data(contentsOf: stringsURL),
                       let entry = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any] {
                        addAlias(entry["CFBundleDisplayName"] as? String, bundlePath: bundlePath)
                        addAlias(entry["CFBundleName"] as? String, bundlePath: bundlePath)
                    }
                }
            }
        }

        let workspaceRoots = [
            home + "/Desktop",
            home + "/Documents",
            home + "/Github",
            home + "/Projects",
            home + "/Developer",
            home + "/Workspace",
            home + "/working/github",
            home + "/working/gitbfb"
        ]
        for root in workspaceRoots where fm.fileExists(atPath: root) {
            guard let items = try? fm.contentsOfDirectory(
                at: URL(fileURLWithPath: root, isDirectory: true),
                includingPropertiesForKeys: [.isDirectoryKey],
                options: [.skipsHiddenFiles]
            ) else { continue }
            var dirCount = 0
            for url in items {
                guard (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true else { continue }
                addTerm(url.lastPathComponent)
                dirCount += 1
                if dirCount >= 24 || terms.count >= 120 { break }
            }
            if terms.count >= 120 { break }
        }

        let sortedApps = appAliases.sorted {
            $0.localizedCaseInsensitiveCompare($1) == .orderedAscending
        }
        return Snapshot(
            timestamp: ProcessInfo.processInfo.systemUptime,
            strings: Array(terms.prefix(120)),
            appAliases: sortedApps,
            aliasToPath: aliasToPath,
            entries: entries
        )
    }
}

private final class StreamOutputHandler: NSObject, SCStreamOutput, SCStreamDelegate {
    var onFrame: ((CVPixelBuffer, CFAbsoluteTime) -> Void)?
    var onError: ((Error) -> Void)?

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .screen,
              sampleBuffer.isValid,
              let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else {
            return
        }
        onFrame?(pixelBuffer, CFAbsoluteTimeGetCurrent())
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        onError?(error)
    }
}

final class ScreenObserver: @unchecked Sendable {
    static let shared = ScreenObserver()

    static let interactiveAXRoles: Set<String> = [
        "button", "input", "search", "link", "menu", "checkbox",
        "radio", "select", "combo", "tab", "radiogroup", "row", "cell", "slider"
    ]

    static func isInteractiveAX(_ el: UIElement) -> Bool {
        return el.source == "ax" && interactiveAXRoles.contains(el.role)
    }

    private let lock = NSLock()
    private var _latestUIElements: [UIElement] = []
    private var _latestOCRElements: [UIElement] = []
    private var _latestAXRefsByID: [Int: AXUIElement] = [:]
    private var _latestCaptureRect: CGRect = CGDisplayBounds(CGMainDisplayID())
    private var _latestFilter: SCContentFilter?
    private var _axActivatedPIDs = Set<pid_t>()
    private var _lastAXVisited: Int = 0
    private var _lastAXTimedOut: Bool = false
    private var _lastAXElapsedMs: Int = 0

    // Persistent 6fps SCStream live ring buffer
    private let streamQueue = DispatchQueue(label: "skydive.scstream", qos: .userInteractive)
    private let ciContext = CIContext(options: [.useSoftwareRenderer: false])
    private var _scStream: SCStream?
    private var _streamOutput: StreamOutputHandler?
    private var _isStreaming = false
    private var _isStartingStream = false
    private var _latestStreamPixelBuffer: CVPixelBuffer?
    private var _latestFullResCGImage: CGImage?
    private var _latestStreamTime: CFAbsoluteTime = 0
    private var _latestStreamThumb: [UInt8]?
    private var _latestActiveTiles: Int = 16
    private var _latestGlobalDiff: Double = 1.0
    private var _streamFrameSeq: UInt64 = 0
    private var _cachedObservation: ObservationResult?
    private var _cachedObsTime: CFAbsoluteTime = 0
    private var _cachedObsPID: pid_t = -1
    private var _obsCacheDirty: Bool = true
    private var _dirtyMotionFrames: Int = 0
    private var _latestObservationEpoch: UInt64 = 0
    private var _latestObservedPID: pid_t = -1
    private var _latestObservedMode: String = "display"

    // Round 7: Dirty-Rect Incremental Vision OCR cache
    private var _lastOCRTileGrid: OCRTileGrid?
    private var _lastOCRHash: UInt64 = 0
    private var _lastOCRPID: pid_t = -1
    private var _lastOCRFast: Bool = false
    private var _lastOCRCaptureRect: CGRect = .zero
    private var _lastOCRElements: [UIElement] = []
    private var _lastOCRMode: String = "none"

    // Round 7: App-switch & VAD speech_onset pre-indexing
    private var _workspaceActivateObserver: NSObjectProtocol?
    private var _isPreindexing: Bool = false
    private var _preindexSuppressed: Bool = false
    private var _activeActionCount: Int = 0
    private var _preindexTask: Task<Void, Never>?
    private var _lastPreindexTs: CFAbsoluteTime = 0

    // v3.0: Dynamic multi-display stream tracking, popup AXObserver, OSFocusContext & secure cache
    private var _currentStreamDisplayID: CGDirectDisplayID = CGMainDisplayID()
    private var _currentStreamBounds: CGRect = CGDisplayBounds(CGMainDisplayID())
    private var _lastPopupBounds: CGRect?
    private var _lastPopupTs: CFAbsoluteTime = 0
    private var _popupAXObserver: AXObserver?
    private var _popupObservedPID: pid_t = -1
    private var _secureCachePID: pid_t = -1
    private var _secureCacheHash: UInt64 = 0
    private var _secureCacheValue: Bool = false
    private var _secureCacheTs: CFAbsoluteTime = 0
    private var _lastFocusContext: OSFocusContext?
    private var _lastFocusPushTs: CFAbsoluteTime = 0
    private var _lastFrameDiffScore: Double = 0.0
    private var _focusPollTimer: DispatchSourceTimer?
    private var _preferredTargetPID: pid_t = -1
    private var _pinnedTargetPID: Bool = false
    private var _lastMutationTs: CFAbsoluteTime = 0
    private var _lastMutationSeq: UInt64 = 0

    var isTargetPinned: Bool {
        withLock { _pinnedTargetPID }
    }

    var onOSFocusContextChanged: ((OSFocusContext) -> Void)?
    var onDesktopEvent: (([String: Any]) -> Void)?

    var installedApps: [String] {
        SpeechContextCatalog.installedAppAliases()
    }

    private init() {}

    var latestUIElements: [UIElement] {
        lock.lock()
        defer { lock.unlock() }
        return _latestUIElements
    }

    var latestOCRElements: [UIElement] {
        lock.lock()
        defer { lock.unlock() }
        return _latestOCRElements
    }

    var latestCaptureRect: CGRect {
        lock.lock()
        defer { lock.unlock() }
        return _latestCaptureRect
    }

    var latestActiveTiles: Int {
        lock.lock()
        defer { lock.unlock() }
        return _isStreaming ? _latestActiveTiles : 0
    }

    var latestGlobalDiff: Double {
        lock.lock()
        defer { lock.unlock() }
        return _isStreaming ? _latestGlobalDiff : 0.0
    }

    var lastAXDiagnostics: (visited: Int, timedOut: Bool, elapsedMs: Int) {
        lock.lock()
        defer { lock.unlock() }
        return (_lastAXVisited, _lastAXTimedOut, _lastAXElapsedMs)
    }

    func latestElement(for id: Int) -> UIElement? {
        lock.lock()
        defer { lock.unlock() }
        return _latestUIElements.first(where: { $0.id == id })
    }

    func latestAXRef(for id: Int) -> AXUIElement? {
        lock.lock()
        defer { lock.unlock() }
        return _latestAXRefsByID[id]
    }

    private func latestFilterSnapshot() -> SCContentFilter? {
        lock.lock()
        defer { lock.unlock() }
        return _latestFilter
    }

    private func updateLatestObservation(
        elements: [UIElement],
        captureRect: CGRect,
        axRefs: [Int: AXUIElement] = [:],
        filter: SCContentFilter? = nil,
        ocrElements: [UIElement] = []
    ) {
        lock.lock()
        _latestUIElements = elements
        _latestOCRElements = ocrElements
        _latestCaptureRect = captureRect
        _latestAXRefsByID = axRefs
        if let f = filter {
            _latestFilter = f
        }
        lock.unlock()
    }

    static func isWindowObservationStale(
        observedPID: pid_t,
        observedMode: String,
        observedRect: CGRect,
        currentFrontPID: pid_t,
        ownPID: pid_t,
        currentWindowRect: CGRect?
    ) -> (stale: Bool, reason: String?) {
        guard observedPID > 0, observedMode == "window" else {
            return (false, nil)
        }
        if currentFrontPID > 0 && currentFrontPID != ownPID && currentFrontPID != observedPID {
            return (true, "stale_observation: frontmost app changed from pid \(observedPID) to \(currentFrontPID)")
        }
        if let cur = currentWindowRect {
            if abs(cur.minX - observedRect.minX) > 28
                || abs(cur.minY - observedRect.minY) > 28
                || abs(cur.width - observedRect.width) > 40
                || abs(cur.height - observedRect.height) > 40 {
                return (true, "stale_observation: target window moved or resized")
            }
        }
        return (false, nil)
    }

    static func isStreamFrameFreshAfterMutation(
        streamTs: CFAbsoluteTime,
        streamSeq: UInt64,
        lastMutationTs: CFAbsoluteTime,
        lastMutationSeq: UInt64,
        now: CFAbsoluteTime
    ) -> Bool {
        guard streamTs > 0 && (now - streamTs) < 0.85 else {
            return false
        }
        if lastMutationTs > 0 && (now - lastMutationTs) <= 2.0 {
            return streamTs >= (lastMutationTs + 0.05) && streamSeq > lastMutationSeq
        }
        return true
    }

    static func isElementOrAncestorSecure(_ element: AXUIElement, maxDepth: Int = 6) -> Bool {
        var current: AXUIElement? = element
        var depth = 0
        while let el = current, depth <= maxDepth {
            AXUIElementSetMessagingTimeout(el, 0.12)
            var roleRef: CFTypeRef?
            let role = (AXUIElementCopyAttributeValue(el, kAXRoleAttribute as CFString, &roleRef) == .success)
                ? (roleRef as? String)
                : nil
            var subroleRef: CFTypeRef?
            let subrole = (AXUIElementCopyAttributeValue(el, kAXSubroleAttribute as CFString, &subroleRef) == .success)
                ? (subroleRef as? String)
                : nil
            if role == "AXSecureTextField" || subrole == "AXSecureTextField" {
                return true
            }
            var parentRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(el, kAXParentAttribute as CFString, &parentRef) == .success,
               let parent = parentRef,
               CFGetTypeID(parent) == AXUIElementGetTypeID() {
                current = (parent as! AXUIElement)
                depth += 1
            } else {
                break
            }
        }
        return false
    }

    func invalidateSecureCache() {
        withLock {
            _secureCacheTs = 0
            _secureCachePID = -1
            _secureCacheHash = 0
            _secureCacheValue = false
        }
    }

    static func computeElementHash(pid: pid_t, role: String, subrole: String, frame: CGRect?) -> UInt64 {
        var h: UInt64 = 14695981039346656037
        func mix(_ v: UInt64) {
            h ^= v
            h &*= 1099511628211
        }
        mix(UInt64(bitPattern: Int64(pid)))
        for b in role.utf8 { mix(UInt64(b)) }
        mix(0xFF)
        for b in subrole.utf8 { mix(UInt64(b)) }
        if let f = frame {
            mix(UInt64(bitPattern: Int64(Int(f.origin.x.rounded()))))
            mix(UInt64(bitPattern: Int64(Int(f.origin.y.rounded()))))
            mix(UInt64(bitPattern: Int64(Int(f.width.rounded()))))
            mix(UInt64(bitPattern: Int64(Int(f.height.rounded()))))
        }
        return h
    }

    static func classifyFocusEditability(
        role: String,
        subrole: String,
        hasAXEditable: Bool,
        hasSelectedTextRange: Bool,
        hasInsertionLineNumber: Bool,
        isSecure: Bool
    ) -> (isEditable: Bool, isSingleLine: Bool) {
        let lowerRole = role.lowercased()
        let lowerSub = subrole.lowercased()
        if isSecure || lowerRole == "axsecuretextfield" || lowerSub == "axsecuretextfield" {
            return (true, true)
        }
        if lowerSub == "axsearchfield" {
            return (true, true)
        }
        if lowerRole == "axtextfield" {
            return (true, true)
        }
        if lowerRole == "axtextarea" || lowerRole == "axlayoutarea" || lowerRole == "axcombobox" {
            return (true, false)
        }
        let editable = hasAXEditable || hasSelectedTextRange || hasInsertionLineNumber
        return (editable, false)
    }

    static func screenContaining(cgPoint: CGPoint) -> NSScreen? {
        guard !NSScreen.screens.isEmpty else { return nil }
        let primaryHeight = NSScreen.screens.first?.frame.height ?? 0
        for screen in NSScreen.screens {
            let nsRect = screen.frame
            let cgRect = CGRect(
                x: nsRect.origin.x,
                y: primaryHeight - nsRect.maxY,
                width: nsRect.width,
                height: nsRect.height
            )
            if cgRect.contains(cgPoint) {
                return screen
            }
        }
        return NSScreen.screens.first
    }

    static func cgPointToCocoa(_ cgPoint: CGPoint, on screen: NSScreen? = nil) -> NSPoint {
        let primaryHeight = NSScreen.screens.first?.frame.height ?? (screen?.frame.height ?? 0)
        return NSPoint(x: cgPoint.x, y: primaryHeight - cgPoint.y)
    }

    static func displayIDContaining(rect: CGRect) -> CGDirectDisplayID {
        let mid = CGPoint(x: rect.midX, y: rect.midY)
        var displays = [CGDirectDisplayID](repeating: 0, count: 16)
        var count: UInt32 = 0
        if CGGetDisplaysWithPoint(mid, 16, &displays, &count) == .success, count > 0 {
            return displays[0]
        }
        var active = [CGDirectDisplayID](repeating: 0, count: 16)
        var aCount: UInt32 = 0
        if CGGetActiveDisplayList(16, &active, &aCount) == .success, aCount > 0 {
            var bestID = CGMainDisplayID()
            var bestArea: CGFloat = 0
            for i in 0..<Int(aCount) {
                let dBounds = CGDisplayBounds(active[i])
                let inter = dBounds.intersection(rect)
                if !inter.isNull {
                    let area = inter.width * inter.height
                    if area > bestArea {
                        bestArea = area
                        bestID = active[i]
                    }
                }
            }
            return bestID
        }
        return CGMainDisplayID()
    }

    static func unionWindowAndPopupRect(windowRect: CGRect, popupRect: CGRect?, displayBounds: CGRect) -> CGRect {
        guard let pop = popupRect, !pop.isEmpty else {
            return windowRect
        }
        let merged = windowRect.union(pop).intersection(displayBounds)
        return (!merged.isNull && merged.width >= 60 && merged.height >= 60) ? merged : windowRect
    }

    static func frameDiffScore(prev: [UInt8], curr: [UInt8]) -> Double {
        guard prev.count == curr.count, !prev.isEmpty else { return 1.0 }
        var sum = 0
        for i in 0..<prev.count {
            sum += abs(Int(curr[i]) - Int(prev[i]))
        }
        return Double(sum) / (Double(prev.count) * 255.0)
    }

    func latestPopupRect(maxAgeSec: TimeInterval = 2.5) -> CGRect? {
        return withLock {
            guard let rect = _lastPopupBounds, (CFAbsoluteTimeGetCurrent() - _lastPopupTs) <= maxAgeSec else {
                return nil
            }
            return rect
        }
    }

    func clearLastPopupBounds() {
        withLock {
            _lastPopupBounds = nil
            _lastPopupTs = 0
        }
    }

    func recordPopupOpened(bounds: CGRect, reason: String) {
        withLock {
            _lastPopupBounds = bounds
            _lastPopupTs = CFAbsoluteTimeGetCurrent()
            _obsCacheDirty = true
        }
        onDesktopEvent?([
            "type": "desktop.event",
            "kind": "popup_or_menu_opened",
            "reason": reason,
            "bounds": [
                Int(bounds.origin.x.rounded()),
                Int(bounds.origin.y.rounded()),
                Int(bounds.width.rounded()),
                Int(bounds.height.rounded())
            ]
        ])
    }

    func enableAXForApp(pid: pid_t) {
        guard pid > 0, pid != ProcessInfo.processInfo.processIdentifier, AXIsProcessTrusted() else { return }
        let appEl = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appEl, 0.08)
        AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
    }

    private func registerPopupObserver(for pid: pid_t) {
        guard pid > 0, pid != ProcessInfo.processInfo.processIdentifier, AXIsProcessTrusted() else { return }
        let alreadySame = withLock { _popupObservedPID == pid && _popupAXObserver != nil }
        if alreadySame { return }

        let oldObs = withLock { () -> AXObserver? in
            let o = _popupAXObserver
            _popupAXObserver = nil
            _popupObservedPID = -1
            return o
        }
        if let oldObs {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(oldObs), .commonModes)
        }

        var obs: AXObserver?
        let callback: AXObserverCallback = { _, element, notification, _ in
            let noteStr = notification as String
            if noteStr == (kAXFocusedUIElementChangedNotification as String) {
                ScreenObserver.shared.invalidateObservationCache()
                ScreenObserver.shared.pushFocusContextNow()
                return
            }
            var posVal: CFTypeRef?
            var sizeVal: CFTypeRef?
            var rect = CGRect.zero
            if AXUIElementCopyAttributeValue(element, kAXPositionAttribute as CFString, &posVal) == .success,
               AXUIElementCopyAttributeValue(element, kAXSizeAttribute as CFString, &sizeVal) == .success,
               let pv = posVal, let sv = sizeVal {
                var pt = CGPoint.zero
                var sz = CGSize.zero
                if AXValueGetValue(pv as! AXValue, .cgPoint, &pt) && AXValueGetValue(sv as! AXValue, .cgSize, &sz) {
                    rect = CGRect(origin: pt, size: sz)
                }
            }
            if rect.width >= 20 && rect.height >= 20 {
                ScreenObserver.shared.recordPopupOpened(bounds: rect, reason: noteStr)
            } else {
                ScreenObserver.shared.invalidateObservationCache()
                ScreenObserver.shared.onDesktopEvent?([
                    "type": "desktop.event",
                    "kind": "popup_or_menu_opened",
                    "reason": noteStr
                ])
            }
        }
        guard AXObserverCreate(pid, callback, &obs) == .success, let observer = obs else { return }
        let appEl = AXUIElementCreateApplication(pid)
        AXObserverAddNotification(observer, appEl, kAXMenuOpenedNotification as CFString, nil)
        AXObserverAddNotification(observer, appEl, kAXSheetCreatedNotification as CFString, nil)
        AXObserverAddNotification(observer, appEl, kAXFocusedUIElementChangedNotification as CFString, nil)
        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(observer), .commonModes)
        withLock {
            _popupAXObserver = observer
            _popupObservedPID = pid
        }
    }

    func startFocusContextMonitor() {
        registerWorkspaceActivationObserverIfNeeded()
        if let front = NSWorkspace.shared.frontmostApplication {
            enableAXForApp(pid: front.processIdentifier)
            registerPopupObserver(for: front.processIdentifier)
        }
        let alreadyRunning = withLock { _focusPollTimer != nil }
        if alreadyRunning { return }
        let timer = DispatchSource.makeTimerSource(queue: DispatchQueue.global(qos: .utility))
        timer.schedule(deadline: .now() + 0.3, repeating: 0.45)
        timer.setEventHandler { [weak self] in
            guard let self else { return }
            guard self.onOSFocusContextChanged != nil else { return }
            let ctx = self.probeFocusedElementContext(includeHumanCursor: false)
            let shouldPush = self.withLock { () -> Bool in
                let now = CFAbsoluteTimeGetCurrent()
                if self._lastFocusContext != ctx && (now - self._lastFocusPushTs) >= 0.12 {
                    self._lastFocusContext = ctx
                    self._lastFocusPushTs = now
                    return true
                }
                return false
            }
            if shouldPush {
                self.onOSFocusContextChanged?(ctx)
            }
        }
        timer.resume()
        withLock { _focusPollTimer = timer }
    }

    private func axStringAttribute(_ el: AXUIElement, _ attr: String) -> String? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, attr as CFString, &ref) == .success, let val = ref else {
            return nil
        }
        return val as? String
    }

    private func axRangeSubstring(_ el: AXUIElement, location: Int, length: Int) -> String? {
        guard length > 0, location >= 0 else { return "" }
        var range = CFRange(location: location, length: length)
        guard let rangeVal = AXValueCreate(.cfRange, &range) else { return nil }
        var outRef: CFTypeRef?
        let err = AXUIElementCopyParameterizedAttributeValue(
            el,
            kAXStringForRangeParameterizedAttribute as CFString,
            rangeVal,
            &outRef
        )
        guard err == .success, let s = outRef as? String else { return nil }
        return s
    }

    func setPreferredTargetPID(_ pid: pid_t, pin: Bool = false) {
        let ownPID = ProcessInfo.processInfo.processIdentifier
        guard pid > 0, pid != ownPID else { return }
        withLock {
            _preferredTargetPID = pid
            _pinnedTargetPID = pin
        }
        enableAXForApp(pid: pid)
    }

    func resolveEffectiveTargetApp() -> (name: String, pid: pid_t) {
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let (prefPID, isPinned) = withLock { (_preferredTargetPID, _pinnedTargetPID) }
        if isPinned,
           prefPID > 0,
           prefPID != ownPID,
           let prefApp = NSRunningApplication(processIdentifier: prefPID),
           !prefApp.isTerminated,
           prefApp.bundleIdentifier != "com.apple.loginwindow" {
            return (prefApp.localizedName ?? "Unknown", prefPID)
        }

        if let front = NSWorkspace.shared.frontmostApplication,
           front.activationPolicy == .regular,
           front.processIdentifier != ownPID,
           front.bundleIdentifier != "com.apple.loginwindow",
           !front.isTerminated {
            let pid = front.processIdentifier
            withLock { _preferredTargetPID = pid }
            return (front.localizedName ?? "Unknown", pid)
        }

        if prefPID > 0,
           prefPID != ownPID,
           let prefApp = NSRunningApplication(processIdentifier: prefPID),
           !prefApp.isTerminated,
           prefApp.bundleIdentifier != "com.apple.loginwindow" {
            return (prefApp.localizedName ?? "Unknown", prefPID)
        }

        let regularCandidates = NSWorkspace.shared.runningApplications.filter { app in
            app.activationPolicy == .regular
                && app.processIdentifier != ownPID
                && app.bundleIdentifier != "com.apple.loginwindow"
                && !app.isTerminated
        }
        if AXIsProcessTrusted() {
            for app in regularCandidates {
                let appEl = AXUIElementCreateApplication(app.processIdentifier)
                AXUIElementSetMessagingTimeout(appEl, 0.08)
                var winsRef: CFTypeRef?
                if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &winsRef) == .success,
                   let wins = winsRef as? [AXUIElement],
                   !wins.isEmpty {
                    let pid = app.processIdentifier
                    withLock { _preferredTargetPID = pid }
                    return (app.localizedName ?? "Unknown", pid)
                }
            }
        }
        if let first = regularCandidates.first {
            let pid = first.processIdentifier
            withLock { _preferredTargetPID = pid }
            return (first.localizedName ?? "Unknown", pid)
        }
        return ("Unknown", -1)
    }

    func axPrimaryWindowInfo(pid: pid_t) -> (rect: CGRect, title: String, windowEl: AXUIElement)? {
        guard pid > 0, AXIsProcessTrusted() else { return nil }
        let appEl = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appEl, 0.15)

        func extractWindow(_ winEl: AXUIElement) -> (rect: CGRect, title: String, windowEl: AXUIElement)? {
            AXUIElementSetMessagingTimeout(winEl, 0.15)
            guard let pos = axPointAttr(winEl, kAXPositionAttribute),
                  let sz = axSizeAttr(winEl, kAXSizeAttribute),
                  sz.width >= 160, sz.height >= 120 else {
                return nil
            }
            let title = axStringAttribute(winEl, kAXTitleAttribute) ?? ""
            return (rect: CGRect(origin: pos, size: sz), title: title, windowEl: winEl)
        }

        var focusedRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXFocusedWindowAttribute as CFString, &focusedRef) == .success,
           let fw = focusedRef,
           CFGetTypeID(fw) == AXUIElementGetTypeID(),
           let info = extractWindow(fw as! AXUIElement) {
            return info
        }

        var winsRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &winsRef) == .success,
           let wins = winsRef as? [AXUIElement] {
            for win in wins {
                if let info = extractWindow(win) {
                    return info
                }
            }
        }
        return nil
    }

    func resolveFocusedOrPrimaryEditableAXElement(pid: pid_t? = nil) -> AXUIElement? {
        guard AXIsProcessTrusted() else { return nil }
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let targetPID = (pid != nil && pid! > 0) ? pid! : resolveEffectiveTargetApp().pid
        guard targetPID > 0, targetPID != ownPID else { return nil }
        if NSRunningApplication(processIdentifier: targetPID)?.bundleIdentifier == "com.apple.loginwindow" {
            return nil
        }

        let sys = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(sys, 0.05)
        var sysFocusedRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(sys, kAXFocusedUIElementAttribute as CFString, &sysFocusedRef) == .success,
           let f = sysFocusedRef,
           CFGetTypeID(f) == AXUIElementGetTypeID() {
            let el = f as! AXUIElement
            var elPID: pid_t = -1
            if AXUIElementGetPid(el, &elPID) == .success, elPID == targetPID {
                return el
            }
        }

        let appEl = AXUIElementCreateApplication(targetPID)
        AXUIElementSetMessagingTimeout(appEl, 0.12)
        var appFocusedRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXFocusedUIElementAttribute as CFString, &appFocusedRef) == .success,
           let f = appFocusedRef,
           CFGetTypeID(f) == AXUIElementGetTypeID() {
            let el = f as! AXUIElement
            let role = axStringAttribute(el, kAXRoleAttribute) ?? ""
            if !role.isEmpty && role != "AXApplication" {
                return el
            }
        }

        guard let winEl = axPrimaryWindowInfo(pid: targetPID)?.windowEl else {
            return nil
        }
        var queue: [AXUIElement] = [winEl]
        var head = 0
        var visited = 0
        let maxNodes = 120
        while head < queue.count && visited < maxNodes {
            let cur = queue[head]
            head += 1
            visited += 1
            AXUIElementSetMessagingTimeout(cur, 0.05)
            let role = axStringAttribute(cur, kAXRoleAttribute) ?? ""
            if role == "AXTextArea" || role == "AXTextField" {
                return cur
            }
            if role == "AXWebArea" {
                var editRef: CFTypeRef?
                if AXUIElementCopyAttributeValue(cur, "AXEditable" as CFString, &editRef) == .success,
                   (editRef as? Bool) == true {
                    return cur
                }
            }
            var chRef: CFTypeRef?
            if AXUIElementCopyAttributeValue(cur, kAXChildrenAttribute as CFString, &chRef) == .success,
               let children = chRef as? [AXUIElement] {
                for ch in children.prefix(40) {
                    if queue.count >= maxNodes { break }
                    queue.append(ch)
                }
            }
        }
        return nil
    }

    func pushFocusContextNow() {
        let ctx = probeFocusedElementContext(includeHumanCursor: false)
        withLock {
            _lastFocusContext = ctx
            _lastFocusPushTs = CFAbsoluteTimeGetCurrent()
        }
        onOSFocusContextChanged?(ctx)
    }

    func probeFocusedElementContext(includeHumanCursor: Bool = true) -> OSFocusContext {
        let target = resolveEffectiveTargetApp()
        let frontName = target.name
        let frontPID = target.pid
        let activeURL: String = BrowserBridge.isSupportedBrowser(frontName)
            ? ((BrowserBridge.shared.getActiveURLSync(appName: frontName, preferredPID: frontPID)["url"] as? String) ?? "")
            : ""
        let winTitle = findFrontmostWindowViaCG(pid: frontPID, frontName: frontName)?.title
            ?? axPrimaryWindowInfo(pid: frontPID)?.title
            ?? ""

        var cursorXY: [Int]? = nil
        if includeHumanCursor, let loc = CGEvent(source: nil)?.location {
            let rect = latestCaptureRect
            if rect.width > 0 && rect.height > 0 {
                let nx = max(0, min(1000, Int(((loc.x - rect.origin.x) / rect.width * 1000.0).rounded())))
                let ny = max(0, min(1000, Int(((loc.y - rect.origin.y) / rect.height * 1000.0).rounded())))
                cursorXY = [nx, ny]
            }
        }

        guard AXIsProcessTrusted(),
              let el = resolveFocusedOrPrimaryEditableAXElement(pid: frontPID) else {
            return OSFocusContext(
                frontmost_app: frontName,
                frontmost_pid: frontPID,
                window_title: winTitle,
                focused_role: "",
                focused_subrole: "",
                focused_element_hash: 0,
                is_editable: false,
                is_single_line: false,
                is_secure: false,
                selected_range_loc: nil,
                selected_range_len: nil,
                selected_text: "",
                prefix_context: "",
                suffix_context: "",
                active_url: activeURL,
                human_cursor_xy: cursorXY
            )
        }

        AXUIElementSetMessagingTimeout(el, 0.05)
        let role = axStringAttribute(el, kAXRoleAttribute) ?? ""
        let subrole = axStringAttribute(el, kAXSubroleAttribute) ?? ""

        var frame: CGRect? = nil
        var posRef: CFTypeRef?
        var szRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &posRef) == .success,
           AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &szRef) == .success,
           let pv = posRef, let sv = szRef {
            var pt = CGPoint.zero
            var sz = CGSize.zero
            if AXValueGetValue(pv as! AXValue, .cgPoint, &pt) && AXValueGetValue(sv as! AXValue, .cgSize, &sz) {
                frame = CGRect(origin: pt, size: sz)
            }
        }
        let elHash = Self.computeElementHash(pid: frontPID, role: role, subrole: subrole, frame: frame)

        // 1.5s secure cache per (pid, elementHash)
        let now = CFAbsoluteTimeGetCurrent()
        let cachedSecure: Bool? = withLock {
            if _secureCachePID == frontPID && _secureCacheHash == elHash && (now - _secureCacheTs) <= 1.5 {
                return _secureCacheValue
            }
            return nil
        }
        let isSecure: Bool
        if let cs = cachedSecure {
            isSecure = cs
        } else {
            let computed = Self.isElementOrAncestorSecure(el)
            withLock {
                _secureCachePID = frontPID
                _secureCacheHash = elHash
                _secureCacheValue = computed
                _secureCacheTs = now
            }
            isSecure = computed
        }

        var editableAttr: CFTypeRef?
        let hasAXEditable = (AXUIElementCopyAttributeValue(el, "AXEditable" as CFString, &editableAttr) == .success)
            && ((editableAttr as? Bool) == true)

        var rangeRef: CFTypeRef?
        var selLoc: Int? = nil
        var selLen: Int? = nil
        let hasRange = (AXUIElementCopyAttributeValue(el, kAXSelectedTextRangeAttribute as CFString, &rangeRef) == .success)
        if hasRange, let rv = rangeRef {
            var cfRange = CFRange(location: 0, length: 0)
            if AXValueGetValue(rv as! AXValue, .cfRange, &cfRange) {
                selLoc = max(0, cfRange.location)
                selLen = max(0, cfRange.length)
            }
        }

        var lineRef: CFTypeRef?
        let hasLineNum = (AXUIElementCopyAttributeValue(el, "AXInsertionPointLineNumber" as CFString, &lineRef) == .success)

        let cls = Self.classifyFocusEditability(
            role: role,
            subrole: subrole,
            hasAXEditable: hasAXEditable,
            hasSelectedTextRange: hasRange,
            hasInsertionLineNumber: hasLineNum,
            isSecure: isSecure
        )

        var selectedText = ""
        var prefixContext = ""
        var suffixContext = ""
        if !isSecure {
            if let rawSel = axStringAttribute(el, kAXSelectedTextAttribute), !rawSel.isEmpty {
                selectedText = String(rawSel.prefix(2000))
            }
            if let loc = selLoc {
                let preStart = max(0, loc - 500)
                let preLen = loc - preStart
                if preLen > 0, let pre = axRangeSubstring(el, location: preStart, length: preLen) {
                    prefixContext = String(pre.suffix(500))
                }
                let sufStart = loc + (selLen ?? 0)
                if let suf = axRangeSubstring(el, location: sufStart, length: 200) {
                    suffixContext = String(suf.prefix(200))
                }
            }
            if (prefixContext.isEmpty && suffixContext.isEmpty) || (selectedText.isEmpty && (selLen ?? 0) > 0),
               let fullVal = axStringAttribute(el, kAXValueAttribute),
               !fullVal.isEmpty,
               fullVal.count <= 32000 {
                let ns = fullVal as NSString
                let totalU16 = ns.length
                if let loc = selLoc {
                    let safeLoc = max(0, min(totalU16, loc))
                    let safeEnd = max(safeLoc, min(totalU16, safeLoc + max(0, selLen ?? 0)))
                    if prefixContext.isEmpty && safeLoc > 0 {
                        let preStart = max(0, safeLoc - 500)
                        prefixContext = ns.substring(with: NSRange(location: preStart, length: safeLoc - preStart))
                    }
                    if selectedText.isEmpty && safeEnd > safeLoc {
                        let selReadLen = min(2000, safeEnd - safeLoc)
                        selectedText = ns.substring(with: NSRange(location: safeLoc, length: selReadLen))
                    }
                    if suffixContext.isEmpty && safeEnd < totalU16 {
                        let sufLen = min(200, totalU16 - safeEnd)
                        suffixContext = ns.substring(with: NSRange(location: safeEnd, length: sufLen))
                    }
                } else if prefixContext.isEmpty {
                    prefixContext = String(fullVal.suffix(500))
                }
            }
        }

        return OSFocusContext(
            frontmost_app: frontName,
            frontmost_pid: frontPID,
            window_title: winTitle,
            focused_role: role,
            focused_subrole: subrole,
            focused_element_hash: elHash,
            is_editable: cls.isEditable,
            is_single_line: cls.isSingleLine,
            is_secure: isSecure,
            selected_range_loc: isSecure ? nil : selLoc,
            selected_range_len: isSecure ? nil : selLen,
            selected_text: selectedText,
            prefix_context: prefixContext,
            suffix_context: suffixContext,
            active_url: activeURL,
            human_cursor_xy: cursorXY
        )
    }

    func focusedElementIsSecure() -> Bool {
        guard AXIsProcessTrusted() else { return false }
        let frontPID = resolveEffectiveTargetApp().pid
        guard let el = resolveFocusedOrPrimaryEditableAXElement(pid: frontPID) else {
            return false
        }
        let role = axStringAttribute(el, kAXRoleAttribute) ?? ""
        let subrole = axStringAttribute(el, kAXSubroleAttribute) ?? ""
        let h = Self.computeElementHash(pid: frontPID, role: role, subrole: subrole, frame: nil)
        let now = CFAbsoluteTimeGetCurrent()
        if let cached = withLock({ () -> Bool? in
            if _secureCachePID == frontPID && _secureCacheHash == h && (now - _secureCacheTs) <= 1.5 {
                return _secureCacheValue
            }
            return nil
        }) {
            return cached
        }
        let secure = Self.isElementOrAncestorSecure(el)
        withLock {
            _secureCachePID = frontPID
            _secureCacheHash = h
            _secureCacheValue = secure
            _secureCacheTs = now
        }
        return secure
    }

    func validateLiveActionTarget(expectedPID: pid_t? = nil, expectedEpoch: UInt64? = nil) -> (valid: Bool, reason: String?) {
        let snap = withLock {
            (pid: _latestObservedPID, mode: _latestObservedMode, rect: _latestCaptureRect, epoch: _latestObservationEpoch)
        }
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let effectiveTarget = resolveEffectiveTargetApp()
        let currentFrontPID = effectiveTarget.pid
        if let expEpoch = expectedEpoch, expEpoch > 0, expEpoch != snap.epoch {
            return (false, "stale_observation: observation epoch changed")
        }
        if let expPID = expectedPID, expPID > 0,
           currentFrontPID != expPID && currentFrontPID != ownPID {
            return (false, "stale_observation: frontmost pid changed")
        }
        guard snap.pid > 0, snap.mode == "window" else {
            return (true, nil)
        }
        let frontName = effectiveTarget.name
        let currentWinRect: CGRect? = (currentFrontPID == snap.pid || currentFrontPID == ownPID)
            ? (findFrontmostWindowViaCG(pid: snap.pid, frontName: currentFrontPID == ownPID ? "" : frontName)?.rect
                ?? axPrimaryWindowInfo(pid: snap.pid)?.rect)
            : nil
        let res = Self.isWindowObservationStale(
            observedPID: snap.pid,
            observedMode: snap.mode,
            observedRect: snap.rect,
            currentFrontPID: currentFrontPID,
            ownPID: ownPID,
            currentWindowRect: currentWinRect
        )
        return (!res.stale, res.reason)
    }

    func hasScreenCapturePermission() -> Bool {
        return CGPreflightScreenCaptureAccess()
    }

    @discardableResult
    func requestScreenCapturePermission() -> Bool {
        return CGRequestScreenCaptureAccess()
    }

    private func withLock<T>(_ body: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return body()
    }

    func startLiveStream(targetDisplayID: CGDirectDisplayID? = nil) async {
        guard hasScreenCapturePermission() else { return }
        let desiredID = targetDisplayID ?? withLock { _currentStreamDisplayID }
        let shouldStart = withLock { () -> Bool in
            if _isStartingStream {
                return false
            }
            if _isStreaming && _currentStreamDisplayID == desiredID {
                return false
            }
            _isStartingStream = true
            return true
        }
        guard shouldStart else { return }

        defer {
            withLock { _isStartingStream = false }
        }

        // If switching display, tear down old stream cleanly first
        let oldStream = withLock { () -> SCStream? in
            if _isStreaming {
                let s = _scStream
                _scStream = nil
                _streamOutput = nil
                _isStreaming = false
                _latestStreamPixelBuffer = nil
                _latestStreamThumb = nil
                _obsCacheDirty = true
                return s
            }
            return nil
        }
        if let oldStream {
            try? await oldStream.stopCapture()
        }

        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
            let chosenDisplay = content.displays.first(where: { $0.displayID == desiredID })
                ?? content.displays.first(where: { $0.displayID == CGMainDisplayID() })
                ?? content.displays.first
            guard let targetDisplay = chosenDisplay else {
                return
            }
            let displayID = targetDisplay.displayID
            let displayBounds = CGDisplayBounds(displayID)
            let myPID = ProcessInfo.processInfo.processIdentifier
            let excludedApps = content.applications.filter { $0.processID == myPID }
            let filter = SCContentFilter(display: targetDisplay, excludingApplications: excludedApps, exceptingWindows: [])

            let targetWidth = min(1440, max(1, Int(displayBounds.width.rounded())))
            let scale = Double(targetWidth) / max(1.0, Double(displayBounds.width))
            let targetHeight = max(1, Int((Double(displayBounds.height) * scale).rounded()))

            let cfg = SCStreamConfiguration()
            cfg.width = targetWidth
            cfg.height = targetHeight
            cfg.minimumFrameInterval = CMTime(value: 1, timescale: 12)
            cfg.queueDepth = 3
            cfg.showsCursor = true
            cfg.pixelFormat = kCVPixelFormatType_32BGRA

            let handler = StreamOutputHandler()
            handler.onFrame = { [weak self] pixelBuffer, ts in
                self?.ingestStreamFrame(pixelBuffer, timestamp: ts)
            }
            handler.onError = { [weak self] err in
                fputs("[ScreenObserver] SCStream stopped with error: \(err.localizedDescription)\n", stderr)
                self?.handleStreamStopped()
            }

            let stream = SCStream(filter: filter, configuration: cfg, delegate: handler)
            try stream.addStreamOutput(handler, type: .screen, sampleHandlerQueue: streamQueue)
            try await stream.startCapture()

            withLock {
                _scStream = stream
                _streamOutput = handler
                _isStreaming = true
                _currentStreamDisplayID = displayID
                _currentStreamBounds = displayBounds
            }
            registerWorkspaceActivationObserverIfNeeded()
            fputs("[ScreenObserver] Live SCStream started on display \(displayID) (\(targetWidth)x\(targetHeight) @ 12fps)\n", stderr)
        } catch {
            fputs("[ScreenObserver] Failed to start SCStream: \(error.localizedDescription)\n", stderr)
        }
    }

    func rebindStreamIfNeeded(for windowRect: CGRect) {
        let targetID = Self.displayIDContaining(rect: windowRect)
        let curID = withLock { _currentStreamDisplayID }
        guard targetID != curID else { return }
        onDesktopEvent?([
            "type": "desktop.event",
            "kind": "active_display_changed",
            "display_id": targetID
        ])
        Task { [weak self] in
            await self?.startLiveStream(targetDisplayID: targetID)
        }
    }

    func invalidateObservationCache() {
        withLock {
            _obsCacheDirty = true
            _dirtyMotionFrames += 1
            _lastMutationTs = CFAbsoluteTimeGetCurrent()
            _lastMutationSeq = _streamFrameSeq
        }
    }

    func setPreindexSuppressed(_ suppressed: Bool) {
        withLock {
            _preindexSuppressed = suppressed
        }
    }

    func beginAction() {
        withLock {
            _activeActionCount += 1
        }
    }

    func endAction() {
        withLock {
            _activeActionCount = max(0, _activeActionCount - 1)
        }
    }

    func awaitPendingPreindex() async {
        let task = withLock { _preindexTask }
        if let task {
            await task.value
        }
    }

    static func shouldPreindex(
        isStreaming: Bool,
        isPreindexing: Bool,
        suppressed: Bool,
        activeActions: Int,
        lastTs: CFAbsoluteTime,
        now: CFAbsoluteTime,
        activatedPID: pid_t?,
        ownPID: pid_t
    ) -> Bool {
        guard isStreaming, !isPreindexing, !suppressed, activeActions == 0, (now - lastTs) >= 0.45 else {
            return false
        }
        if let p = activatedPID, p == ownPID {
            return false
        }
        return true
    }

    private func registerWorkspaceActivationObserverIfNeeded() {
        let shouldRegister = withLock { () -> Bool in
            _workspaceActivateObserver == nil
        }
        guard shouldRegister else { return }
        let observer = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification,
            object: nil,
            queue: nil
        ) { [weak self] note in
            let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
            if let pid = app?.processIdentifier {
                self?.invalidateSecureCache()
                self?.clearLastPopupBounds()
                self?.enableAXForApp(pid: pid)
                DispatchQueue.main.async {
                    self?.registerPopupObserver(for: pid)
                }
                if let name = app?.localizedName,
                   let winInfo = self?.findFrontmostWindowViaCG(pid: pid, frontName: name) {
                    self?.rebindStreamIfNeeded(for: winInfo.rect)
                }
                if let ctx = self?.probeFocusedElementContext(includeHumanCursor: false) {
                    self?.withLock {
                        self?._lastFocusContext = ctx
                        self?._lastFocusPushTs = CFAbsoluteTimeGetCurrent()
                    }
                    self?.onOSFocusContextChanged?(ctx)
                }
            }
            self?.preindexFrontmostWindowAsync(reason: "app_activate", activatedPID: app?.processIdentifier)
        }
        withLock {
            if _workspaceActivateObserver == nil {
                _workspaceActivateObserver = observer
            }
        }
    }

    func preindexFrontmostWindowAsync(reason: String, activatedPID: pid_t? = nil) {
        guard hasScreenCapturePermission() else { return }
        let now = CFAbsoluteTimeGetCurrent()
        let ownPID = ProcessInfo.processInfo.processIdentifier
        let allowed = withLock { () -> Bool in
            guard Self.shouldPreindex(
                isStreaming: _isStreaming,
                isPreindexing: _isPreindexing,
                suppressed: _preindexSuppressed,
                activeActions: _activeActionCount,
                lastTs: _lastPreindexTs,
                now: now,
                activatedPID: activatedPID,
                ownPID: ownPID
            ) else {
                return false
            }
            _isPreindexing = true
            _lastPreindexTs = now
            return true
        }
        guard allowed else { return }
        _ = reason
        let task = Task.detached(priority: .utility) { [weak self] in
            guard let self else { return }
            defer {
                self.withLock {
                    self._isPreindexing = false
                    self._preindexTask = nil
                }
            }
            _ = try? await self.captureAndObserve()
        }
        withLock {
            if _isPreindexing {
                _preindexTask = task
            }
        }
    }

    func stopLiveStream() {
        let stream = withLock { () -> SCStream? in
            let s = _scStream
            _scStream = nil
            _streamOutput = nil
            _isStreaming = false
            _latestStreamPixelBuffer = nil
            _obsCacheDirty = true
            return s
        }
        if let stream = stream {
            Task {
                try? await stream.stopCapture()
            }
        }
    }

    private func handleStreamStopped() {
        withLock {
            _isStreaming = false
            _scStream = nil
            _streamOutput = nil
            _latestStreamPixelBuffer = nil
            _obsCacheDirty = true
        }
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 1_500_000_000)
            await self?.startLiveStream()
        }
    }

    private func ingestStreamFrame(_ pixelBuffer: CVPixelBuffer, timestamp: CFAbsoluteTime) {
        guard let thumb = grayscaleThumbBytes(from: pixelBuffer) else { return }
        withLock {
            let prev = _latestStreamThumb
            var activeTiles = 16
            var globalDiff = 1.0
            if let prev = prev, prev.count == thumb.count {
                let stats = computeTileDiffStats(prev: prev, curr: thumb)
                activeTiles = stats.activeTiles
                globalDiff = stats.globalDiff
            }
            _latestStreamPixelBuffer = pixelBuffer
            _latestStreamTime = timestamp
            _latestStreamThumb = thumb
            _latestActiveTiles = activeTiles
            _latestGlobalDiff = globalDiff
            _lastFrameDiffScore = globalDiff
            _streamFrameSeq &+= 1
            if activeTiles > 0 || globalDiff >= 0.004 {
                _dirtyMotionFrames += 1
            }
        }
    }

    private func makeCGImage(from pixelBuffer: CVPixelBuffer) -> CGImage? {
        let ciImg = CIImage(cvPixelBuffer: pixelBuffer)
        return ciContext.createCGImage(ciImg, from: ciImg.extent)
    }

    private func grayscaleThumbBytes(from pixelBuffer: CVPixelBuffer, w: Int = 160, h: Int = 90) -> [UInt8]? {
        let srcW = Double(CVPixelBufferGetWidth(pixelBuffer))
        let srcH = Double(CVPixelBufferGetHeight(pixelBuffer))
        guard srcW > 0, srcH > 0 else { return nil }
        let ciImg = CIImage(cvPixelBuffer: pixelBuffer)
        let scaled = ciImg.transformed(by: CGAffineTransform(scaleX: Double(w) / srcW, y: Double(h) / srcH))
        let bounds = CGRect(x: 0, y: 0, width: w, height: h)
        let graySpace = CGColorSpaceCreateDeviceGray()
        var buf = [UInt8](repeating: 0, count: w * h)
        let ok = buf.withUnsafeMutableBytes { ptr -> Bool in
            guard let base = ptr.baseAddress else { return false }
            ciContext.render(
                scaled,
                toBitmap: base,
                rowBytes: w,
                bounds: bounds,
                format: .L8,
                colorSpace: graySpace
            )
            return true
        }
        return ok ? buf : nil
    }

    private func computeTileDiffStats(prev: [UInt8], curr: [UInt8], w: Int = 160, h: Int = 90) -> (activeTiles: Int, globalDiff: Double) {
        guard prev.count == w * h, curr.count == w * h else { return (16, 1.0) }
        var tileSums = [Int](repeating: 0, count: 16)
        var tileCounts = [Int](repeating: 0, count: 16)
        var totalSum = 0
        for y in 0..<h {
            let ty = min(3, (y * 4) / h)
            let rowOff = y * w
            for x in 0..<w {
                let tx = min(3, (x * 4) / w)
                let d = abs(Int(curr[rowOff + x]) - Int(prev[rowOff + x]))
                totalSum += d
                let tIdx = ty * 4 + tx
                tileSums[tIdx] += d
                tileCounts[tIdx] += 1
            }
        }
        var active = 0
        let tileThresh = 4.0 / 255.0
        for i in 0..<16 {
            let cnt = max(1, tileCounts[i])
            let m = Double(tileSums[i]) / (Double(cnt) * 255.0)
            if m >= tileThresh {
                active += 1
            }
        }
        let globalDiff = Double(totalSum) / (Double(curr.count) * 255.0)
        return (active, globalDiff)
    }

    private static func isLikelyIconOCRArtifact(_ text: String, confidence: VNConfidence) -> Bool {
        guard confidence < 0.45 else { return false }
        let scalars = Array(text.unicodeScalars)
        guard scalars.count <= 2 else { return false }
        let hasCJKHan = scalars.contains { scalar in
            (0x4E00...0x9FFF).contains(scalar.value) || (0x3400...0x4DBF).contains(scalar.value)
        }
        return !hasCJKHan
    }

    // Adapted from best-agent (MIT License) — see THIRD_PARTY_NOTICES.md.
    // Deliberately stronger than best-agent's 32x18 sampled hash: hashes the full pixel buffer
    // so a single typed character or digit can never hit a stale OCR cache.
    static func frameHash(_ image: CGImage) -> UInt64 {
        let w = image.width
        let h = image.height
        var hash: UInt64 = 14695981039346656037
        @inline(__always)
        func mixWord(_ value: UInt64) {
            hash ^= value
            hash &*= 1099511628211
        }
        @inline(__always)
        func mixByte(_ byte: UInt8) {
            hash ^= UInt64(byte)
            hash &*= 1099511628211
        }
        mixWord(UInt64(bitPattern: Int64(w)))
        mixWord(UInt64(bitPattern: Int64(h)))
        guard w > 0, h > 0,
              let data = image.dataProvider?.data,
              let ptr = CFDataGetBytePtr(data) else {
            return hash
        }
        let len = CFDataGetLength(data)
        let bytesPerPixel = max(0, image.bitsPerPixel / 8)
        let rowBytes = w * bytesPerPixel
        let bytesPerRow = image.bytesPerRow
        guard bytesPerPixel > 0, bytesPerRow >= rowBytes, len > 0 else {
            return hash
        }
        let buf = UnsafeRawBufferPointer(start: ptr, count: len)
        for y in 0..<h {
            let rowStart = y * bytesPerRow
            let rowEnd = rowStart + rowBytes
            guard rowEnd <= len else { break }
            var offset = rowStart
            while offset + 8 <= rowEnd {
                mixWord(buf.loadUnaligned(fromByteOffset: offset, as: UInt64.self))
                offset += 8
            }
            while offset < rowEnd {
                mixByte(buf[offset])
                offset += 1
            }
        }
        return hash
    }

    static func computeOCRTileGrid(_ image: CGImage) -> OCRTileGrid? {
        let w = image.width
        let h = image.height
        guard w > 0, h > 0 else { return nil }
        let cols = OCRTileGrid.cols
        let rows = OCRTileGrid.rows
        let tileCount = cols * rows

        if image.bitsPerPixel == 32, image.bitsPerComponent == 8,
           let data = image.dataProvider?.data,
           let ptr = CFDataGetBytePtr(data) {
            let len = CFDataGetLength(data)
            let bytesPerRow = image.bytesPerRow
            if bytesPerRow >= w * 4, len >= (h - 1) * bytesPerRow + w * 4 {
                let alphaInfo = CGImageAlphaInfo(rawValue: image.bitmapInfo.rawValue & CGBitmapInfo.alphaInfoMask.rawValue)
                let isLittle = image.bitmapInfo.contains(.byteOrder32Little)
                let isFirst = (alphaInfo == .premultipliedFirst || alphaInfo == .first || alphaInfo == .noneSkipFirst)
                let rOff: Int
                let gOff: Int
                let bOff: Int
                if isLittle {
                    if isFirst {
                        bOff = 0; gOff = 1; rOff = 2
                    } else {
                        bOff = 1; gOff = 2; rOff = 3
                    }
                } else {
                    if isFirst {
                        rOff = 1; gOff = 2; bOff = 3
                    } else {
                        rOff = 0; gOff = 1; bOff = 2
                    }
                }
                var tiles = [UInt8](repeating: 0, count: tileCount)
                let samplesPerAxis = 6
                for ty in 0..<rows {
                    let y0 = (ty * h) / rows
                    let y1 = max(y0 + 1, ((ty + 1) * h) / rows)
                    let syCount = min(samplesPerAxis, y1 - y0)
                    for tx in 0..<cols {
                        let x0 = (tx * w) / cols
                        let x1 = max(x0 + 1, ((tx + 1) * w) / cols)
                        let sxCount = min(samplesPerAxis, x1 - x0)
                        var sum = 0
                        var count = 0
                        for sy in 0..<syCount {
                            let y = y0 + ((sy * 2 + 1) * (y1 - y0)) / (syCount * 2)
                            let rowBase = y * bytesPerRow
                            for sx in 0..<sxCount {
                                let x = x0 + ((sx * 2 + 1) * (x1 - x0)) / (sxCount * 2)
                                let off = rowBase + x * 4
                                let r = Int(ptr[off &+ rOff])
                                let g = Int(ptr[off &+ gOff])
                                let b = Int(ptr[off &+ bOff])
                                sum &+= (77 &* r &+ 150 &* g &+ 29 &* b) >> 8
                                count &+= 1
                            }
                        }
                        tiles[ty * cols + tx] = count > 0 ? UInt8(min(255, sum / count)) : 0
                    }
                }
                return OCRTileGrid(width: w, height: h, tiles: tiles)
            }
        }

        var tiles = [UInt8](repeating: 0, count: tileCount)
        let ok: Bool = tiles.withUnsafeMutableBytes { buf in
            guard let base = buf.baseAddress,
                  let ctx = CGContext(
                    data: base, width: cols, height: rows, bitsPerComponent: 8,
                    bytesPerRow: cols, space: CGColorSpaceCreateDeviceGray(),
                    bitmapInfo: CGImageAlphaInfo.none.rawValue
                  ) else {
                return false
            }
            ctx.interpolationQuality = .low
            ctx.draw(image, in: CGRect(x: 0, y: 0, width: cols, height: rows))
            return true
        }
        return ok ? OCRTileGrid(width: w, height: h, tiles: tiles) : nil
    }

    static func areTileGridsIdentical(
        _ a: OCRTileGrid,
        _ b: OCRTileGrid,
        threshold: UInt8 = 6
    ) -> Bool {
        guard a.width == b.width,
              a.height == b.height,
              a.tiles.count == b.tiles.count,
              !a.tiles.isEmpty else {
            return false
        }
        let thresh = Int(threshold)
        for i in 0..<a.tiles.count {
            if abs(Int(a.tiles[i]) - Int(b.tiles[i])) > thresh {
                return false
            }
        }
        return true
    }

    static func computeDirtyRect(
        previous: OCRTileGrid,
        current: OCRTileGrid,
        threshold: UInt8 = 6,
        padPx: Int = 24,
        maxAreaFraction: Double = 0.45
    ) -> CGRect? {
        let cols = OCRTileGrid.cols
        let rows = OCRTileGrid.rows
        let expectedCount = cols * rows
        guard previous.width == current.width,
              previous.height == current.height,
              previous.width > 0, previous.height > 0,
              previous.tiles.count == expectedCount,
              current.tiles.count == expectedCount else {
            return nil
        }
        var minTX = cols
        var minTY = rows
        var maxTX = -1
        var maxTY = -1
        let thresh = Int(threshold)
        for ty in 0..<rows {
            let rowOffset = ty * cols
            for tx in 0..<cols {
                let idx = rowOffset + tx
                let diff = abs(Int(current.tiles[idx]) - Int(previous.tiles[idx]))
                if diff > thresh {
                    if tx < minTX { minTX = tx }
                    if tx > maxTX { maxTX = tx }
                    if ty < minTY { minTY = ty }
                    if ty > maxTY { maxTY = ty }
                }
            }
        }
        guard maxTX >= minTX, maxTY >= minTY else { return nil }
        let w = previous.width
        let h = previous.height
        let tileW = CGFloat(w) / CGFloat(cols)
        let tileH = CGFloat(h) / CGFloat(rows)
        let rawMinX = max(0, Int(floor(CGFloat(minTX) * tileW)))
        let rawMinY = max(0, Int(floor(CGFloat(minTY) * tileH)))
        let rawMaxX = min(w, Int(ceil(CGFloat(maxTX + 1) * tileW)))
        let rawMaxY = min(h, Int(ceil(CGFloat(maxTY + 1) * tileH)))
        let rawW = rawMaxX - rawMinX
        let rawH = rawMaxY - rawMinY
        guard rawW > 0, rawH > 0 else { return nil }
        let totalArea = Double(w) * Double(h)
        let changedArea = Double(rawW) * Double(rawH)
        guard changedArea > 0, changedArea <= totalArea * maxAreaFraction else {
            return nil
        }
        let pad = max(0, padPx)
        let cropMinX = max(0, rawMinX - pad)
        let cropMinY = max(0, rawMinY - pad)
        let cropMaxX = min(w, rawMaxX + pad)
        let cropMaxY = min(h, rawMaxY + pad)
        let cropW = cropMaxX - cropMinX
        let cropH = cropMaxY - cropMinY
        guard cropW > 0, cropH > 0 else { return nil }
        return CGRect(x: cropMinX, y: cropMinY, width: cropW, height: cropH)
    }

    static func remapOCRBox(
        _ normalizedVisionBox: CGRect,
        cropRect: CGRect,
        fullSize: CGSize
    ) -> (x: Int, y: Int, w: Int, h: Int) {
        let fullW = max(1.0, Double(fullSize.width))
        let fullH = max(1.0, Double(fullSize.height))
        let cropMidX = Double(cropRect.minX + normalizedVisionBox.midX * cropRect.width)
        let cropMidY = Double(cropRect.minY + (1.0 - normalizedVisionBox.midY) * cropRect.height)
        let boxW = Double(normalizedVisionBox.width * cropRect.width)
        let boxH = Double(normalizedVisionBox.height * cropRect.height)
        let normX = max(0, min(1000, Int((cropMidX / fullW * 1000.0).rounded())))
        let normY = max(0, min(1000, Int((cropMidY / fullH * 1000.0).rounded())))
        let normW = max(1, min(1000, Int((boxW / fullW * 1000.0).rounded())))
        let normH = max(1, min(1000, Int((boxH / fullH * 1000.0).rounded())))
        return (x: normX, y: normY, w: normW, h: normH)
    }

    static func mergeDirtyOCRBlocks(
        cached: [UIElement],
        dirtyRect: CGRect,
        fullSize: CGSize,
        newBlocks: [UIElement]
    ) -> [UIElement] {
        let fullW = max(1.0, Double(fullSize.width))
        let fullH = max(1.0, Double(fullSize.height))
        let minNormX = Int((Double(dirtyRect.minX) / fullW * 1000.0).rounded(.down))
        let maxNormX = Int((Double(dirtyRect.maxX) / fullW * 1000.0).rounded(.up))
        let minNormY = Int((Double(dirtyRect.minY) / fullH * 1000.0).rounded(.down))
        let maxNormY = Int((Double(dirtyRect.maxY) / fullH * 1000.0).rounded(.up))
        var kept = cached.filter { el in
            !(el.x >= minNormX && el.x <= maxNormX && el.y >= minNormY && el.y <= maxNormY)
        }
        kept.append(contentsOf: newBlocks)
        return kept.enumerated().map { idx, el in
            UIElement(
                id: idx + 1,
                source: "ocr",
                role: el.role,
                text: el.text,
                x: el.x,
                y: el.y,
                w: el.w,
                h: el.h,
                href: el.href
            )
        }
    }

    func runIncrementalVisionOCR(
        _ cgImage: CGImage,
        pid: pid_t,
        captureRect: CGRect,
        fast: Bool = false
    ) -> [UIElement] {
        let fullSize = CGSize(width: cgImage.width, height: cgImage.height)
        let frameHash = Self.frameHash(cgImage)
        let currentGrid = Self.computeOCRTileGrid(cgImage)
        let snap = withLock {
            (
                grid: _lastOCRTileGrid,
                hash: _lastOCRHash,
                pid: _lastOCRPID,
                fast: _lastOCRFast,
                rect: _lastOCRCaptureRect,
                elements: _lastOCRElements
            )
        }
        let rectClose = abs(snap.rect.minX - captureRect.minX) <= 2
            && abs(snap.rect.minY - captureRect.minY) <= 2
            && abs(snap.rect.width - captureRect.width) <= 2
            && abs(snap.rect.height - captureRect.height) <= 2
        let sameDims = snap.grid.map { $0.width == cgImage.width && $0.height == cgImage.height } ?? false

        if snap.pid == pid && snap.fast == fast && rectClose && sameDims {
            if frameHash == snap.hash {
                withLock { _lastOCRMode = "cache_hit" }
                return snap.elements
            }
            if let cur = currentGrid,
               let prev = snap.grid,
               let dirtyRect = Self.computeDirtyRect(previous: prev, current: cur),
               let cropped = cgImage.cropping(to: dirtyRect),
               cropped.width > 0,
               cropped.height > 0 {
                let rawCropBlocks = runVisionOCROnImage(cropped, fast: fast)
                let remapped: [UIElement] = rawCropBlocks.map { el in
                    let normBox = CGRect(
                        x: Double(el.x) / 1000.0 - Double(el.w) / 2000.0,
                        y: 1.0 - (Double(el.y) / 1000.0 + Double(el.h) / 2000.0),
                        width: Double(el.w) / 1000.0,
                        height: Double(el.h) / 1000.0
                    )
                    let m = Self.remapOCRBox(normBox, cropRect: dirtyRect, fullSize: fullSize)
                    return UIElement(
                        id: el.id,
                        source: "ocr",
                        role: el.role,
                        text: el.text,
                        x: m.x,
                        y: m.y,
                        w: m.w,
                        h: m.h
                    )
                }
                let merged = Self.mergeDirtyOCRBlocks(
                    cached: snap.elements,
                    dirtyRect: dirtyRect,
                    fullSize: fullSize,
                    newBlocks: remapped
                )
                withLock {
                    _lastOCRTileGrid = cur
                    _lastOCRHash = frameHash
                    _lastOCRPID = pid
                    _lastOCRFast = fast
                    _lastOCRCaptureRect = captureRect
                    _lastOCRElements = merged
                    _lastOCRMode = "dirty_rect"
                }
                return merged
            }
        }

        let fullBlocks = runVisionOCROnImage(cgImage, fast: fast)
        withLock {
            _lastOCRTileGrid = currentGrid
            _lastOCRHash = frameHash
            _lastOCRPID = pid
            _lastOCRFast = fast
            _lastOCRCaptureRect = captureRect
            _lastOCRElements = fullBlocks
            _lastOCRMode = "full"
        }
        return fullBlocks
    }

    func runVisionOCROnImage(_ cgImage: CGImage, fast: Bool = false) -> [UIElement] {
        let request = VNRecognizeTextRequest()
        request.recognitionLanguages = ["zh-Hans", "en-US"]
        request.recognitionLevel = fast ? .fast : .accurate
        request.usesLanguageCorrection = false

        let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
        do {
            try handler.perform([request])
        } catch {
            fputs("[ScreenObserver] Vision OCR error: \(error)\n", stderr)
            return []
        }

        guard let observations = request.results else {
            return []
        }

        var rawItems: [(text: String, x: Int, y: Int, w: Int, h: Int)] = []
        for obs in observations {
            guard let candidate = obs.topCandidates(1).first else { continue }
            let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if text.isEmpty { continue }
            if Self.isLikelyIconOCRArtifact(text, confidence: candidate.confidence) {
                continue
            }
            let box = obs.boundingBox
            // Vision boundingBox origin is bottom-left; convert to top-left 0..1000
            let normX = max(0, min(1000, Int((box.midX * 1000.0).rounded())))
            let normY = max(0, min(1000, Int(((1.0 - box.midY) * 1000.0).rounded())))
            let normW = max(1, min(1000, Int((box.width * 1000.0).rounded())))
            let normH = max(1, min(1000, Int((box.height * 1000.0).rounded())))
            rawItems.append((text: text, x: normX, y: normY, w: normW, h: normH))
        }

        return rawItems.enumerated().map { idx, item in
            UIElement(
                id: idx + 1,
                source: "ocr",
                role: "text",
                text: String(item.text.prefix(48)),
                x: item.x,
                y: item.y,
                w: item.w,
                h: item.h
            )
        }
    }

    private static let nodeAttrKeys: [String] = [
        kAXRoleAttribute,
        kAXSubroleAttribute,
        kAXPositionAttribute,
        kAXSizeAttribute,
        kAXTitleAttribute,
        kAXDescriptionAttribute,
        kAXPlaceholderValueAttribute,
        kAXValueAttribute
    ]
    private static let nodeAttrKeysCF: CFArray = nodeAttrKeys as CFArray

    static func sanitizeAXLabel(
        role: String,
        subrole: String?,
        title: String?,
        desc: String?,
        placeholder: String?,
        value: String?
    ) -> (isSecure: Bool, label: String) {
        let isSecure = (role == "AXSecureTextField" || subrole == "AXSecureTextField")
        func clean(_ s: String?) -> String? {
            guard let s else { return nil }
            let strippedScalars = s.unicodeScalars.filter { scalar in
                switch scalar.value {
                case 0x200B, 0x200C, 0x200D, 0x200E, 0x200F,
                     0x202A...0x202E,
                     0x2066...0x2069,
                     0xFEFF:
                    return false
                default:
                    return true
                }
            }
            let stripped = String(String.UnicodeScalarView(strippedScalars))
            let trimmed = stripped.trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? nil : trimmed
        }
        if isSecure {
            let label = clean(title) ?? clean(desc) ?? clean(placeholder) ?? "[密码框]"
            return (true, label)
        }
        let label = clean(title) ?? clean(desc) ?? clean(placeholder) ?? clean(value) ?? ""
        return (false, label)
    }

    static func compactHref(_ rawURL: String) -> String? {
        let trimmed = rawURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let lower = trimmed.lowercased()
        if lower.hasPrefix("javascript:") || lower.hasPrefix("about:") {
            return nil
        }
        guard let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              scheme == "http" || scheme == "https" else {
            return nil
        }
        let essentialKeys: Set<String> = ["v", "q", "search_query", "keyword", "t", "list"]
        let keptItems = (components.queryItems ?? []).filter {
            essentialKeys.contains($0.name) && !($0.value ?? "").isEmpty
        }
        let path = components.path
        if (path.isEmpty || path == "/") && keptItems.isEmpty {
            return String(trimmed.prefix(48))
        }
        var result = path.isEmpty ? "/" : path
        if !keptItems.isEmpty {
            var queryComp = URLComponents()
            queryComp.queryItems = keptItems
            if let encodedQuery = queryComp.percentEncodedQuery, !encodedQuery.isEmpty {
                result += "?\(encodedQuery)"
            }
        }
        return String(result.prefix(48))
    }

    private static func isVideoWatchHref(_ href: String?) -> Bool {
        guard let href = href?.trimmingCharacters(in: .whitespacesAndNewlines), !href.isEmpty else {
            return false
        }
        if BrowserBridge.isVideoWatchURL(href) {
            return true
        }
        return href.hasPrefix("/watch?v=") || href.hasPrefix("/video/")
    }

    private static func viewportPriority(_ el: UIElement) -> Int {
        if el.role == "input" || el.role == "search" || el.role == "menu" {
            return 0
        }
        let hasHref = !(el.href?.isEmpty ?? true)
        if el.role == "link" && hasHref {
            if isVideoWatchHref(el.href) {
                return el.x >= 180 ? 1 : 2
            }
            return el.x >= 180 ? 2 : 4
        }
        if el.role != "text" || el.text.count <= 10 {
            return 3
        }
        return 5
    }

    private func axRoleShort(_ role: String) -> String? {
        switch role {
        case "AXButton": return "button"
        case "AXTextField": return "input"
        case "AXSecureTextField": return "input"
        case "AXTextArea": return "input"
        case "AXSearchField": return "search"
        case "AXLink": return "link"
        case "AXMenuItem": return "menu"
        case "AXCheckBox": return "checkbox"
        case "AXRadioButton": return "radio"
        case "AXPopUpButton": return "select"
        case "AXComboBox": return "combo"
        case "AXTab": return "tab"
        case "AXMenuButton": return "menu"
        case "AXRadioGroup": return "radiogroup"
        case "AXRow": return "row"
        case "AXCell": return "cell"
        case "AXStaticText": return "text"
        case "AXSlider", "AXProgressIndicator", "AXValueIndicator": return "slider"
        default: return nil
        }
    }

    private func copyAXNodeAttributes(_ element: AXUIElement) -> [String: AnyObject]? {
        var valuesRef: CFArray?
        let err = AXUIElementCopyMultipleAttributeValues(element, Self.nodeAttrKeysCF, [], &valuesRef)
        guard err == .success,
              let rawValues = valuesRef as? [AnyObject],
              rawValues.count == Self.nodeAttrKeys.count else {
            return nil
        }
        var attrs: [String: AnyObject] = [:]
        attrs.reserveCapacity(Self.nodeAttrKeys.count)
        for (idx, val) in rawValues.enumerated() {
            if val is NSNull { continue }
            if CFGetTypeID(val) == AXValueGetTypeID() {
                let axType = AXValueGetType(val as! AXValue)
                if axType == .axError || axType == .illegal {
                    continue
                }
            }
            attrs[Self.nodeAttrKeys[idx]] = val
        }
        return attrs
    }

    private func trimmedString(from attrVal: AnyObject?) -> String? {
        guard let s = attrVal as? String else { return nil }
        let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }

    private func cgPoint(from attrVal: AnyObject?) -> CGPoint? {
        guard let val = attrVal, CFGetTypeID(val) == AXValueGetTypeID() else { return nil }
        var pt = CGPoint.zero
        return AXValueGetValue(val as! AXValue, .cgPoint, &pt) ? pt : nil
    }

    private func cgSize(from attrVal: AnyObject?) -> CGSize? {
        guard let val = attrVal, CFGetTypeID(val) == AXValueGetTypeID() else { return nil }
        var sz = CGSize.zero
        return AXValueGetValue(val as! AXValue, .cgSize, &sz) ? sz : nil
    }

    private func axStringAttr(_ element: AXUIElement, _ attr: String) -> String? {
        var ref: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(element, attr as CFString, &ref)
        guard err == .success, let value = ref else { return nil }
        if let s = value as? String {
            let trimmed = s.trimmingCharacters(in: .whitespacesAndNewlines)
            return trimmed.isEmpty ? nil : trimmed
        }
        return nil
    }

    private func axPointAttr(_ element: AXUIElement, _ attr: String) -> CGPoint? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, attr as CFString, &ref) == .success,
              let value = ref,
              CFGetTypeID(value) == AXValueGetTypeID() else {
            return nil
        }
        var pt = CGPoint.zero
        if AXValueGetValue(value as! AXValue, .cgPoint, &pt) {
            return pt
        }
        return nil
    }

    private func axSizeAttr(_ element: AXUIElement, _ attr: String) -> CGSize? {
        var ref: CFTypeRef?
        guard AXUIElementCopyAttributeValue(element, attr as CFString, &ref) == .success,
              let value = ref,
              CFGetTypeID(value) == AXValueGetTypeID() else {
            return nil
        }
        var sz = CGSize.zero
        if AXValueGetValue(value as! AXValue, .cgSize, &sz) {
            return sz
        }
        return nil
    }

    private func prioritizeAXChildren(_ children: [AXUIElement], captureRect: CGRect) -> [AXUIElement] {
        var contentContainers: [AXUIElement] = []
        var middle: [AXUIElement] = []
        var topChrome: [AXUIElement] = []
        let minGroupHeight = captureRect.height * 0.35

        for child in children {
            let role = axStringAttr(child, kAXRoleAttribute) ?? ""
            if role == "AXWebArea" || role == "AXScrollArea" || role == "AXSplitGroup" {
                contentContainers.append(child)
            } else if role == "AXGroup" {
                if let size = axSizeAttr(child, kAXSizeAttribute), size.height > minGroupHeight {
                    contentContainers.append(child)
                } else {
                    middle.append(child)
                }
            } else if role == "AXTabGroup" || role == "AXToolbar" {
                topChrome.append(child)
            } else {
                middle.append(child)
            }
        }
        return contentContainers + middle + topChrome
    }

    private func resolveAXRootWindow(appEl: AXUIElement) -> AXUIElement? {
        var focusedRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXFocusedWindowAttribute as CFString, &focusedRef) == .success,
           let fw = focusedRef,
           CFGetTypeID(fw) == AXUIElementGetTypeID() {
            let win = fw as! AXUIElement
            if (axStringAttribute(win, kAXRoleAttribute) ?? "") != "AXApplication" {
                return win
            }
        }
        var winsRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &winsRef) == .success,
           let wins = winsRef as? [AXUIElement] {
            for win in wins {
                if (axStringAttribute(win, kAXRoleAttribute) ?? "") != "AXApplication" {
                    return win
                }
            }
        }
        return nil
    }

    private func runAXBFS(
        startEl: AXUIElement,
        captureRect: CGRect,
        maxVisited: Int,
        budgetSeconds: Double
    ) -> (elements: [(element: UIElement, ref: AXUIElement)], visited: Int, timedOut: Bool, elapsedSeconds: Double) {
        var chromeQueue: [(el: AXUIElement, depth: Int)] = [(startEl, 0)]
        var chromeHead = 0
        var webQueue: [(el: AXUIElement, depth: Int)] = []
        var webHead = 0
        var visited = 0
        let maxDepth = 16
        let webMaxDepth = 28
        let startTs = CFAbsoluteTimeGetCurrent()
        let deadline = startTs + budgetSeconds
        var timedOut = false
        var rawAX: [(element: UIElement, ref: AXUIElement)] = []
        let visibleChildrenRoles: Set<String> = ["AXList", "AXTable", "AXOutline", "AXScrollArea"]

        while (webHead < webQueue.count || chromeHead < chromeQueue.count) && visited < maxVisited {
            if CFAbsoluteTimeGetCurrent() > deadline {
                timedOut = true
                break
            }
            let inWebArea: Bool
            let current: AXUIElement
            let depth: Int
            if webHead < webQueue.count {
                inWebArea = true
                (current, depth) = webQueue[webHead]
                webHead += 1
            } else {
                inWebArea = false
                (current, depth) = chromeQueue[chromeHead]
                chromeHead += 1
            }
            visited += 1

            var nodeRoleRaw: String? = nil
            var nodePos: CGPoint? = nil
            var nodeSize: CGSize? = nil
            if let attrs = copyAXNodeAttributes(current),
               let roleRaw = trimmedString(from: attrs[kAXRoleAttribute]) {
                nodeRoleRaw = roleRaw
                nodePos = cgPoint(from: attrs[kAXPositionAttribute])
                nodeSize = cgSize(from: attrs[kAXSizeAttribute])
                var effectiveShortRole = axRoleShort(roleRaw)
                if effectiveShortRole == nil,
                   inWebArea,
                   roleRaw == "AXGroup",
                   let size = nodeSize,
                   size.width >= 180, size.height >= 1, size.height <= 26 {
                    var domRef: CFTypeRef?
                    if AXUIElementCopyAttributeValue(current, "AXDOMClassList" as CFString, &domRef) == .success,
                       let classList = domRef as? [String], !classList.isEmpty {
                        let loweredClasses = classList.map { $0.lowercased() }
                        let hasTrackToken = loweredClasses.contains { cls in
                            cls.contains("progress") || cls.contains("slider") || cls.contains("scrubber") || cls.contains("seekbar")
                        }
                        let excludedSuffixes = ["-current", "-buffer", "-preload", "-thumb", "-dot", "-detail", "-hover", "-tooltip", "-handle"]
                        let hasExcludedToken = loweredClasses.contains { cls in
                            excludedSuffixes.contains { cls.contains($0) }
                        }
                        if hasTrackToken && !hasExcludedToken {
                            effectiveShortRole = "slider"
                        }
                    }
                }
                if let shortRole = effectiveShortRole,
                   let pos = nodePos,
                   let size = nodeSize {
                    let minH: CGFloat = (shortRole == "slider") ? 2 : 10
                    if size.width >= 10, size.height >= minH,
                       size.width <= captureRect.width * 0.96,
                       size.height <= captureRect.height * 0.88 {

                        let midX = pos.x + size.width / 2.0
                        let midY = pos.y + size.height / 2.0
                        if captureRect.contains(CGPoint(x: midX, y: midY)) {
                            let normX = max(0, min(1000, Int(((midX - captureRect.origin.x) / captureRect.width * 1000.0).rounded())))
                            let normY = max(0, min(1000, Int(((midY - captureRect.origin.y) / captureRect.height * 1000.0).rounded())))
                            let normW = max(1, min(1000, Int((size.width / captureRect.width * 1000.0).rounded())))
                            let normH = max(1, min(1000, Int((size.height / captureRect.height * 1000.0).rounded())))

                            let subroleRaw = trimmedString(from: attrs[kAXSubroleAttribute])
                            let sanitized = Self.sanitizeAXLabel(
                                role: roleRaw,
                                subrole: subroleRaw,
                                title: attrs[kAXTitleAttribute] as? String,
                                desc: attrs[kAXDescriptionAttribute] as? String,
                                placeholder: attrs[kAXPlaceholderValueAttribute] as? String,
                                value: attrs[kAXValueAttribute] as? String
                            )
                            let singleLineLabel = sanitized.label.replacingOccurrences(of: "\n", with: " ")
                            let rawClipped = String(singleLineLabel.prefix(shortRole == "text" ? 80 : 40))
                            let clipped = (shortRole == "slider" && rawClipped.isEmpty) ? "进度条" : rawClipped

                            let skipStaticText = (shortRole == "text") && (clipped.isEmpty || singleLineLabel.count > 120 || size.height > 76)
                            let isScrollbarSliver = clipped.isEmpty
                                && shortRole != "input"
                                && shortRole != "search"
                                && shortRole != "slider"
                                && ((normW <= 22 && normH >= 260) || (normH <= 14 && normW >= 320))
                            // Skip giant unlabeled rows, scrollbar slivers & verbose non-interactive static blocks
                            if !(shortRole == "row" && clipped.isEmpty && (normW > 650 || normH > 180)) && !skipStaticText && !isScrollbarSliver {
                                var linkHref: String? = nil
                                if shortRole == "link" {
                                    var urlRef: CFTypeRef?
                                    if AXUIElementCopyAttributeValue(current, "AXURL" as CFString, &urlRef) == .success,
                                       let val = urlRef {
                                        if let u = val as? URL {
                                            linkHref = Self.compactHref(u.absoluteString)
                                        } else if let s = val as? String {
                                            linkHref = Self.compactHref(s)
                                        }
                                    }
                                }
                                let el = UIElement(
                                    id: 0,
                                    source: "ax",
                                    role: shortRole,
                                    text: clipped,
                                    x: normX,
                                    y: normY,
                                    w: normW,
                                    h: normH,
                                    href: linkHref
                                )
                                rawAX.append((element: el, ref: current))
                            }
                        }
                    }
                }
            }

            let isOffscreenSubtree: Bool = {
                guard depth > 0,
                      nodeRoleRaw != "AXWebArea",
                      nodeRoleRaw != "AXScrollArea",
                      let pos = nodePos,
                      let size = nodeSize,
                      size.width > 0,
                      size.height > 0 else {
                    return false
                }
                let nodeRect = CGRect(origin: pos, size: size)
                return !nodeRect.intersects(captureRect.insetBy(dx: -40, dy: -40))
            }()

            let isWebRoot = (nodeRoleRaw == "AXWebArea")
            let isWebNode = inWebArea || isWebRoot
            let depthLimit = isWebNode ? webMaxDepth : maxDepth
            let childDepth = isWebRoot ? 0 : depth
            if !isOffscreenSubtree && childDepth < depthLimit && nodeRoleRaw != "AXApplication" && nodeRoleRaw != "AXMenuBar" {
                var children: [AXUIElement]? = nil
                if let role = nodeRoleRaw, visibleChildrenRoles.contains(role) {
                    var visibleRef: CFTypeRef?
                    if AXUIElementCopyAttributeValue(current, kAXVisibleChildrenAttribute as CFString, &visibleRef) == .success,
                       let visibleChildren = visibleRef as? [AXUIElement],
                       !visibleChildren.isEmpty {
                        children = visibleChildren
                    }
                }
                if children == nil {
                    var childrenRef: CFTypeRef?
                    if AXUIElementCopyAttributeValue(current, kAXChildrenAttribute as CFString, &childrenRef) == .success,
                       let allChildren = childrenRef as? [AXUIElement] {
                        children = allChildren
                    }
                }
                if let children {
                    let orderedChildren = (!isWebNode && childDepth <= 4 && children.count > 1)
                        ? prioritizeAXChildren(children, captureRect: captureRect)
                        : children
                    let childCap = (nodeRoleRaw == "AXTabGroup") ? 12 : 55
                    for child in orderedChildren.prefix(childCap) {
                        if (webQueue.count + chromeQueue.count) >= maxVisited { break }
                        if isWebNode {
                            webQueue.append((child, childDepth + 1))
                        } else {
                            chromeQueue.append((child, childDepth + 1))
                        }
                    }
                }
            }
        }

        let elapsedSeconds = CFAbsoluteTimeGetCurrent() - startTs
        return (rawAX, visited, timedOut, elapsedSeconds)
    }

    func extractAXElements(pid: pid_t, captureRect: CGRect) -> [(element: UIElement, ref: AXUIElement)] {
        guard pid > 0, AXIsProcessTrusted(), captureRect.width > 0, captureRect.height > 0 else {
            withLock {
                _lastAXVisited = 0
                _lastAXTimedOut = false
                _lastAXElapsedMs = 0
            }
            return []
        }

        let appEl = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appEl, 0.20)

        var shouldActivateAX = false
        lock.lock()
        if !_axActivatedPIDs.contains(pid) {
            _axActivatedPIDs.insert(pid)
            shouldActivateAX = true
        }
        lock.unlock()
        if shouldActivateAX {
            _ = AXUIElementSetAttributeValue(appEl, "AXManualAccessibility" as CFString, kCFBooleanTrue)
            _ = AXUIElementSetAttributeValue(appEl, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
        }

        let startEl = axPrimaryWindowInfo(pid: pid)?.windowEl ?? resolveAXRootWindow(appEl: appEl)
        guard let startEl else {
            withLock {
                _lastAXVisited = 0
                _lastAXTimedOut = false
                _lastAXElapsedMs = 0
            }
            return []
        }

        let maxVisited = 1600
        let budgetSeconds = 0.50
        let extractStartTs = CFAbsoluteTimeGetCurrent()
        var effectiveStartEl = startEl
        var pass = runAXBFS(startEl: startEl, captureRect: captureRect, maxVisited: maxVisited, budgetSeconds: budgetSeconds)
        let interactiveCount = pass.elements.filter { Self.isInteractiveAX($0.element) }.count
        if shouldActivateAX && interactiveCount < 8 && pass.elapsedSeconds < 0.25 {
            usleep(60_000)
            let retryStartEl = resolveAXRootWindow(appEl: appEl) ?? startEl
            effectiveStartEl = retryStartEl
            pass = runAXBFS(startEl: retryStartEl, captureRect: captureRect, maxVisited: maxVisited, budgetSeconds: budgetSeconds)
        }

        // Supplement with popup windows / secondary windows / direct AXMenu & AXPopover children
        var extraRoots: [AXUIElement] = []
        var winsRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXWindowsAttribute as CFString, &winsRef) == .success,
           let wins = winsRef as? [AXUIElement] {
            let primaryIdx = wins.firstIndex(where: { CFEqual($0, effectiveStartEl) })
            for (idx, win) in wins.enumerated() where !CFEqual(win, effectiveStartEl) {
                // Skip occluded background standard document windows behind the primary window
                if let pIdx = primaryIdx, idx > pIdx {
                    let role = axStringAttribute(win, kAXRoleAttribute) ?? ""
                    let subrole = axStringAttribute(win, kAXSubroleAttribute) ?? ""
                    if role == "AXWindow" && subrole == "AXStandardWindow" {
                        continue
                    }
                }
                extraRoots.append(win)
            }
        }
        var appChildrenRef: CFTypeRef?
        if AXUIElementCopyAttributeValue(appEl, kAXChildrenAttribute as CFString, &appChildrenRef) == .success,
           let appChildren = appChildrenRef as? [AXUIElement] {
            for child in appChildren {
                guard !CFEqual(child, effectiveStartEl),
                      !extraRoots.contains(where: { CFEqual($0, child) }) else {
                    continue
                }
                if let role = axStringAttribute(child, kAXRoleAttribute),
                   role == "AXMenu" || role == "AXPopover" {
                    extraRoots.append(child)
                }
            }
        }

        var extraElements: [(element: UIElement, ref: AXUIElement)] = []
        var totalVisited = pass.visited
        var anyTimedOut = pass.timedOut
        for root in extraRoots {
            let remainingBudget = budgetSeconds - (CFAbsoluteTimeGetCurrent() - extractStartTs)
            if remainingBudget <= 0.05 { break }
            guard let pos = axPointAttr(root, kAXPositionAttribute),
                  let sz = axSizeAttr(root, kAXSizeAttribute),
                  sz.width >= 20, sz.height >= 20 else {
                continue
            }
            let rootBounds = CGRect(origin: pos, size: sz)
            guard rootBounds.intersects(captureRect) else { continue }
            let extraPass = runAXBFS(
                startEl: root,
                captureRect: captureRect,
                maxVisited: 400,
                budgetSeconds: min(0.20, remainingBudget)
            )
            extraElements.append(contentsOf: extraPass.elements)
            totalVisited += extraPass.visited
            anyTimedOut = anyTimedOut || extraPass.timedOut
        }

        let totalElapsedSeconds = CFAbsoluteTimeGetCurrent() - extractStartTs
        let elapsedMs = max(0, Int((totalElapsedSeconds * 1000.0).rounded()))
        withLock {
            _lastAXVisited = totalVisited
            _lastAXTimedOut = anyTimedOut
            _lastAXElapsedMs = elapsedMs
        }

        return extraElements + pass.elements
    }

    private func sortByVisualReadingOrder(_ items: inout [(element: UIElement, ref: AXUIElement?)]) {
        items.sort { a, b in
            let ay = a.element.y / 16
            let by = b.element.y / 16
            if ay != by {
                return ay < by
            }
            return a.element.x < b.element.x
        }
    }

    private func deduplicateAX(_ ax: [(element: UIElement, ref: AXUIElement?)]) -> [(element: UIElement, ref: AXUIElement?)] {
        var dedupAX: [(element: UIElement, ref: AXUIElement?)] = []
        for item in ax {
            let el = item.element
            let duplicate = dedupAX.contains { existing in
                abs(existing.element.x - el.x) < 18 && abs(existing.element.y - el.y) < 16
            }
            if !duplicate {
                dedupAX.append(item)
            }
        }
        return dedupAX
    }

    private func applyViewportQuotaAndAssignIDs(
        _ items: [(element: UIElement, ref: AXUIElement?)]
    ) -> (elements: [UIElement], axRefs: [Int: AXUIElement]) {
        let maxTotal = 80
        let preferredViewportCap = 68

        var merged = items
        if merged.count > maxTotal {
            var viewportOrInput: [(element: UIElement, ref: AXUIElement?)] = []
            var topChrome: [(element: UIElement, ref: AXUIElement?)] = []
            for item in merged {
                let el = item.element
                if el.y >= 125 || el.role == "input" || el.role == "search" || el.role == "menu" {
                    viewportOrInput.append(item)
                } else {
                    topChrome.append(item)
                }
            }
            sortByVisualReadingOrder(&viewportOrInput)
            sortByVisualReadingOrder(&topChrome)

            var vpCount = min(viewportOrInput.count, preferredViewportCap)
            let tcCount = min(topChrome.count, maxTotal - vpCount)
            let remaining = maxTotal - vpCount - tcCount
            if remaining > 0 && vpCount < viewportOrInput.count {
                vpCount += min(viewportOrInput.count - vpCount, remaining)
            }
            let selectedViewport: [(element: UIElement, ref: AXUIElement?)]
            if viewportOrInput.count > vpCount {
                var buckets: [[(element: UIElement, ref: AXUIElement?)]] = Array(repeating: [], count: 6)
                for item in viewportOrInput {
                    buckets[Self.viewportPriority(item.element)].append(item)
                }
                var picked: [(element: UIElement, ref: AXUIElement?)] = []
                picked.reserveCapacity(vpCount)
                for bucket in buckets {
                    let need = vpCount - picked.count
                    if need <= 0 { break }
                    picked.append(contentsOf: bucket.prefix(need))
                }
                selectedViewport = picked
            } else {
                selectedViewport = viewportOrInput
            }
            merged = selectedViewport + Array(topChrome.prefix(tcCount))
        }
        sortByVisualReadingOrder(&merged)

        var finalElements: [UIElement] = []
        var finalRefs: [Int: AXUIElement] = [:]
        for (idx, item) in merged.prefix(maxTotal).enumerated() {
            let newID = idx + 1
            let el = item.element
            finalElements.append(UIElement(
                id: newID,
                source: el.source,
                role: el.role,
                text: el.text,
                x: el.x,
                y: el.y,
                w: el.w,
                h: el.h,
                href: el.href
            ))
            if let r = item.ref {
                finalRefs[newID] = r
            }
        }
        return (finalElements, finalRefs)
    }

    private func aggregateContainerLabels(
        into dedupAX: inout [(element: UIElement, ref: AXUIElement?)],
        nonInteractiveAXTexts: [UIElement],
        ocr: [UIElement]
    ) -> (absorbedOCRIndices: Set<Int>, absorbedAXTextIndices: Set<Int>) {
        var absorbedOCRIndices = Set<Int>()
        var absorbedAXTextIndices = Set<Int>()
        guard !nonInteractiveAXTexts.isEmpty || !ocr.isEmpty else {
            return (absorbedOCRIndices, absorbedAXTextIndices)
        }

        for idx in dedupAX.indices {
            let el = dedupAX[idx].element
            guard Self.isInteractiveAX(el), el.text.isEmpty, el.w <= 650, el.h <= 180 else {
                continue
            }

            let minX = el.x - el.w / 2 - 4
            let maxX = el.x + el.w / 2 + 4
            let minY = el.y - el.h / 2 - 4
            let maxY = el.y + el.h / 2 + 4

            var candidates: [(element: UIElement, isAX: Bool)] = []
            var axTrimmedTexts = Set<String>()
            for (axTextIdx, axTextEl) in nonInteractiveAXTexts.enumerated() {
                let trimmed = axTextEl.text.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty else { continue }
                let tx = axTextEl.x
                let ty = axTextEl.y
                if tx >= minX && tx <= maxX && ty >= minY && ty <= maxY {
                    absorbedAXTextIndices.insert(axTextIdx)
                    candidates.append((element: axTextEl, isAX: true))
                    axTrimmedTexts.insert(trimmed)
                }
            }

            for (ocrIdx, ocrEl) in ocr.enumerated() {
                let trimmed = ocrEl.text.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty else { continue }
                let tx = ocrEl.x
                let ty = ocrEl.y
                if tx >= minX && tx <= maxX && ty >= minY && ty <= maxY {
                    absorbedOCRIndices.insert(ocrIdx)
                    if !axTrimmedTexts.contains(trimmed) {
                        candidates.append((element: ocrEl, isAX: false))
                    }
                }
            }

            guard !candidates.isEmpty else { continue }

            candidates.sort { a, b in
                let ay = a.element.y / 16
                let by = b.element.y / 16
                if ay != by {
                    return ay < by
                }
                if a.element.x != b.element.x {
                    return a.element.x < b.element.x
                }
                if a.isAX != b.isAX {
                    return a.isAX && !b.isAX
                }
                return false
            }

            var seen = Set<String>()
            var parts: [String] = []
            parts.reserveCapacity(3)
            for cand in candidates {
                let trimmed = cand.element.text.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty, seen.insert(trimmed).inserted else { continue }
                parts.append(trimmed)
                if parts.count >= 3 { break }
            }

            let combined = String(parts.joined(separator: " ").prefix(40))
            if !combined.isEmpty {
                dedupAX[idx].element = UIElement(
                    id: 0,
                    source: el.source,
                    role: el.role,
                    text: combined,
                    x: el.x,
                    y: el.y,
                    w: el.w,
                    h: el.h,
                    href: el.href
                )
            }
        }

        return (absorbedOCRIndices, absorbedAXTextIndices)
    }

    private func mergeElementsCore(
        ax: [(element: UIElement, ref: AXUIElement?)],
        ocr: [UIElement]
    ) -> (elements: [UIElement], axRefs: [Int: AXUIElement]) {
        let nonInteractiveAXTexts = ax
            .map(\.element)
            .filter { !Self.isInteractiveAX($0) && !$0.text.isEmpty }
        var dedupAX = deduplicateAX(ax)
        let (absorbedOCRIndices, _) = aggregateContainerLabels(
            into: &dedupAX,
            nonInteractiveAXTexts: nonInteractiveAXTexts,
            ocr: ocr
        )

        var extraOCR: [(element: UIElement, ref: AXUIElement?)] = []
        for (ocrIdx, ocrEl) in ocr.enumerated() {
            if absorbedOCRIndices.contains(ocrIdx) {
                continue
            }
            if let idx = dedupAX.firstIndex(where: { abs($0.element.x - ocrEl.x) < 30 && abs($0.element.y - ocrEl.y) < 22 }) {
                if dedupAX[idx].element.text.isEmpty && !ocrEl.text.isEmpty {
                    let old = dedupAX[idx].element
                    dedupAX[idx].element = UIElement(
                        id: 0,
                        source: old.source,
                        role: old.role,
                        text: String(ocrEl.text.prefix(40)),
                        x: old.x,
                        y: old.y,
                        w: old.w,
                        h: old.h,
                        href: old.href
                    )
                }
            } else {
                extraOCR.append((element: ocrEl, ref: nil))
            }
        }

        return applyViewportQuotaAndAssignIDs(dedupAX + extraOCR)
    }

    private func mergeSeparatedElementsCore(
        ax: [(element: UIElement, ref: AXUIElement?)],
        ocr: [UIElement]
    ) -> (interactive: [UIElement], ocrOnly: [UIElement], axRefs: [Int: AXUIElement]) {
        let nonInteractiveAXTexts = ax
            .map(\.element)
            .filter { !Self.isInteractiveAX($0) && !$0.text.isEmpty }
        var dedupAX = deduplicateAX(ax.filter { Self.isInteractiveAX($0.element) })
        let (absorbedOCRIndices, absorbedAXTextIndices) = aggregateContainerLabels(
            into: &dedupAX,
            nonInteractiveAXTexts: nonInteractiveAXTexts,
            ocr: ocr
        )
        var ocrCandidates: [(element: UIElement, ref: AXUIElement?)] = []

        for (ocrIdx, ocrEl) in ocr.enumerated() {
            if absorbedOCRIndices.contains(ocrIdx) {
                continue
            }
            if let idx = dedupAX.firstIndex(where: { abs($0.element.x - ocrEl.x) < 30 && abs($0.element.y - ocrEl.y) < 22 }) {
                if dedupAX[idx].element.text.isEmpty && !ocrEl.text.isEmpty {
                    let old = dedupAX[idx].element
                    dedupAX[idx].element = UIElement(
                        id: 0,
                        source: old.source,
                        role: old.role,
                        text: String(ocrEl.text.prefix(40)),
                        x: old.x,
                        y: old.y,
                        w: old.w,
                        h: old.h,
                        href: old.href
                    )
                }
            } else {
                let cleanOCR = UIElement(
                    id: 0,
                    source: "ocr",
                    role: "text",
                    text: String(ocrEl.text.prefix(50)),
                    x: ocrEl.x,
                    y: ocrEl.y,
                    w: ocrEl.w,
                    h: ocrEl.h
                )
                ocrCandidates.append((element: cleanOCR, ref: nil))
            }
        }

        for (axTextIdx, axTextEl) in nonInteractiveAXTexts.enumerated() {
            if absorbedAXTextIndices.contains(axTextIdx) {
                continue
            }
            if dedupAX.contains(where: { abs($0.element.x - axTextEl.x) < 30 && abs($0.element.y - axTextEl.y) < 22 }) {
                continue
            }
            let cleanAXText = UIElement(
                id: 0,
                source: "ax",
                role: "text",
                text: String(axTextEl.text.prefix(80)),
                x: axTextEl.x,
                y: axTextEl.y,
                w: axTextEl.w,
                h: axTextEl.h
            )
            ocrCandidates.append((element: cleanAXText, ref: nil))
        }

        let interactiveResult = applyViewportQuotaAndAssignIDs(dedupAX)

        sortByVisualReadingOrder(&ocrCandidates)
        var seenOCRTexts = Set<String>()
        var ocrOnly: [UIElement] = []
        ocrOnly.reserveCapacity(25)
        for item in ocrCandidates {
            let trimmed = item.element.text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty, seenOCRTexts.insert(trimmed).inserted else { continue }
            ocrOnly.append(item.element)
            if ocrOnly.count >= 25 { break }
        }

        return (interactiveResult.elements, ocrOnly, interactiveResult.axRefs)
    }

    func mergeSeparatedElements(
        ax: [(element: UIElement, ref: AXUIElement)],
        ocr: [UIElement]
    ) -> (interactive: [UIElement], ocrOnly: [UIElement], axRefs: [Int: AXUIElement]) {
        return mergeSeparatedElementsCore(ax: ax.map { (element: $0.element, ref: Optional($0.ref)) }, ocr: ocr)
    }

    func mergeSeparatedElements(
        ax: [UIElement],
        ocr: [UIElement]
    ) -> (interactive: [UIElement], ocrOnly: [UIElement]) {
        let res = mergeSeparatedElementsCore(ax: ax.map { (element: $0, ref: nil) }, ocr: ocr)
        return (res.interactive, res.ocrOnly)
    }

    func mergeElementsWithRefs(
        ax: [(element: UIElement, ref: AXUIElement)],
        ocr: [UIElement]
    ) -> (elements: [UIElement], axRefs: [Int: AXUIElement]) {
        return mergeElementsCore(ax: ax.map { (element: $0.element, ref: Optional($0.ref)) }, ocr: ocr)
    }

    func mergeElements(ax: [UIElement], ocr: [UIElement]) -> [UIElement] {
        return mergeElementsCore(ax: ax.map { (element: $0, ref: nil) }, ocr: ocr).elements
    }

    func renderSoMImage(_ image: CGImage, elements: [UIElement]) -> CGImage? {
        let width = image.width
        let height = image.height
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            return nil
        }

        ctx.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))

        let nsCtx = NSGraphicsContext(cgContext: ctx, flipped: false)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = nsCtx

        let badgeFont = NSFont.boldSystemFont(ofSize: 11)
        let textAttrs: [NSAttributedString.Key: Any] = [
            .font: badgeFont,
            .foregroundColor: NSColor.white
        ]

        let somMode = (ProcessInfo.processInfo.environment["SKYDIVE_SOM_MODE"] ?? "ax_only")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        let drawElements = somMode == "legacy" ? elements : elements.filter { Self.isInteractiveAX($0) }

        for el in drawElements {
            let boxW = max(12.0, CGFloat(el.w) / 1000.0 * CGFloat(width))
            let boxH = max(12.0, CGFloat(el.h) / 1000.0 * CGFloat(height))
            let topLeftX = max(0.0, min(CGFloat(width) - boxW, CGFloat(el.x) / 1000.0 * CGFloat(width) - boxW / 2.0))
            let topLeftY = max(0.0, min(CGFloat(height) - boxH, CGFloat(el.y) / 1000.0 * CGFloat(height) - boxH / 2.0))

            // CGContext origin is bottom-left
            let cgY = CGFloat(height) - topLeftY - boxH
            let boxRect = CGRect(x: topLeftX, y: cgY, width: boxW, height: boxH)

            ctx.setStrokeColor(CGColor(red: 1.0, green: 0.23, blue: 0.19, alpha: 0.85))
            ctx.setLineWidth(1.5)
            ctx.stroke(boxRect)

            let labelStr = NSString(string: "\(el.id)")
            let textSize = labelStr.size(withAttributes: textAttrs)
            let pillW = textSize.width + 6.0
            let pillH = textSize.height + 2.0
            let pillX = max(0.0, min(CGFloat(width) - pillW, topLeftX))
            let aboveY = cgY + boxH + 1.0
            let belowY = cgY - pillH - 1.0
            let pillY: CGFloat
            if aboveY + pillH <= CGFloat(height) {
                pillY = aboveY
            } else if belowY >= 0.0 {
                pillY = belowY
            } else {
                pillY = max(0.0, min(CGFloat(height) - pillH, cgY + boxH - pillH))
            }
            let pillRect = CGRect(x: pillX, y: pillY, width: pillW, height: pillH)

            ctx.setFillColor(CGColor(red: 0.85, green: 0.18, blue: 0.13, alpha: 0.92))
            ctx.fill(pillRect)
            labelStr.draw(at: NSPoint(x: pillX + 3.0, y: pillY + 1.0), withAttributes: textAttrs)
        }

        NSGraphicsContext.restoreGraphicsState()
        return ctx.makeImage()
    }

    static func selectPrimaryWindow(
        candidates: [(rect: CGRect, title: String)]
    ) -> (rect: CGRect, title: String)? {
        let valid = candidates.filter { $0.rect.width >= 300 && $0.rect.height >= 200 }
        guard !valid.isEmpty else { return nil }
        let maxArea = valid.map { $0.rect.width * $0.rect.height }.max() ?? 0
        let mainLike = valid.filter { cand in
            let area = cand.rect.width * cand.rect.height
            return area >= maxArea * 0.55 && (cand.rect.height >= 360 || maxArea < 600 * 400)
        }
        guard !mainLike.isEmpty else {
            return valid.max(by: { ($0.rect.width * $0.rect.height) < ($1.rect.width * $1.rect.height) })
        }
        if let firstTitled = mainLike.first(where: { !$0.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) {
            let firstTitledArea = firstTitled.rect.width * firstTitled.rect.height
            if let largestUntitled = mainLike
                .filter({ $0.title.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty })
                .max(by: { ($0.rect.width * $0.rect.height) < ($1.rect.width * $1.rect.height) }),
               (largestUntitled.rect.width * largestUntitled.rect.height) > firstTitledArea * 1.8 {
                return largestUntitled
            }
            return firstTitled
        }
        return mainLike.first
    }

    private func findFrontmostWindowViaCG(pid: pid_t, frontName: String) -> (rect: CGRect, title: String)? {
        guard pid > 0, frontName != "Finder" else { return nil }
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        var candidates: [(rect: CGRect, title: String)] = []
        for info in list {
            guard let ownerPID = info[kCGWindowOwnerPID as String] as? pid_t, ownerPID == pid else { continue }
            let layer = info[kCGWindowLayer as String] as? Int ?? -1
            if layer != 0 { continue }
            if let alpha = info[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { continue }
            guard let boundsDict = info[kCGWindowBounds as String] as? [String: Any],
                  let rect = CGRect(dictionaryRepresentation: boundsDict as CFDictionary),
                  rect.width >= 300, rect.height >= 200 else {
                continue
            }
            let title = info[kCGWindowName as String] as? String ?? ""
            candidates.append((rect: rect, title: title))
        }
        return Self.selectPrimaryWindow(candidates: candidates)
    }

    func findActivePopupRectViaCG(pid: pid_t, displayBounds: CGRect) -> CGRect? {
        guard pid > 0 else { return nil }
        guard let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return nil
        }
        let hasDisplayBounds = displayBounds.width > 0 && displayBounds.height > 0
        var unionRect: CGRect?
        for info in list {
            guard let ownerPID = info[kCGWindowOwnerPID as String] as? pid_t, ownerPID == pid else { continue }
            let layer = info[kCGWindowLayer as String] as? Int ?? -1
            if layer < 3 { continue }
            if let alpha = info[kCGWindowAlpha as String] as? Double, alpha <= 0.01 { continue }
            guard let boundsDict = info[kCGWindowBounds as String] as? [String: Any],
                  let rect = CGRect(dictionaryRepresentation: boundsDict as CFDictionary),
                  rect.width >= 40, rect.height >= 24 else {
                continue
            }
            if hasDisplayBounds {
                if rect.width >= displayBounds.width * 0.92 && rect.height >= displayBounds.height * 0.92 {
                    continue
                }
                if !rect.intersects(displayBounds) {
                    continue
                }
            }
            unionRect = unionRect.map { $0.union(rect) } ?? rect
        }
        return unionRect
    }

    func renderLastActionCrosshair(_ image: CGImage, normX: Double, normY: Double) -> CGImage? {
        let w = image.width
        let h = image.height
        guard w > 0, h > 0 else { return nil }
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: w,
            height: h,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            return nil
        }
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))

        let clampedX = max(0.0, min(1000.0, normX))
        let clampedY = max(0.0, min(1000.0, normY))
        let cx = CGFloat(clampedX / 1000.0 * Double(w))
        let cgY = CGFloat(h) - CGFloat(clampedY / 1000.0 * Double(h))

        let magentaRed = CGColor(red: 0.96, green: 0.12, blue: 0.45, alpha: 0.95)
        ctx.setStrokeColor(magentaRed)
        ctx.setLineWidth(2.0)
        ctx.strokeEllipse(in: CGRect(x: cx - 12.0, y: cgY - 12.0, width: 24.0, height: 24.0))

        let ticks: [(CGPoint, CGPoint)] = [
            (CGPoint(x: cx - 18.0, y: cgY), CGPoint(x: cx - 5.0, y: cgY)),
            (CGPoint(x: cx + 5.0, y: cgY), CGPoint(x: cx + 18.0, y: cgY)),
            (CGPoint(x: cx, y: cgY - 18.0), CGPoint(x: cx, y: cgY - 5.0)),
            (CGPoint(x: cx, y: cgY + 5.0), CGPoint(x: cx, y: cgY + 18.0)),
        ]
        for (p0, p1) in ticks {
            ctx.move(to: p0)
            ctx.addLine(to: p1)
            ctx.strokePath()
        }

        let nsCtx = NSGraphicsContext(cgContext: ctx, flipped: false)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = nsCtx

        let labelFont = NSFont.boldSystemFont(ofSize: 11)
        let textAttrs: [NSAttributedString.Key: Any] = [
            .font: labelFont,
            .foregroundColor: NSColor.white
        ]
        let badgeStr = NSString(string: "⊕(\(Int(clampedX.rounded())),\(Int(clampedY.rounded())))")
        let textSize = badgeStr.size(withAttributes: textAttrs)
        let pillW = textSize.width + 8.0
        let pillH = textSize.height + 4.0
        let pillX = max(2.0, min(CGFloat(w) - pillW - 2.0, cx + 14.0))
        let pillY = max(2.0, min(CGFloat(h) - pillH - 2.0, cgY + 10.0))
        let pillRect = CGRect(x: pillX, y: pillY, width: pillW, height: pillH)

        ctx.setFillColor(CGColor(red: 0.12, green: 0.04, blue: 0.10, alpha: 0.86))
        ctx.fill(pillRect)
        ctx.setStrokeColor(magentaRed)
        ctx.setLineWidth(1.0)
        ctx.stroke(pillRect)
        badgeStr.draw(at: NSPoint(x: pillX + 4.0, y: pillY + 2.0), withAttributes: textAttrs)

        NSGraphicsContext.restoreGraphicsState()
        return ctx.makeImage()
    }

    func cropROI(normX: Double, normY: Double, patchPx: Int = 320) -> String? {
        guard let img = withLock({ _latestFullResCGImage }) else { return nil }
        let clampedX = max(0.0, min(1000.0, normX))
        let clampedY = max(0.0, min(1000.0, normY))
        let cx = clampedX / 1000.0 * Double(img.width)
        let cy = clampedY / 1000.0 * Double(img.height)
        let half = Double(patchPx) / 2.0
        let x0 = max(0.0, min(Double(max(0, img.width - patchPx)), cx - half))
        let y0 = max(0.0, min(Double(max(0, img.height - patchPx)), cy - half))
        let cropW = min(Double(patchPx), Double(img.width) - x0)
        let cropH = min(Double(patchPx), Double(img.height) - y0)
        let rect = CGRect(x: x0, y: y0, width: cropW, height: cropH).integral
        guard rect.width >= 32, rect.height >= 32, let cropped = img.cropping(to: rect) else {
            return nil
        }

        let xMin = Int((Double(rect.minX) / Double(max(1, img.width)) * 1000.0).rounded())
        let xMax = Int((Double(rect.maxX) / Double(max(1, img.width)) * 1000.0).rounded())
        let yMin = Int((Double(rect.minY) / Double(max(1, img.height)) * 1000.0).rounded())
        let yMax = Int((Double(rect.maxY) / Double(max(1, img.height)) * 1000.0).rounded())

        let annotated: CGImage = {
            let w = cropped.width
            let h = cropped.height
            let colorSpace = CGColorSpaceCreateDeviceRGB()
            guard let ctx = CGContext(
                data: nil,
                width: w,
                height: h,
                bitsPerComponent: 8,
                bytesPerRow: 0,
                space: colorSpace,
                bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
            ) else {
                return cropped
            }
            ctx.draw(cropped, in: CGRect(x: 0, y: 0, width: w, height: h))

            let localX = CGFloat(cx - Double(rect.minX))
            let localCgY = CGFloat(h) - CGFloat(cy - Double(rect.minY))
            let magentaRed = CGColor(red: 0.96, green: 0.12, blue: 0.45, alpha: 0.95)
            ctx.setStrokeColor(magentaRed)
            ctx.setLineWidth(1.5)
            ctx.strokeEllipse(in: CGRect(x: localX - 10.0, y: localCgY - 10.0, width: 20.0, height: 20.0))
            let ticks: [(CGPoint, CGPoint)] = [
                (CGPoint(x: localX - 16.0, y: localCgY), CGPoint(x: localX - 5.0, y: localCgY)),
                (CGPoint(x: localX + 5.0, y: localCgY), CGPoint(x: localX + 16.0, y: localCgY)),
                (CGPoint(x: localX, y: localCgY - 16.0), CGPoint(x: localX, y: localCgY - 5.0)),
                (CGPoint(x: localX, y: localCgY + 5.0), CGPoint(x: localX, y: localCgY + 16.0)),
            ]
            for (p0, p1) in ticks {
                ctx.move(to: p0)
                ctx.addLine(to: p1)
                ctx.strokePath()
            }

            let nsCtx = NSGraphicsContext(cgContext: ctx, flipped: false)
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current = nsCtx
            let font = NSFont.boldSystemFont(ofSize: 10)
            let attrs: [NSAttributedString.Key: Any] = [
                .font: font,
                .foregroundColor: NSColor.white
            ]
            let label = NSString(string: "2x ROI x:\(xMin)..\(xMax) y:\(yMin)..\(yMax) ⊕(\(Int(clampedX.rounded())),\(Int(clampedY.rounded())))")
            let textSize = label.size(withAttributes: attrs)
            let pillW = min(CGFloat(w) - 4.0, textSize.width + 8.0)
            let pillH = textSize.height + 4.0
            let pillRect = CGRect(x: 4.0, y: max(2.0, CGFloat(h) - pillH - 4.0), width: pillW, height: pillH)
            ctx.setFillColor(CGColor(red: 0.12, green: 0.04, blue: 0.10, alpha: 0.85))
            ctx.fill(pillRect)
            label.draw(at: NSPoint(x: 8.0, y: pillRect.minY + 2.0), withAttributes: attrs)
            NSGraphicsContext.restoreGraphicsState()

            return ctx.makeImage() ?? cropped
        }()

        let rep = NSBitmapImageRep(cgImage: annotated)
        guard let data = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.78]) else {
            return nil
        }
        return data.base64EncodedString()
    }

    private func makeAXDirectPlaceholderImage(for rect: CGRect) -> CGImage? {
        let width: Int
        let height: Int
        if rect.width > 0 && rect.height > 0 {
            let scaledW = min(960, max(320, Int(rect.width.rounded())))
            let scaledH = max(200, min(960, Int((Double(scaledW) * Double(rect.height) / Double(rect.width)).rounded())))
            width = scaledW
            height = scaledH
        } else {
            width = 640
            height = 400
        }
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            return nil
        }
        ctx.setFillColor(CGColor(red: 0.08, green: 0.09, blue: 0.12, alpha: 1.0))
        ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
        return ctx.makeImage()
    }

    func captureAndObserve(
        roiFocus: (x: Double, y: Double)? = nil,
        somModeOverride: String? = nil,
        regionUnionPopup: Bool = false,
        lastActionXY: (x: Double, y: Double)? = nil
    ) async throws -> ObservationResult {
        let targetApp = resolveEffectiveTargetApp()
        let frontName = targetApp.name
        let frontPID = targetApp.pid
        let forceFullscreen = ProcessInfo.processInfo.environment["SKYDIVE_CAPTURE_FULLSCREEN"] == "1"
        let checkTs = CFAbsoluteTimeGetCurrent()

        // Determine active window display dynamically
        let axWinFallback = forceFullscreen ? nil : axPrimaryWindowInfo(pid: frontPID).map { (rect: $0.rect, title: $0.title) }
        let winPreview = forceFullscreen ? nil : (findFrontmostWindowViaCG(pid: frontPID, frontName: frontName) ?? axWinFallback)
        let activeDisplayID = winPreview.map { Self.displayIDContaining(rect: $0.rect) } ?? withLock { _currentStreamDisplayID }
        let rawDisplayBounds = CGDisplayBounds(activeDisplayID)
        let activeDisplayBounds = (rawDisplayBounds.width > 0 && rawDisplayBounds.height > 0)
            ? rawDisplayBounds
            : CGRect(x: 0, y: 0, width: 1440, height: 900)
        if let wp = winPreview {
            rebindStreamIfNeeded(for: wp.rect)
        }
        let cgPopup = regionUnionPopup ? findActivePopupRectViaCG(pid: frontPID, displayBounds: activeDisplayBounds) : nil
        let activePopup = regionUnionPopup ? (cgPopup ?? latestPopupRect()) : nil

        if roiFocus == nil, lastActionXY == nil, activePopup == nil, somModeOverride == nil,
           let cached = withLock({ () -> ObservationResult? in
               guard _isStreaming,
                     !_obsCacheDirty,
                     _dirtyMotionFrames == 0,
                     frontPID == _cachedObsPID,
                     activeDisplayID == _currentStreamDisplayID,
                     _cachedObsTime >= (_lastMutationTs + 0.05),
                     (checkTs - _cachedObsTime) <= 2.0,
                     let obs = _cachedObservation else {
                   return nil
               }
               return obs
           }) {
            return cached
        }

        let prePollState = withLock { (running: _isStreaming, mutTs: _lastMutationTs) }
        if prePollState.running, prePollState.mutTs > 0,
           (CFAbsoluteTimeGetCurrent() - prePollState.mutTs) <= 2.0 {
            for _ in 0..<4 {
                let pollNow = CFAbsoluteTimeGetCurrent()
                let isFresh = withLock {
                    Self.isStreamFrameFreshAfterMutation(
                        streamTs: _latestStreamTime,
                        streamSeq: _streamFrameSeq,
                        lastMutationTs: _lastMutationTs,
                        lastMutationSeq: _lastMutationSeq,
                        now: pollNow
                    )
                }
                if isFresh { break }
                try? await Task.sleep(nanoseconds: 35_000_000)
            }
        }

        // Check live SCStream ring buffer first (0ms capture)
        let streamSnap = withLock {
            (running: _isStreaming, pixelBuffer: _latestStreamPixelBuffer, ts: _latestStreamTime, dispID: _currentStreamDisplayID, dispBounds: _currentStreamBounds, seq: _streamFrameSeq, mutTs: _lastMutationTs, mutSeq: _lastMutationSeq)
        }
        let streamRunning = streamSnap.running
        let streamPixelBuffer = streamSnap.pixelBuffer
        let streamTs = streamSnap.ts

        let nowTs = CFAbsoluteTimeGetCurrent()
        let frameAgeSec = nowTs - streamTs

        var cgImage: CGImage?
        var captureRect = activeDisplayBounds
        var captureMode = "display"
        var windowTitle = ""
        var activeFilter: SCContentFilter? = latestFilterSnapshot()
        var usedStream = false
        var frameAgeMs = streamRunning && streamTs > 0 ? max(0, Int((frameAgeSec * 1000.0).rounded())) : -1

        let streamFresh = Self.isStreamFrameFreshAfterMutation(
            streamTs: streamTs,
            streamSeq: streamSnap.seq,
            lastMutationTs: streamSnap.mutTs,
            lastMutationSeq: streamSnap.mutSeq,
            now: nowTs
        )
        if streamRunning, streamSnap.dispID == activeDisplayID, streamFresh,
           let livePB = streamPixelBuffer,
           let liveImg = makeCGImage(from: livePB) {
            if !forceFullscreen, let winInfo = winPreview {
                let effectiveRect = Self.unionWindowAndPopupRect(windowRect: winInfo.rect, popupRect: activePopup, displayBounds: streamSnap.dispBounds)
                let winMid = CGPoint(x: effectiveRect.midX, y: effectiveRect.midY)
                if streamSnap.dispBounds.contains(winMid) {
                    usedStream = true
                    captureRect = effectiveRect
                    windowTitle = winInfo.title
                    captureMode = (activePopup != nil) ? "window_union_popup" : "window"
                    let scaleX = Double(liveImg.width) / max(1.0, Double(streamSnap.dispBounds.width))
                    let scaleY = Double(liveImg.height) / max(1.0, Double(streamSnap.dispBounds.height))
                    let relX = (effectiveRect.origin.x - streamSnap.dispBounds.origin.x) * scaleX
                    let relY = (effectiveRect.origin.y - streamSnap.dispBounds.origin.y) * scaleY
                    let cropW = effectiveRect.width * scaleX
                    let cropH = effectiveRect.height * scaleY
                    let maxRect = CGRect(x: 0, y: 0, width: liveImg.width, height: liveImg.height)
                    let clamped = CGRect(x: relX, y: relY, width: cropW, height: cropH).intersection(maxRect).integral
                    if !clamped.isNull && clamped.width >= 60 && clamped.height >= 60,
                       let cropped = liveImg.cropping(to: clamped) {
                        cgImage = cropped
                    } else {
                        captureRect = streamSnap.dispBounds
                        captureMode = "display"
                        cgImage = liveImg
                    }
                }
            } else {
                usedStream = true
                captureRect = streamSnap.dispBounds
                cgImage = liveImg
            }
        }

        if cgImage == nil {
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true)
                if let targetDisplay = content.displays.first(where: { $0.displayID == activeDisplayID })
                    ?? content.displays.first(where: { $0.displayID == CGMainDisplayID() })
                    ?? content.displays.first {
                    let targetBounds = CGDisplayBounds(targetDisplay.displayID)
                    let candidateWindow: SCWindow? = {
                        guard !forceFullscreen, frontName != "Finder" else { return nil }
                        let matchingWindows = content.windows.filter {
                            $0.owningApplication?.processID == frontPID
                                && $0.isOnScreen
                                && $0.windowLayer == 0
                                && $0.frame.width >= 160
                                && $0.frame.height >= 120
                        }
                        let candidates = matchingWindows.map { (rect: $0.frame, title: $0.title ?? "") }
                        guard let chosen = Self.selectPrimaryWindow(candidates: candidates) ?? candidates.first else { return nil }
                        return matchingWindows.first(where: {
                            $0.frame == chosen.rect && ($0.title ?? "") == chosen.title
                        }) ?? matchingWindows.first
                    }()

                    let isTrueFrontmost = (NSWorkspace.shared.frontmostApplication?.processIdentifier == frontPID)
                    var usesDisplayCrop = false
                    let filter: SCContentFilter
                    if let win = candidateWindow {
                        if activePopup == nil && (!regionUnionPopup || !isTrueFrontmost) {
                            filter = SCContentFilter(desktopIndependentWindow: win)
                            captureRect = win.frame
                            captureMode = "window"
                            windowTitle = win.title ?? ""
                        } else {
                            let myPID = ProcessInfo.processInfo.processIdentifier
                            let excludedApps = content.applications.filter { $0.processID == myPID }
                            filter = SCContentFilter(display: targetDisplay, excludingApplications: excludedApps, exceptingWindows: [])
                            captureRect = Self.unionWindowAndPopupRect(windowRect: win.frame, popupRect: activePopup, displayBounds: targetBounds)
                            captureMode = (activePopup != nil) ? "window_union_popup" : "window"
                            windowTitle = win.title ?? ""
                            usesDisplayCrop = true
                        }
                    } else {
                        let myPID = ProcessInfo.processInfo.processIdentifier
                        let excludedApps = content.applications.filter { $0.processID == myPID }
                        filter = SCContentFilter(display: targetDisplay, excludingApplications: excludedApps, exceptingWindows: [])
                        captureRect = targetBounds
                        captureMode = "display"
                        windowTitle = content.windows.first(where: {
                            $0.owningApplication?.processID == frontPID && $0.isOnScreen && ($0.title?.isEmpty == false)
                        })?.title ?? ""
                    }
                    activeFilter = filter

                    let sourceW = max(1.0, Double(captureRect.width))
                    let sourceH = max(1.0, Double(captureRect.height))
                    let targetWidth = min(1280, max(1, Int(sourceW.rounded())))
                    let scale = Double(targetWidth) / sourceW
                    let targetHeight = max(1, Int((sourceH * scale).rounded()))

                    let config = SCStreamConfiguration()
                    config.width = targetWidth
                    config.height = targetHeight
                    config.showsCursor = true
                    config.pixelFormat = kCVPixelFormatType_32BGRA
                    if usesDisplayCrop {
                        config.sourceRect = CGRect(
                            x: captureRect.origin.x - targetBounds.origin.x,
                            y: captureRect.origin.y - targetBounds.origin.y,
                            width: captureRect.width,
                            height: captureRect.height
                        )
                    }

                    cgImage = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
                    frameAgeMs = 0
                }
            } catch {
                // Fall through to ax_direct when display is asleep or ScreenCaptureKit fails
            }

            if cgImage == nil {
                captureMode = "ax_direct"
                activeFilter = nil
                usedStream = false
                frameAgeMs = -1
                if !forceFullscreen, let wp = winPreview {
                    captureRect = wp.rect
                    windowTitle = wp.title
                } else if !forceFullscreen, let axWin = axPrimaryWindowInfo(pid: frontPID) {
                    captureRect = axWin.rect
                    windowTitle = axWin.title
                } else {
                    captureRect = activeDisplayBounds
                    windowTitle = ""
                }
                cgImage = makeAXDirectPlaceholderImage(for: captureRect)
            }
        }

        guard let capturedCG = cgImage else {
            throw NSError(domain: "ScreenObserver", code: 2, userInfo: [NSLocalizedDescriptionKey: "Failed to capture image"])
        }
        withLock { _latestFullResCGImage = capturedCG }

        let backend = ProcessInfo.processInfo.environment["SKYDIVE_VLM_BACKEND"]?.lowercased() ?? "openai"
        let isRemoteBackend = (backend == "vllm" || backend == "openai")
        let defaultVlmWidth = isRemoteBackend ? 960 : 768
        let vlmMaxWidth = Int(ProcessInfo.processInfo.environment["SKYDIVE_VLM_IMAGE_WIDTH"] ?? "") ?? defaultVlmWidth
        let rawDownscaled = downscaleImage(capturedCG, maxWidth: vlmMaxWidth) ?? capturedCG

        let rawPath = "/tmp/skydive_raw_latest.jpg"
        let rawRep = NSBitmapImageRep(cgImage: rawDownscaled)
        if let rawData = rawRep.representation(using: .jpeg, properties: [.compressionFactor: 0.72]) {
            try? rawData.write(to: URL(fileURLWithPath: rawPath))
        }

        let useFastOCR = ProcessInfo.processInfo.environment["SKYDIVE_OCR_FAST"] == "1"
        let somMode = (somModeOverride ?? ProcessInfo.processInfo.environment["SKYDIVE_SOM_MODE"] ?? "ax_only")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        let axElements = extractAXElements(pid: frontPID, captureRect: captureRect)
        let interactiveAX = axElements.filter { Self.isInteractiveAX($0.element) }
        let labeledInteractiveAX = interactiveAX.filter { !$0.element.text.isEmpty }
        let emptyAXTextCount = interactiveAX.filter { $0.element.text.isEmpty }.count
        let needsOCR = (captureMode != "ax_direct")
            && ((somMode == "legacy")
                || interactiveAX.count < 12
                || labeledInteractiveAX.count < 10
                || (interactiveAX.count > 0 && emptyAXTextCount * 2 >= interactiveAX.count))
        let isLargeRichAXWindow = (somMode == "clean" && roiFocus == nil && interactiveAX.count >= 20 && (captureRect.width * captureRect.height) > 450_000)
        let ocrFastMode = useFastOCR || isLargeRichAXWindow
        let ocrElements: [UIElement] = needsOCR
            ? runIncrementalVisionOCR(rawDownscaled, pid: frontPID, captureRect: captureRect, fast: ocrFastMode)
            : []

        let merged: [UIElement]
        let ocrOnly: [UIElement]
        var somImage: CGImage
        if somMode == "legacy" {
            let mergedResult = mergeElementsWithRefs(ax: axElements, ocr: ocrElements)
            merged = mergedResult.elements
            ocrOnly = merged
            updateLatestObservation(
                elements: merged,
                captureRect: captureRect,
                axRefs: mergedResult.axRefs,
                filter: activeFilter,
                ocrElements: ocrOnly
            )
            somImage = renderSoMImage(rawDownscaled, elements: merged) ?? rawDownscaled
        } else {
            let separated = mergeSeparatedElements(ax: axElements, ocr: ocrElements)
            merged = separated.interactive
            if captureMode == "ax_direct" && separated.ocrOnly.isEmpty {
                ocrOnly = Array(axElements.map(\.element).filter { $0.role == "text" && !$0.text.isEmpty }.prefix(25))
            } else {
                ocrOnly = separated.ocrOnly
            }
            updateLatestObservation(
                elements: merged,
                captureRect: captureRect,
                axRefs: separated.axRefs,
                filter: activeFilter,
                ocrElements: ocrOnly
            )
            if somMode == "clean" {
                somImage = rawDownscaled
            } else {
                somImage = renderSoMImage(rawDownscaled, elements: merged) ?? rawDownscaled
            }
        }
        if let lastXY = lastActionXY {
            somImage = renderLastActionCrosshair(somImage, normX: lastXY.x, normY: lastXY.y) ?? somImage
        }

        let somPath = "/tmp/skydive_som_debug.jpg"
        let somRep = NSBitmapImageRep(cgImage: somImage)
        var somB64 = ""
        let maxBytes = isRemoteBackend ? 240_000 : 100_000
        let fallbackFactor: CGFloat = isRemoteBackend ? 0.64 : 0.56
        if var somData = somRep.representation(using: .jpeg, properties: [.compressionFactor: 0.76]) {
            if somData.count > maxBytes,
               let slimData = somRep.representation(using: .jpeg, properties: [.compressionFactor: fallbackFactor]) {
                somData = slimData
            }
            somB64 = somData.base64EncodedString()
            try? somData.write(to: URL(fileURLWithPath: somPath))
        }

        let roiB64 = roiFocus.flatMap { cropROI(normX: $0.x, normY: $0.y) } ?? ""
        let snapState = withLock { () -> (tiles: Int, epoch: UInt64) in
            _latestObservationEpoch &+= 1
            _latestObservedPID = frontPID
            _latestObservedMode = captureMode
            return (_isStreaming ? _latestActiveTiles : 0, _latestObservationEpoch)
        }
        let curTiles = snapState.tiles
        let activeURL: String
        if BrowserBridge.isSupportedBrowser(frontName) {
            let urlRes = BrowserBridge.shared.getActiveURLSync(appName: frontName, preferredPID: frontPID)
            activeURL = (urlRes["url"] as? String) ?? ""
        } else {
            activeURL = ""
        }

        let result = ObservationResult(
            screenshot_path: somPath,
            raw_screenshot_path: rawPath,
            screenshot_b64: somB64,
            roi_b64: roiB64,
            active_tiles: curTiles,
            stream_active: usedStream,
            frame_age_ms: frameAgeMs,
            capture_mode: captureMode,
            capture_rect: [
                Int(captureRect.origin.x.rounded()),
                Int(captureRect.origin.y.rounded()),
                Int(captureRect.width.rounded()),
                Int(captureRect.height.rounded())
            ],
            frontmost_app: frontName,
            window_title: windowTitle,
            screen_width: Int(activeDisplayBounds.width),
            screen_height: Int(activeDisplayBounds.height),
            installed_apps: installedApps,
            ui_elements: merged,
            ocr_elements: ocrOnly,
            observation_epoch: snapState.epoch,
            frontmost_pid: frontPID,
            active_url: activeURL,
            frame_diff_score: withLock { _lastFrameDiffScore },
            display_id: activeDisplayID
        )
        if roiFocus == nil && lastActionXY == nil {
            withLock {
                _cachedObservation = result
                _cachedObsTime = CFAbsoluteTimeGetCurrent()
                _cachedObsPID = frontPID
                _dirtyMotionFrames = 0
                _obsCacheDirty = false
            }
        }
        return result
    }

    private func downscaleImage(_ image: CGImage, maxWidth: Int) -> CGImage? {
        guard image.width > maxWidth, maxWidth > 0 else { return image }
        let ratio = Double(maxWidth) / Double(image.width)
        let newHeight = max(1, Int((Double(image.height) * ratio).rounded()))
        let colorSpace = image.colorSpace ?? CGColorSpaceCreateDeviceRGB()
        guard let ctx = CGContext(
            data: nil,
            width: maxWidth,
            height: newHeight,
            bitsPerComponent: 8,
            bytesPerRow: 0,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            return nil
        }
        ctx.interpolationQuality = .high
        ctx.draw(image, in: CGRect(x: 0, y: 0, width: maxWidth, height: newHeight))
        return ctx.makeImage()
    }

    private func grayscaleThumbBytes(_ image: CGImage, w: Int = 160, h: Int = 90) -> [UInt8]? {
        let colorSpace = CGColorSpaceCreateDeviceGray()
        var buf = [UInt8](repeating: 0, count: w * h)
        let ok = buf.withUnsafeMutableBytes { ptr -> Bool in
            guard let base = ptr.baseAddress,
                  let ctx = CGContext(
                      data: base,
                      width: w,
                      height: h,
                      bitsPerComponent: 8,
                      bytesPerRow: w,
                      space: colorSpace,
                      bitmapInfo: CGImageAlphaInfo.none.rawValue
                  ) else {
                return false
            }
            ctx.interpolationQuality = .low
            ctx.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
            return true
        }
        return ok ? buf : nil
    }

    func waitForScreenSettle(minWaitMs: Int, maxWaitMs: Int) async -> Bool {
        let start = Date()
        let baselineSeq = withLock { _streamFrameSeq }
        if minWaitMs > 0 {
            try? await Task.sleep(nanoseconds: UInt64(minWaitMs) * 1_000_000)
        }
        guard hasScreenCapturePermission() else {
            return false
        }

        let streamSnap = withLock {
            (active: _isStreaming, age: CFAbsoluteTimeGetCurrent() - _latestStreamTime)
        }

        if streamSnap.active && streamSnap.age < 0.8 {
            var sawChange = false
            var lastSeenSeq = baselineSeq
            var quietSince: CFAbsoluteTime? = nil
            while Int(Date().timeIntervalSince(start) * 1000.0) < maxWaitMs {
                let now = CFAbsoluteTimeGetCurrent()
                let stats = withLock {
                    (tiles: _latestActiveTiles, diff: _latestGlobalDiff, seq: _streamFrameSeq)
                }
                if stats.seq != lastSeenSeq && (stats.tiles >= 3 || stats.diff >= (3.5 / 255.0)) {
                    sawChange = true
                    quietSince = nil
                    lastSeenSeq = stats.seq
                } else {
                    if stats.seq != lastSeenSeq {
                        if stats.seq > baselineSeq {
                            sawChange = sawChange || stats.tiles > 0 || stats.diff >= (1.5 / 255.0)
                        }
                        lastSeenSeq = stats.seq
                    }
                    if quietSince == nil {
                        quietSince = now
                    }
                    if let qs = quietSince {
                        let quietMs = (now - qs) * 1000.0
                        if (sawChange && quietMs >= 150.0) || (!sawChange && quietMs >= 240.0) {
                            return true
                        }
                    }
                }
                try? await Task.sleep(nanoseconds: 50_000_000)
            }
            return false
        }

        let filter: SCContentFilter
        if let cached = latestFilterSnapshot() {
            filter = cached
        } else {
            let activeDispID: CGDirectDisplayID = {
                if let front = NSWorkspace.shared.frontmostApplication,
                   let win = findFrontmostWindowViaCG(pid: front.processIdentifier, frontName: front.localizedName ?? "") {
                    return Self.displayIDContaining(rect: win.rect)
                }
                return withLock { _currentStreamDisplayID }
            }()
            guard let content = try? await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: true),
                  let targetDisplay = content.displays.first(where: { $0.displayID == activeDispID })
                    ?? content.displays.first(where: { $0.displayID == CGMainDisplayID() })
                    ?? content.displays.first else {
                return false
            }
            let myPID = ProcessInfo.processInfo.processIdentifier
            let excludedApps = content.applications.filter { $0.processID == myPID }
            filter = SCContentFilter(display: targetDisplay, excludingApplications: excludedApps, exceptingWindows: [])
        }

        let cfg = SCStreamConfiguration()
        cfg.width = 160
        cfg.height = 90
        cfg.showsCursor = false
        cfg.pixelFormat = kCVPixelFormatType_32BGRA

        var prevThumb: [UInt8]? = nil
        var sawChange = false
        var quietSince: CFAbsoluteTime? = nil
        while Int(Date().timeIntervalSince(start) * 1000.0) < maxWaitMs {
            if let img = try? await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg),
               let curr = grayscaleThumbBytes(img) {
                let now = CFAbsoluteTimeGetCurrent()
                if let prev = prevThumb, prev.count == curr.count {
                    let stats = computeTileDiffStats(prev: prev, curr: curr)
                    if stats.activeTiles >= 3 || stats.globalDiff >= (3.5 / 255.0) {
                        sawChange = true
                        quietSince = nil
                    } else {
                        if quietSince == nil { quietSince = now }
                        if let qs = quietSince {
                            let quietMs = (now - qs) * 1000.0
                            if (sawChange && quietMs >= 160.0) || (!sawChange && quietMs >= 320.0) {
                                return true
                            }
                        }
                    }
                }
                prevThumb = curr
            }
            try? await Task.sleep(nanoseconds: 100_000_000)
        }
        return false
    }

    func testSyntheticSoM() -> (passed: Bool, elements: [UIElement], somImagePath: String, windowCoordPassed: Bool) {
        let width = 800
        let height = 400
        let colorSpace = CGColorSpaceCreateDeviceRGB()
        let somTestPath = "/tmp/skydive_som_self_test.jpg"
        guard let ctx = CGContext(
            data: nil,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: width * 4,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else {
            return (false, [], somTestPath, false)
        }

        ctx.setFillColor(CGColor(red: 1, green: 1, blue: 1, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))

        let nsCtx = NSGraphicsContext(cgContext: ctx, flipped: false)
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = nsCtx

        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 32, weight: .bold),
            .foregroundColor: NSColor.black
        ]
        NSString(string: "TOP LEFT BUTTON").draw(at: NSPoint(x: 40, y: 320), withAttributes: attrs)
        NSString(string: "BOTTOM RIGHT").draw(at: NSPoint(x: 480, y: 40), withAttributes: attrs)

        NSGraphicsContext.restoreGraphicsState()

        guard let cgImg = ctx.makeImage() else {
            return (false, [], somTestPath, false)
        }

        let ocr = runVisionOCROnImage(cgImg)
        let syntheticAX = [
            UIElement(id: 0, source: "ax", role: "input", text: "Ask anything", x: 500, y: 500, w: 320, h: 90)
        ]
        let merged = mergeElements(ax: syntheticAX, ocr: ocr)

        var wroteSom = false
        if let somImg = renderSoMImage(cgImg, elements: merged) {
            let rep = NSBitmapImageRep(cgImage: somImg)
            if let data = rep.representation(using: .jpeg, properties: [.compressionFactor: 0.8]) {
                try? data.write(to: URL(fileURLWithPath: somTestPath))
                wroteSom = FileManager.default.fileExists(atPath: somTestPath)
            }
        }

        // Verify window-offset coordinate mapping: captureRect (100, 50, 800, 400) -> (500, 500) => (500, 250)
        let testRect = CGRect(x: 100, y: 50, width: 800, height: 400)
        updateLatestObservation(elements: merged, captureRect: testRect)
        let mapped = ActionExecutor.shared.normalizedToScreenPoint(x: 500, y: 500)
        let windowCoordPassed = abs(mapped.x - 500.0) < 1.0 && abs(mapped.y - 250.0) < 1.0

        let topEl = merged.first(where: { $0.text.uppercased().contains("TOP") })
        let botEl = merged.first(where: { $0.text.uppercased().contains("BOTTOM") })
        let ok = wroteSom && merged.count >= 3 && topEl != nil && botEl != nil && topEl!.y < 350 && botEl!.y > 650
        return (ok, merged, somTestPath, windowCoordPassed)
    }
}
