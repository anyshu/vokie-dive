import Accelerate
import AppKit
import AVFoundation
import Carbon.HIToolbox
import CoreMedia
import Foundation
import Speech

// MARK: - Voice Engine Mode

enum VoiceEngineMode: String, CaseIterable, Sendable {
    case vokie = "vokie"
    case localDuplex = "local_duplex"

    var displayName: String {
        switch self {
        case .vokie:
            return "Vokie 云端语音 (QUIC + JEV)"
        case .localDuplex:
            return "本机全双工语音 (macOS 端侧)"
        }
    }

    var shortLabel: String {
        switch self {
        case .vokie:
            return "Vokie"
        case .localDuplex:
            return "本机全双工"
        }
    }

    static func parse(_ raw: String?) -> VoiceEngineMode? {
        guard let raw else { return nil }
        let norm = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch norm {
        case "vokie", "cloud", "quic", "remote":
            return .vokie
        case "local", "local_duplex", "local-duplex", "apple", "native", "macos", "duplex":
            return .localDuplex
        default:
            return nil
        }
    }
}

// MARK: - Local Speech Context Catalog

enum LocalSpeechContextCatalog {
    private struct Snapshot {
        let timestamp: TimeInterval
        let strings: [String]
    }

    private static let lock = NSLock()
    private static var cache: Snapshot?
    private static var warming = false

    static func warm() {
        let shouldStart: Bool = lock.withLock {
            let now = ProcessInfo.processInfo.systemUptime
            if let cache, now - cache.timestamp < 120 { return false }
            if warming { return false }
            warming = true
            return true
        }
        guard shouldStart else { return }
        Task.detached(priority: .utility) {
            let snapshot = buildSnapshot()
            lock.withLock {
                cache = snapshot
                warming = false
            }
        }
    }

    static func contextualStrings() -> [String] {
        let cached: Snapshot? = lock.withLock { cache }
        if let cached {
            if ProcessInfo.processInfo.systemUptime - cached.timestamp >= 120 { warm() }
            return cached.strings
        }
        warm()
        return []
    }

    private static func buildSnapshot() -> Snapshot {
        let fm = FileManager.default
        let home = NSHomeDirectory()
        let appDirs = [
            "/System/Applications",
            "/System/Applications/Utilities",
            "/Applications",
            "/Applications/Utilities",
            home + "/Applications"
        ]
        var terms: [String] = [
            "YouTube", "B站", "哔哩哔哩", "网易云音乐", "Chrome", "Safari",
            "微信", "飞书", "钉钉", "Antigravity", "Cursor", "VS Code",
            "往下滑", "往上滑", "翻页", "上一页", "暂停", "继续播放", "下一首", "上一首",
            "停止", "取消", "确认"
        ]
        var seen = Set(terms.map { $0.lowercased() })

        func addTerm(_ raw: String?) {
            guard let raw else { return }
            var clean = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            if clean.hasSuffix(".app") { clean = String(clean.dropLast(4)) }
            guard clean.count >= 2, clean.count <= 40, seen.insert(clean.lowercased()).inserted else { return }
            terms.append(clean)
        }

        for dir in appDirs {
            guard let items = try? fm.contentsOfDirectory(
                at: URL(fileURLWithPath: dir, isDirectory: true),
                includingPropertiesForKeys: nil,
                options: [.skipsHiddenFiles]
            ) else { continue }
            for url in items where url.pathExtension == "app" {
                addTerm(url.deletingPathExtension().lastPathComponent)
                let plistURL = url.appendingPathComponent("Contents/Info.plist")
                if let data = try? Data(contentsOf: plistURL),
                   let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any] {
                    addTerm(plist["CFBundleDisplayName"] as? String)
                    addTerm(plist["CFBundleName"] as? String)
                }
            }
        }
        return Snapshot(timestamp: ProcessInfo.processInfo.systemUptime, strings: Array(terms.prefix(256)))
    }
}

// MARK: - Adaptive Full-Duplex Speech Endpoint (adapted from BestWay Endpoint.swift)

struct LocalSpeechEndpoint: Sendable {
    enum Event: Equatable, Sendable {
        case prepare
        case clause
        case resumed
        case finish
    }

    enum Regime: Equatable, Sendable {
        case complete
        case neutral
        case incomplete
    }

    private var voiced: TimeInterval = 0
    private(set) var quiet: TimeInterval = 0
    private var prepared = false
    private var clauseReported = false
    private var sampled: TimeInterval = 0
    private var minimum = Float.infinity
    private var maximum: Float = 0
    private(set) var quietLimit: Float = 0.002
    private var resumeStreak = 0
    private var pendingResumeDuration: TimeInterval = 0
    private var pendingResumeVoiced: TimeInterval = 0
    private var lastTranscript = ""
    private var transcriptStable: TimeInterval = 0
    private var peakVoiced: Float = 0
    private var steadyNoiseDuration: TimeInterval = 0
    private var steadyNoiseMin = Float.infinity
    private var steadyNoiseMax: Float = 0
    private(set) var didNoiseEscape = false

    mutating func resetUtterance() {
        voiced = 0
        quiet = 0
        prepared = false
        clauseReported = false
        resumeStreak = 0
        pendingResumeDuration = 0
        pendingResumeVoiced = 0
        lastTranscript = ""
        transcriptStable = 0
        peakVoiced = 0
        steadyNoiseDuration = 0
        steadyNoiseMin = .infinity
        steadyNoiseMax = 0
        didNoiseEscape = false
    }

    static func normalizedLevel(_ rms: Float) -> Float {
        let clamped = max(rms, 1e-5)
        let db = 20.0 * log10f(clamped)
        return max(0, min(1, (db + 50.0) / 50.0))
    }

    static func slices(_ buffer: AVAudioPCMBuffer) -> [(level: Float, duration: TimeInterval)] {
        let total = Int(buffer.frameLength)
        let sampleRate = buffer.format.sampleRate
        guard total > 0, sampleRate > 0, let samples = buffer.floatChannelData else { return [] }
        let duration = Double(total) / sampleRate
        if duration <= 0.025 {
            var rms: Float = 0
            vDSP_rmsqv(samples[0], vDSP_Stride(buffer.stride), &rms, vDSP_Length(total))
            return [(rms, duration)]
        }
        let count = max(2, Int(ceil(duration / 0.02)))
        let base = total / count
        let remainder = total % count
        var result: [(level: Float, duration: TimeInterval)] = []
        result.reserveCapacity(count)
        var offset = 0
        for index in 0..<count {
            let length = base + (index < remainder ? 1 : 0)
            guard length > 0 else { continue }
            var rms: Float = 0
            vDSP_rmsqv(
                samples[0].advanced(by: offset * buffer.stride),
                vDSP_Stride(buffer.stride),
                &rms,
                vDSP_Length(length)
            )
            result.append((rms, Double(length) / sampleRate))
            offset += length
        }
        return result
    }

    private static let trailingPausePunctuation = CharacterSet(charactersIn: "，,、：:；;…")
    private static let terminalPunctuation = CharacterSet(charactersIn: "。！？!?")
    private static let allTrailingPunctuation = CharacterSet(charactersIn: "，。！？；,!?;、：:….")

    private static let chineseConjunctionSuffix = try! NSRegularExpression(
        pattern: #"(?:然后|接下来|紧接着|接着|随后|并且|而且|以及|或者|还是|如果|假如|要是|因为|所以|但是|不过|还有|另外|顺便|不仅|除了|只要|除非|虽然|(?<![不一重])再|(?<![\p{Han}])并|(?<![总求中饱柔温])和|跟|(?<![给赋授参])与)$"#
    )
    private static let englishConjunctionSuffix = try! NSRegularExpression(
        pattern: #"(?i)\b(?:and|then|next|or|if|but|so|because|also|plus|with|after|while|before|until|unless)$"#
    )
    private static let fillerSuffix = try! NSRegularExpression(
        pattern: #"(?:那个啥|那个|这个|就是说|就是|怎么说|嗯+|呃+|啊+|额+|\b(?i:um+|uh+|er+|ah+|hmm+|like|well))$"#
    )
    private static let alwaysDanglingSuffix = try! NSRegularExpression(
        pattern: #"(?:帮我|给我|帮|把|将|(?<![收找看做得遇回想听达提])到|在|往|从|向|对|给|让|叫|使|拿|用|按|改成|改为|换成|变成|设为|调成|的|地|得|着)$"#
    )
    private static let danglingVerbSuffix = try! NSRegularExpression(
        pattern: #"(?:打开|开启|启动|关闭|删除|删掉|移除|卸载|安装|下载|发送|发给|传给|搜索|查找|查一下|查|查看|看一下|计算|算一下|新建|创建|复制|粘贴|移动|点击|点一下|输入|保存|写入|修改|调整|设置)$"#
    )
    private static let englishDanglingSuffix = try! NSRegularExpression(
        pattern: #"(?i)\b(?:open|launch|start|close|search|find|lookup|delete|remove|send|change|set|create|click|type|run|execute|calculate|compute|move|copy|save|write|to|in|on|at|for|from|by|about|into|onto|of|the|a|an|my|this|that|these|those)$"#
    )
    private static let completeCommandPattern = try! NSRegularExpression(
        pattern: #"^(?:(?:请|帮我|给我|帮|麻烦|(?i:please|can you|could you)\s*)*(?:停止|停下|停一下|暂停|取消|继续|继续播放|刷新|截图|返回|上一页|下一页|往下滑|往上滑|翻页|下一首|上一首|确定|确认|完成|好的|是的|退出|(?i:stop|cancel|pause|resume|refresh|back|done|yes|ok))|(?:请|帮我|给我|帮|麻烦)*[把将].+\S|(?:请|帮我|给我|帮|麻烦|(?i:please|can you|could you)\s*)*(?:打开|开启|启动|关闭|搜索|查找|查一下|查|查看|看一下|看|计算|算一下|算|运行|执行|点击|播放|跳转|输入|新建|创建|删除|删掉|发送|保存|复制|移动|切换到|(?i:open|launch|start|close|search|find|play|calculate|compute|run|click|type|delete|send|create|check|show|go to)\s+)\S.*)$"#
    )

    private static func matches(_ regex: NSRegularExpression, _ text: String) -> Bool {
        regex.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) != nil
    }

    private static func hasUnclosedDelimiters(_ text: String) -> Bool {
        var parens = 0, fullParens = 0, brackets = 0, braces = 0, quotes = 0
        for ch in text {
            switch ch {
            case "(": parens += 1
            case ")": parens = max(0, parens - 1)
            case "（": fullParens += 1
            case "）": fullParens = max(0, fullParens - 1)
            case "[": brackets += 1
            case "]": brackets = max(0, brackets - 1)
            case "{": braces += 1
            case "}": braces = max(0, braces - 1)
            case "「": quotes += 1
            case "」": quotes = max(0, quotes - 1)
            default: break
            }
        }
        return parens > 0 || fullParens > 0 || brackets > 0 || braces > 0 || quotes > 0
    }

    static func classify(
        _ transcript: String,
        stableDuration: TimeInterval,
        isFinal: Bool = false,
        needsContinuation: Bool = false
    ) -> Regime {
        if needsContinuation { return .incomplete }
        let trimmed = transcript.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return .neutral }
        if hasUnclosedDelimiters(trimmed) { return .incomplete }
        if let last = trimmed.last {
            if "/\\:+*÷×−＋－＝=-(".contains(last)
                || last.unicodeScalars.allSatisfy({ trailingPausePunctuation.contains($0) }) {
                return .incomplete
            }
        }
        let core = trimmed
            .trimmingCharacters(in: allTrailingPunctuation)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !core.isEmpty else { return .incomplete }
        if matches(chineseConjunctionSuffix, core)
            || matches(englishConjunctionSuffix, core)
            || matches(fillerSuffix, core)
            || matches(alwaysDanglingSuffix, core)
            || matches(englishDanglingSuffix, core) {
            return .incomplete
        }
        if matches(danglingVerbSuffix, core) {
            let hasPreverbalObject = core.range(of: #"[把将].+"#, options: .regularExpression) != nil
            if !hasPreverbalObject { return .incomplete }
        }
        guard stableDuration >= 0.12 || isFinal else { return .neutral }
        if let last = trimmed.last,
           last == "." || last.unicodeScalars.allSatisfy({ terminalPunctuation.contains($0) }) {
            return .complete
        }
        if isFinal || matches(completeCommandPattern, core) {
            return .complete
        }
        return .neutral
    }

    mutating func observe(
        level: Float,
        duration: TimeInterval,
        hasTranscript: Bool,
        transcript: String = "",
        stableDuration: TimeInterval? = nil,
        isFinal: Bool = false,
        needsContinuation: Bool = false
    ) -> Event? {
        if !transcript.isEmpty {
            if transcript == lastTranscript {
                transcriptStable += duration
            } else {
                lastTranscript = transcript
                transcriptStable = 0
            }
        } else {
            lastTranscript = ""
            transcriptStable = 0
        }
        let effectiveStable = max(transcriptStable, stableDuration ?? 0)

        if hasTranscript { sampled = 0.2 }
        if sampled + 1e-9 < 0.2 {
            minimum = min(minimum, level)
            maximum = max(maximum, level)
            sampled += duration
            if sampled + 1e-9 >= 0.2 && maximum < 0.008 && maximum <= minimum * 1.3 {
                quietLimit = max(quietLimit, minimum * 1.35)
            }
        }
        if level < quietLimit && quietLimit > 0.002 {
            let target = max(Float(0.002), level * 1.35)
            if target < quietLimit {
                let alpha = Float(1.0 - exp(-duration / 0.8))
                quietLimit += (target - quietLimit) * alpha
                if quietLimit < 0.00205 && target <= 0.002 { quietLimit = 0.002 }
            }
        }
        if level >= quietLimit {
            // Steady-noise escape (750ms fan/HVAC hum mid-utterance)
            if voiced >= 0.12 && hasTranscript && peakVoiced > 0 && level <= peakVoiced * 0.32 && level < 0.035 {
                let nextMin = min(steadyNoiseMin, level)
                let nextMax = max(steadyNoiseMax, level)
                if nextMin > 0 && nextMax <= nextMin * 2.0 {
                    steadyNoiseMin = nextMin
                    steadyNoiseMax = nextMax
                    steadyNoiseDuration += duration
                    if steadyNoiseDuration + 1e-9 >= 0.75 {
                        quietLimit = max(quietLimit, min(peakVoiced * 0.4, steadyNoiseMax * 1.15))
                        steadyNoiseDuration = 0
                        steadyNoiseMin = .infinity
                        steadyNoiseMax = 0
                        didNoiseEscape = true
                        return .finish
                    }
                    if steadyNoiseDuration + 1e-9 >= 0.22 && !clauseReported {
                        let regime = Self.classify(
                            transcript,
                            stableDuration: effectiveStable,
                            isFinal: isFinal,
                            needsContinuation: needsContinuation
                        )
                        if regime != .incomplete {
                            clauseReported = true
                            return .clause
                        }
                    }
                    return nil
                } else {
                    steadyNoiseMin = level
                    steadyNoiseMax = level
                    steadyNoiseDuration = duration
                }
            } else {
                steadyNoiseDuration = 0
                steadyNoiseMin = .infinity
                steadyNoiseMax = 0
            }

            // Require 2 consecutive above-threshold frames to break >150ms silence
            if voiced >= 0.12 && quiet > 0.15 {
                resumeStreak += 1
                if resumeStreak < 2 {
                    pendingResumeDuration += duration
                    if level >= 4 * quietLimit { pendingResumeVoiced += duration }
                    return nil
                }
                voiced += pendingResumeVoiced
                pendingResumeDuration = 0
                pendingResumeVoiced = 0
                resumeStreak = 0
            } else {
                resumeStreak = 0
                pendingResumeDuration = 0
                pendingResumeVoiced = 0
            }
            if level >= 4 * quietLimit {
                voiced += duration
                peakVoiced = max(peakVoiced, level)
            }
            quiet = 0
            prepared = false
            if clauseReported {
                clauseReported = false
                return .resumed
            }
            return nil
        }

        steadyNoiseDuration = 0
        steadyNoiseMin = .infinity
        steadyNoiseMax = 0
        if resumeStreak > 0 {
            quiet += pendingResumeDuration
            resumeStreak = 0
            pendingResumeDuration = 0
            pendingResumeVoiced = 0
        }
        guard voiced >= 0.12 else { return nil }
        quiet += duration
        guard hasTranscript else { return nil }
        let regime = Self.classify(
            transcript,
            stableDuration: effectiveStable,
            isFinal: isFinal,
            needsContinuation: needsContinuation
        )
        let noisePenalty = quietLimit > 0.002 ? min(0.03, Double(quietLimit - 0.002) * 8.0) : 0
        let cutoff: TimeInterval
        switch regime {
        case .complete: cutoff = 0.28 + noisePenalty
        case .neutral: cutoff = 0.40 + noisePenalty
        case .incomplete: cutoff = 0.90
        }
        if quiet + 1e-9 >= cutoff { return .finish }
        if quiet + 1e-9 >= 0.18 && !prepared {
            prepared = true
            return .prepare
        }
        if regime != .incomplete && quiet + 1e-9 >= 0.22 && !clauseReported {
            clauseReported = true
            return .clause
        }
        return nil
    }
}

// MARK: - Local Instant Command (<200ms fast-path with strict allowPartialExecution gating)

enum LocalInstantCommand: Equatable, Sendable {
    case scroll(dy: Int32, label: String)
    case shortcut(keyCode: CGKeyCode, modifiers: CGEventFlags, label: String)
    case mediaKey(keyType: Int32, label: String)
    case openBrowser

    /// Site/search/app fast-paths stay on the orchestrator/final path so mid-sentence
    /// partials like "在B站搜索凡..." never fire prematurely.
    var allowPartialExecution: Bool {
        switch self {
        case .scroll, .shortcut, .mediaKey:
            return true
        case .openBrowser:
            return false
        }
    }

    var label: String {
        switch self {
        case let .scroll(_, label): return label
        case let .shortcut(_, _, label): return label
        case let .mediaKey(_, label): return label
        case .openBrowser: return "打开浏览器"
        }
    }

    static func parse(_ raw: String) -> LocalInstantCommand? {
        let trimmed = raw
            .trimmingCharacters(in: CharacterSet.whitespacesAndNewlines.union(CharacterSet(charactersIn: "，。！？,!?.、：:")))
        guard !trimmed.isEmpty, trimmed.count <= 14 else { return nil }
        let stripped = trimmed
            .replacingOccurrences(of: #"^(?:请|帮我|给我|帮|麻烦)+"#, with: "", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        let lower = stripped.lowercased()

        switch lower {
        case "往下滑", "向下滑", "往下滚", "向下滚", "向下滚动", "往下滚动", "scroll down":
            return .scroll(dy: -420, label: "往下滑")
        case "翻页", "下一页", "往下翻", "向下翻页", "page down":
            return .scroll(dy: -840, label: "翻页")
        case "往上滑", "向上滑", "往上滚", "向上滚", "向上滚动", "往上滚动", "scroll up":
            return .scroll(dy: 420, label: "往上滑")
        case "上一页", "往上翻", "向上翻页", "page up":
            return .scroll(dy: 840, label: "上一页")
        case "刷新", "刷新页面", "refresh", "reload":
            return .shortcut(keyCode: CGKeyCode(kVK_ANSI_R), modifiers: .maskCommand, label: "刷新页面")
        case "复制", "copy":
            return .shortcut(keyCode: CGKeyCode(kVK_ANSI_C), modifiers: .maskCommand, label: "复制")
        case "粘贴", "paste":
            return .shortcut(keyCode: CGKeyCode(kVK_ANSI_V), modifiers: .maskCommand, label: "粘贴")
        case "撤销", "撤回", "undo":
            return .shortcut(keyCode: CGKeyCode(kVK_ANSI_Z), modifiers: .maskCommand, label: "撤销")
        case "关闭标签", "关闭标签页", "关掉标签页", "close tab":
            return .shortcut(keyCode: CGKeyCode(kVK_ANSI_W), modifiers: .maskCommand, label: "关闭标签页")
        case "新建标签", "新建标签页", "new tab":
            return .shortcut(keyCode: CGKeyCode(kVK_ANSI_T), modifiers: .maskCommand, label: "新建标签页")
        case "下一首", "切歌", "下一曲", "next track":
            return .mediaKey(keyType: 19, label: "下一首") // NX_KEYTYPE_NEXT
        case "上一首", "上一曲", "previous track":
            return .mediaKey(keyType: 20, label: "上一首") // NX_KEYTYPE_PREVIOUS
        case "打开浏览器", "open browser":
            return .openBrowser
        default:
            return nil
        }
    }

    @discardableResult
    func execute() -> (ok: Bool, elapsedMs: Int) {
        let start = CFAbsoluteTimeGetCurrent()
        let ok: Bool
        switch self {
        case let .scroll(dy, _):
            let src = CGEventSource(stateID: .hidSystemState)
            if let ev = CGEvent(scrollWheelEvent2Source: src, units: .pixel, wheelCount: 1, wheel1: dy, wheel2: 0, wheel3: 0) {
                ev.setIntegerValueField(.eventSourceUserData, value: 0x534B5944)
                ev.post(tap: .cghidEventTap)
                ok = true
            } else {
                ok = false
            }
        case let .shortcut(keyCode, modifiers, _):
            let src = CGEventSource(stateID: .hidSystemState)
            if let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true),
               let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false) {
                down.flags = modifiers
                up.flags = modifiers
                down.setIntegerValueField(.eventSourceUserData, value: 0x534B5944)
                up.setIntegerValueField(.eventSourceUserData, value: 0x534B5944)
                down.post(tap: .cghidEventTap)
                up.post(tap: .cghidEventTap)
                ok = true
            } else {
                ok = false
            }
        case let .mediaKey(keyType, _):
            ok = Self.postMediaKey(keyType)
        case .openBrowser:
            if let url = URL(string: "https://"),
               let appURL = NSWorkspace.shared.urlForApplication(toOpen: url) {
                let cfg = NSWorkspace.OpenConfiguration()
                cfg.activates = true
                NSWorkspace.shared.openApplication(at: appURL, configuration: cfg, completionHandler: nil)
                ok = true
            } else {
                ok = false
            }
        }
        let elapsedMs = max(1, Int(((CFAbsoluteTimeGetCurrent() - start) * 1000.0).rounded()))
        return (ok, elapsedMs)
    }

    private static func postMediaKey(_ keyType: Int32) -> Bool {
        func post(down: Bool) -> Bool {
            let flags = NSEvent.ModifierFlags(rawValue: down ? 0xA00 : 0xB00)
            let data1 = Int((keyType << 16) | (down ? 0xA00 : 0xB00))
            guard let ev = NSEvent.otherEvent(
                with: .systemDefined,
                location: .zero,
                modifierFlags: flags,
                timestamp: 0,
                windowNumber: 0,
                context: nil,
                subtype: 8,
                data1: data1,
                data2: -1
            )?.cgEvent else {
                return false
            }
            ev.post(tap: .cghidEventTap)
            return true
        }
        return post(down: true) && post(down: false)
    }
}

// MARK: - On-Device Progressive Short Dictation (macOS 26+ SpeechAnalyzer / DictationTranscriber)

#if compiler(>=6.2)
@available(macOS 26.0, *)
final class AppleLocalDictation: @unchecked Sendable {
    private struct WarmCache {
        let localeID: String
        let locale: Locale
        let format: AVAudioFormat
        let timestamp: TimeInterval
    }

    private static let cacheLock = NSLock()
    private static var warmCache: WarmCache?
    private static var prewarmTask: Task<Void, Never>?

    let format: AVAudioFormat
    let localeID: String
    private let module: DictationTranscriber
    private let converter: AVAudioConverter
    private let timescale: CMTimeScale
    private let audio = AsyncThrowingStream<AnalyzerInput, Error>.makeStream(bufferingPolicy: .bufferingOldest(256))
    private let lock = NSLock()
    private var outputFrames: Int64 = 0
    private var finished = false
    private var analyzer: SpeechAnalyzer?
    private var lastSpeculativeFinalize = CMTime.zero
    private var speculativeFinalize: Task<Void, Never>?
    private var commitTask: Task<Void, Never>?
    private var confirmedText = ""
    private var pendingText = ""
    private var utteranceBoundaryRequested = false
    private var emittedAnyFinal = false
    private var activeReport: (@Sendable (String, Bool) -> Void)?

    /// Resolves the user's real speech locale without being skewed by an `.app`
    /// bundle's `CFBundleDevelopmentRegion` when `.lproj` folders are absent.
    static func preferredSpeechLocale() -> Locale {
        if let override = ProcessInfo.processInfo.environment["SKYDIVE_SPEECH_LOCALE"]?
            .trimmingCharacters(in: .whitespacesAndNewlines),
           !override.isEmpty {
            return Locale(identifier: override)
        }
        if let preferred = Locale.preferredLanguages.first, !preferred.isEmpty {
            return Locale(identifier: preferred)
        }
        return Locale.current
    }

    static func prewarm() {
        LocalSpeechContextCatalog.warm()
        let currentID = preferredSpeechLocale().identifier
        let alreadyWarm = cacheLock.withLock {
            if let warmCache, warmCache.localeID == currentID,
               ProcessInfo.processInfo.systemUptime - warmCache.timestamp < 60 {
                return true
            }
            return prewarmTask != nil
        }
        guard !alreadyWarm else { return }
        let task = Task.detached(priority: .userInitiated) {
            defer { cacheLock.withLock { prewarmTask = nil } }
            guard let (locale, format) = await resolveLocaleAndFormat() else { return }
            let warmModule = DictationTranscriber(locale: locale, preset: .progressiveShortDictation)
            let warmAnalyzer = SpeechAnalyzer(
                modules: [warmModule],
                options: .init(priority: .userInitiated, modelRetention: .lingering)
            )
            let terms = LocalSpeechContextCatalog.contextualStrings()
            if !terms.isEmpty {
                let context = AnalysisContext()
                context.contextualStrings[.general] = terms
                try? await warmAnalyzer.setContext(context)
            }
            try? await warmAnalyzer.prepareToAnalyze(in: format)
            await warmAnalyzer.cancelAndFinishNow()
        }
        cacheLock.withLock { prewarmTask = task }
    }

    private static func resolveLocaleAndFormat() async -> (Locale, AVAudioFormat)? {
        let targetLocale = preferredSpeechLocale()
        let currentID = targetLocale.identifier
        if let cached = cacheLock.withLock({ warmCache }),
           cached.localeID == currentID,
           ProcessInfo.processInfo.systemUptime - cached.timestamp < 60 {
            return (cached.locale, cached.format)
        }
        let installed = await DictationTranscriber.installedLocales
        var resolvedLocale = await DictationTranscriber.supportedLocale(equivalentTo: targetLocale)
        if resolvedLocale == nil || !installed.contains(where: { $0.identifier == resolvedLocale!.identifier }) {
            // Fallback: try other preferred languages in order before giving up
            for lang in Locale.preferredLanguages {
                if let cand = await DictationTranscriber.supportedLocale(equivalentTo: Locale(identifier: lang)),
                   installed.contains(where: { $0.identifier == cand.identifier }) {
                    resolvedLocale = cand
                    break
                }
            }
        }
        guard let locale = resolvedLocale,
              installed.contains(where: { $0.identifier == locale.identifier }) else {
            return nil
        }
        let probe = DictationTranscriber(locale: locale, preset: .progressiveShortDictation)
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [probe]) else {
            return nil
        }
        cacheLock.withLock {
            warmCache = WarmCache(
                localeID: currentID,
                locale: locale,
                format: format,
                timestamp: ProcessInfo.processInfo.systemUptime
            )
        }
        return (locale, format)
    }

    static func installed(for input: AVAudioFormat) async -> AppleLocalDictation? {
        LocalSpeechContextCatalog.warm()
        guard let (locale, format) = await resolveLocaleAndFormat() else { return nil }
        let module = DictationTranscriber(locale: locale, preset: .progressiveShortDictation)
        guard let converter = AVAudioConverter(from: input, to: format) else { return nil }
        if input.channelCount > 1,
           format.channelCount == 1,
           input.channelLayout?.layoutTag == (kAudioChannelLayoutTag_DiscreteInOrder | UInt32(input.channelCount)) {
            converter.channelMap = [0]
        }
        return AppleLocalDictation(module: module, localeID: locale.identifier, format: format, converter: converter)
    }

    private init(
        module: DictationTranscriber,
        localeID: String,
        format: AVAudioFormat,
        converter: AVAudioConverter
    ) {
        self.module = module
        self.localeID = localeID
        self.format = format
        self.converter = converter
        self.timescale = CMTimeScale(max(1, Int32(format.sampleRate.rounded())))
    }

    func append(_ input: AVAudioPCMBuffer) {
        lock.lock()
        defer { lock.unlock() }
        guard !finished else { return }
        let frames = ceil(Double(input.frameLength) * format.sampleRate / input.format.sampleRate)
        guard let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames) + 64) else {
            finished = true
            audio.continuation.finish(throwing: CocoaError(.fileReadUnknown))
            return
        }
        var supplied = false
        var error: NSError?
        converter.convert(to: output, error: &error) { _, state in
            if supplied { state.pointee = .noDataNow; return nil }
            supplied = true
            state.pointee = .haveData
            return input
        }
        if let error {
            finished = true
            audio.continuation.finish(throwing: error)
            return
        }
        guard output.frameLength > 0 else { return }
        let startTime = CMTime(value: outputFrames, timescale: timescale)
        outputFrames += Int64(output.frameLength)
        if case .dropped = audio.continuation.yield(AnalyzerInput(buffer: output, bufferStartTime: startTime)) {
            finished = true
            audio.continuation.finish(throwing: CocoaError(.fileReadTooLarge))
        }
    }

    func prepare(quietDuration: TimeInterval = 0.18) {
        let target: (SpeechAnalyzer, CMTime)? = lock.withLock {
            guard !finished, let analyzer, outputFrames > 0 else { return nil }
            let end = CMTime(value: outputFrames, timescale: timescale)
            let quiet = CMTime(seconds: max(0, quietDuration), preferredTimescale: timescale)
            let voiced = CMTimeMaximum(.zero, CMTimeSubtract(end, quiet))
            guard CMTimeCompare(voiced, lastSpeculativeFinalize) > 0 else { return nil }
            lastSpeculativeFinalize = voiced
            return (analyzer, voiced)
        }
        guard let (targetAnalyzer, targetTime) = target else { return }
        let task = Task {
            _ = try? await targetAnalyzer.finalize(through: targetTime)
        }
        lock.withLock { speculativeFinalize = task }
    }

    /// Commits the current utterance via `finalize(through:)` while keeping
    /// the SpeechAnalyzer and audio stream alive for zero-gap full-duplex listening.
    func commitUtterance(quietDuration: TimeInterval = 0) {
        let target: (SpeechAnalyzer, CMTime, (@Sendable (String, Bool) -> Void)?)? = lock.withLock {
            guard !finished, let analyzer, outputFrames > 0 else { return nil }
            let end = CMTime(value: outputFrames, timescale: timescale)
            let quiet = CMTime(seconds: max(0, min(quietDuration, 0.2)), preferredTimescale: timescale)
            let voiced = CMTimeMaximum(.zero, CMTimeSubtract(end, quiet))
            let targetTime = CMTimeCompare(voiced, lastSpeculativeFinalize) > 0 ? voiced : end
            lastSpeculativeFinalize = CMTimeMaximum(lastSpeculativeFinalize, targetTime)
            utteranceBoundaryRequested = true
            return (analyzer, targetTime, activeReport)
        }
        guard let (targetAnalyzer, targetTime, report) = target else { return }
        let task = Task { [weak self] in
            _ = try? await targetAnalyzer.finalize(through: targetTime)
            try? await Task.sleep(nanoseconds: 25_000_000)
            guard let self, !Task.isCancelled else { return }
            let flushed: String? = self.lock.withLock {
                guard self.utteranceBoundaryRequested else { return nil }
                self.utteranceBoundaryRequested = false
                let combined = self.confirmedText + self.pendingText
                self.confirmedText = ""
                self.pendingText = ""
                let trimmed = combined.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !trimmed.isEmpty else { return nil }
                self.emittedAnyFinal = true
                return combined
            }
            if let flushed, let report {
                report(flushed, true)
            }
        }
        lock.withLock {
            commitTask?.cancel()
            commitTask = task
        }
    }

    func finish() {
        lock.lock()
        defer { lock.unlock() }
        guard !finished else { return }
        finished = true
        commitTask?.cancel()
        commitTask = nil
        speculativeFinalize?.cancel()
        speculativeFinalize = nil
        audio.continuation.finish()
    }

    func run(report: @escaping @Sendable (String, Bool) -> Void) async throws {
        let analyzer = SpeechAnalyzer(
            modules: [module],
            options: .init(priority: .userInitiated, modelRetention: .lingering)
        )
        try await withTaskCancellationHandler {
            do {
                let terms = LocalSpeechContextCatalog.contextualStrings()
                if !terms.isEmpty {
                    let context = AnalysisContext()
                    context.contextualStrings[.general] = terms
                    try? await analyzer.setContext(context)
                }
                try await analyzer.prepareToAnalyze(in: format)
                try Task.checkCancellation()
                lock.withLock {
                    if !finished {
                        self.analyzer = analyzer
                        self.activeReport = report
                    }
                }
                async let input: Void = feed(analyzer)
                for try await result in module.results {
                    try Task.checkCancellation()
                    let fragment = String(result.text.characters)
                    let emitted: (text: String, final: Bool) = lock.withLock {
                        pendingText = fragment
                        if result.isFinal {
                            confirmedText += pendingText
                            pendingText = ""
                            if utteranceBoundaryRequested {
                                let trimmed = confirmedText.trimmingCharacters(in: .whitespacesAndNewlines)
                                if !trimmed.isEmpty {
                                    utteranceBoundaryRequested = false
                                    emittedAnyFinal = true
                                    let utterance = confirmedText
                                    confirmedText = ""
                                    return (utterance, true)
                                }
                            }
                            return (confirmedText, false)
                        }
                        return (confirmedText + pendingText, false)
                    }
                    report(emitted.text, emitted.final)
                }
                try await input
                let tail: String? = lock.withLock {
                    let combined = (confirmedText + pendingText).trimmingCharacters(in: .whitespacesAndNewlines)
                    confirmedText = ""
                    pendingText = ""
                    activeReport = nil
                    return combined.isEmpty ? nil : combined
                }
                if let tail {
                    report(tail, true)
                }
            } catch {
                lock.withLock {
                    self.analyzer = nil
                    self.activeReport = nil
                    self.speculativeFinalize?.cancel()
                    self.speculativeFinalize = nil
                    self.commitTask?.cancel()
                    self.commitTask = nil
                }
                finish()
                await analyzer.cancelAndFinishNow()
                throw error
            }
        } onCancel: {
            self.lock.withLock {
                self.analyzer = nil
                self.activeReport = nil
                self.speculativeFinalize?.cancel()
                self.speculativeFinalize = nil
                self.commitTask?.cancel()
                self.commitTask = nil
            }
            self.finish()
            Task { await analyzer.cancelAndFinishNow() }
        }
    }

    private func feed(_ analyzer: SpeechAnalyzer) async throws {
        do {
            _ = try await analyzer.analyzeSequence(audio.stream)
            try Task.checkCancellation()
            try await analyzer.finalizeAndFinishThroughEndOfInput()
        } catch {
            await analyzer.cancelAndFinishNow()
            throw error
        }
    }
}
#endif

// MARK: - Unified Local Full-Duplex Speech Manager (macOS 26 DictationTranscriber + SFSpeechRecognizer fallback)

final class LocalFullDuplexAsrManager: @unchecked Sendable {
    var onTranscript: ((String, Bool) -> Void)?
    var onStatusChange: ((String) -> Void)?
    var onVADLevel: ((Double, Bool) -> Void)?
    var onInstantCommand: ((String, String, Int) -> Void)?

    private let lock = NSLock()
    private var endpoint = LocalSpeechEndpoint()
    private var activeTranscript = ""
    private var activeRunTask: Task<Void, Never>?
    private var isActive = false
    private var activeBackendName = "macOS 端侧听写"
    private var lastInstantText = ""
    private var lastInstantTs: TimeInterval = 0
    private var lastCommittedText = ""
    private var lastCommittedTs: TimeInterval = 0
    var suppressInstantCommands: () -> Bool = { false }

    // Fallback SFSpeechRecognizer state
    private var sfRecognizer: SFSpeechRecognizer?
    private var sfRequest: SFSpeechAudioBufferRecognitionRequest?
    private var sfTask: SFSpeechRecognitionTask?
    private var sfGeneration: Int = 0

    // macOS 26+ progressive short dictation
    private var appleDictationBox: AnyObject?

    static func requestSpeechAuthorization() async -> Bool {
        let status = SFSpeechRecognizer.authorizationStatus()
        if status == .authorized { return true }
        return await withCheckedContinuation { cont in
            SFSpeechRecognizer.requestAuthorization { auth in
                cont.resume(returning: auth == .authorized)
            }
        }
    }

    func start(inputFormat: AVAudioFormat, deviceName: String) {
        stop()
        lock.lock()
        isActive = true
        endpoint = LocalSpeechEndpoint()
        activeTranscript = ""
        sfGeneration += 1
        let gen = sfGeneration
        lock.unlock()

        onStatusChange?("正在启动本机全双工语音 (\(deviceName))...")

        let task = Task.detached(priority: .userInitiated) { [weak self] in
            guard let self else { return }
            #if compiler(>=6.2)
            if #available(macOS 26.0, *) {
                AppleLocalDictation.prewarm()
                if let dictation = await AppleLocalDictation.installed(for: inputFormat) {
                    let stillActive: Bool = self.lock.withLock {
                        guard self.isActive && self.sfGeneration == gen else { return false }
                        self.appleDictationBox = dictation
                        self.activeBackendName = "Apple 端侧听写 (\(dictation.localeID))"
                        return true
                    }
                    guard stillActive else {
                        dictation.finish()
                        return
                    }
                    self.onStatusChange?("本机全双工已就绪 · \(deviceName) [\(dictation.localeID)]")
                    do {
                        try await dictation.run { [weak self] text, isFinal in
                            self?.handleRecognizedText(text, isFinal: isFinal)
                        }
                    } catch {
                        let shouldNotify: Bool = self.lock.withLock { self.isActive && self.sfGeneration == gen }
                        if shouldNotify {
                            fputs("[LocalDuplex] AppleLocalDictation error: \(error.localizedDescription); falling back to SFSpeechRecognizer\n", stderr)
                            self.startSFSpeechFallback(deviceName: deviceName, generation: gen)
                        }
                    }
                    return
                }
            }
            #endif
            self.startSFSpeechFallback(deviceName: deviceName, generation: gen)
        }
        lock.withLock { activeRunTask = task }
    }

    private func startSFSpeechFallback(deviceName: String, generation: Int) {
        let preferredLocale: Locale = {
            if let override = ProcessInfo.processInfo.environment["SKYDIVE_SPEECH_LOCALE"]?
                .trimmingCharacters(in: .whitespacesAndNewlines),
               !override.isEmpty {
                return Locale(identifier: override)
            }
            if let lang = Locale.preferredLanguages.first, !lang.isEmpty {
                return Locale(identifier: lang)
            }
            return Locale.current
        }()
        let recognizer = SFSpeechRecognizer(locale: preferredLocale)
            ?? SFSpeechRecognizer(locale: Locale(identifier: "zh-CN"))
            ?? SFSpeechRecognizer(locale: Locale.current)
        guard let recognizer, recognizer.isAvailable else {
            onStatusChange?("本机语音识别不可用（请检查系统语音识别权限与语言包）")
            return
        }
        let req = SFSpeechAudioBufferRecognitionRequest()
        req.shouldReportPartialResults = true
        if recognizer.supportsOnDeviceRecognition {
            req.requiresOnDeviceRecognition = true
        }
        let terms = LocalSpeechContextCatalog.contextualStrings()
        if !terms.isEmpty {
            req.contextualStrings = Array(terms.prefix(100))
        }

        lock.lock()
        guard isActive && sfGeneration == generation else {
            lock.unlock()
            return
        }
        sfRecognizer = recognizer
        sfRequest = req
        activeBackendName = recognizer.supportsOnDeviceRecognition ? "SFSpeech 端侧" : "SFSpeech"
        lock.unlock()

        onStatusChange?("本机全双工已就绪 · \(deviceName) [\(activeBackendName)]")

        let recTask = recognizer.recognitionTask(with: req) { [weak self] result, error in
            guard let self else { return }
            let active: Bool = self.lock.withLock { self.isActive && self.sfGeneration == generation }
            guard active else { return }
            if let result {
                let text = result.bestTranscription.formattedString
                self.handleRecognizedText(text, isFinal: result.isFinal)
                if result.isFinal {
                    // Restart seamlessly for continuous full-duplex listening
                    DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + 0.05) { [weak self] in
                        guard let self else { return }
                        let still: Bool = self.lock.withLock { self.isActive && self.sfGeneration == generation }
                        if still {
                            self.restartSFSpeechUtterance(deviceName: deviceName, generation: generation)
                        }
                    }
                }
            } else if error != nil {
                DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + 0.15) { [weak self] in
                    guard let self else { return }
                    let still: Bool = self.lock.withLock { self.isActive && self.sfGeneration == generation }
                    if still {
                        self.restartSFSpeechUtterance(deviceName: deviceName, generation: generation)
                    }
                }
            }
        }
        lock.withLock { sfTask = recTask }
    }

    private func restartSFSpeechUtterance(deviceName: String, generation: Int) {
        lock.lock()
        guard isActive && sfGeneration == generation else {
            lock.unlock()
            return
        }
        sfRequest?.endAudio()
        sfTask?.cancel()
        sfRequest = nil
        sfTask = nil
        activeTranscript = ""
        endpoint.resetUtterance()
        lock.unlock()
        startSFSpeechFallback(deviceName: deviceName, generation: generation)
    }

    func appendAudioBuffer(_ buffer: AVAudioPCMBuffer) {
        // Feed active speech recognizer
        let (active, appleBox, sfReq, transcriptSnapshot): (Bool, AnyObject?, SFSpeechAudioBufferRecognitionRequest?, String) = lock.withLock {
            (isActive, appleDictationBox, sfRequest, activeTranscript)
        }
        guard active else { return }

        #if compiler(>=6.2)
        if #available(macOS 26.0, *), let dictation = appleBox as? AppleLocalDictation {
            dictation.append(buffer)
        } else if let sfReq {
            sfReq.append(buffer)
        }
        #else
        if let sfReq {
            sfReq.append(buffer)
        }
        #endif

        // Run ~20ms adaptive endpointing & HUD VAD feedback
        let slices = LocalSpeechEndpoint.slices(buffer)
        guard !slices.isEmpty else { return }
        var maxNormLevel: Float = 0
        var inSpeechNow = false
        var endpointEvent: LocalSpeechEndpoint.Event?

        lock.lock()
        for slice in slices {
            let norm = LocalSpeechEndpoint.normalizedLevel(slice.level)
            if norm > maxNormLevel { maxNormLevel = norm }
            if slice.level >= endpoint.quietLimit * 2.5 {
                inSpeechNow = true
            }
            if let ev = endpoint.observe(
                level: slice.level,
                duration: slice.duration,
                hasTranscript: !transcriptSnapshot.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                transcript: transcriptSnapshot
            ) {
                endpointEvent = ev
            }
        }
        let quietDur = endpoint.quiet
        lock.unlock()

        onVADLevel?(Double(maxNormLevel), inSpeechNow)

        if let ev = endpointEvent {
            switch ev {
            case .prepare:
                prepareFinalize(quietDuration: quietDur)
            case .finish:
                commitUtterance(quietDuration: quietDur)
            case .clause, .resumed:
                break
            }
        }
    }

    private func handleRecognizedText(_ rawText: String, isFinal: Bool) {
        let trimmed = rawText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let now = CFAbsoluteTimeGetCurrent()

        // Dedup rapid duplicate final emissions
        if isFinal {
            let isDup: Bool = lock.withLock {
                if trimmed == lastCommittedText && (now - lastCommittedTs) < 0.8 {
                    return true
                }
                lastCommittedText = trimmed
                lastCommittedTs = now
                activeTranscript = ""
                endpoint.resetUtterance()
                return false
            }
            if isDup { return }
        } else {
            lock.withLock { activeTranscript = trimmed }
        }

        // Sub-200ms LocalInstantCommand fast-path (strict allowPartialExecution gating)
        if !suppressInstantCommands(), let cmd = LocalInstantCommand.parse(trimmed) {
            if isFinal || cmd.allowPartialExecution {
                let alreadyFired: Bool = lock.withLock {
                    if trimmed == lastInstantText && (now - lastInstantTs) < 1.2 {
                        return true
                    }
                    lastInstantText = trimmed
                    lastInstantTs = now
                    return false
                }
                if !alreadyFired {
                    let res = cmd.execute()
                    if res.ok {
                        onInstantCommand?(trimmed, cmd.label, res.elapsedMs)
                        return
                    }
                } else {
                    return
                }
            }
        }

        onTranscript?(trimmed, isFinal)
    }

    func prepareFinalize(quietDuration: TimeInterval = 0.18) {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            let box: AnyObject? = lock.withLock { appleDictationBox }
            if let dictation = box as? AppleLocalDictation {
                dictation.prepare(quietDuration: quietDuration)
            }
        }
        #endif
    }

    func commitUtterance(quietDuration: TimeInterval = 0) {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            let box: AnyObject? = lock.withLock { appleDictationBox }
            if let dictation = box as? AppleLocalDictation {
                dictation.commitUtterance(quietDuration: quietDuration)
                return
            }
        }
        #endif
        let pending: String? = lock.withLock {
            let t = activeTranscript.trimmingCharacters(in: .whitespacesAndNewlines)
            sfRequest?.endAudio()
            return t.isEmpty ? nil : t
        }
        if let pending {
            handleRecognizedText(pending, isFinal: true)
        }
    }

    func stop() {
        lock.lock()
        isActive = false
        sfGeneration += 1
        let task = activeRunTask
        activeRunTask = nil
        let appleBox = appleDictationBox
        appleDictationBox = nil
        sfRequest?.endAudio()
        sfTask?.cancel()
        sfRequest = nil
        sfTask = nil
        sfRecognizer = nil
        activeTranscript = ""
        endpoint.resetUtterance()
        lock.unlock()

        task?.cancel()
        #if compiler(>=6.2)
        if #available(macOS 26.0, *), let dictation = appleBox as? AppleLocalDictation {
            dictation.finish()
        }
        #endif
    }

    // MARK: - Deterministic Self-Test (adapted from BestWay endpoint & instant-command tests)

    static func verifyLocalDuplexStack() -> Bool {
        // 1. Endpoint classification: complete vs incomplete vs dangling verb
        guard LocalSpeechEndpoint.classify("打开网易云音乐", stableDuration: 0.2) == .complete else { return false }
        guard LocalSpeechEndpoint.classify("帮我打开", stableDuration: 0.2) == .incomplete else { return false }
        guard LocalSpeechEndpoint.classify("打开B站然后", stableDuration: 0.2) == .incomplete else { return false }
        guard LocalSpeechEndpoint.classify("停止", stableDuration: 0.2) == .complete else { return false }

        // 2. Endpoint silence cutoff & steady-noise escape
        var ep = LocalSpeechEndpoint()
        // Speech burst (200ms)
        for _ in 0..<10 {
            _ = ep.observe(level: 0.08, duration: 0.02, hasTranscript: true, transcript: "往下滑")
        }
        // Quiet frames until finish (~280ms for complete regime)
        var gotPrepare = false
        var gotFinish = false
        for _ in 0..<25 {
            if let ev = ep.observe(level: 0.0005, duration: 0.02, hasTranscript: true, transcript: "往下滑") {
                if ev == .prepare { gotPrepare = true }
                if ev == .finish { gotFinish = true; break }
            }
        }
        guard gotPrepare && gotFinish else { return false }

        // 3. LocalInstantCommand parsing & allowPartialExecution gating
        guard let scrollCmd = LocalInstantCommand.parse("往下滑"), scrollCmd.allowPartialExecution else { return false }
        guard LocalInstantCommand.parse("在B站搜索凡人修仙传") == nil else { return false }
        guard VoiceEngineMode.parse("local") == .localDuplex else { return false }
        guard VoiceEngineMode.parse("vokie") == .vokie else { return false }
        return true
    }
}
