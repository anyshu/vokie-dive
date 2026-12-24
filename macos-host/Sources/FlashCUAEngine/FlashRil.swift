import Foundation

/// A piece of a FlashCUA RIL action that can be carried out immediately.
public enum FlashRilStep: Equatable, Sendable {
    case event(String, [String], [String])   // name, arguments, keys held during it
    case text(String)                        // typed text, as it arrives
    case bad(String)
}

/// Streaming RIL parser (ported from FlashCUA/live/mac/Sources/Live/Ril.swift).
/// Emits every event as soon as it is delimited by `>` or `»`, and typed text as it arrives.
public struct FlashRilReader: Sendable {
    private enum At: Sendable { case outside, name, args, quoted, typed, after, broken }
    private var at = At.outside
    private var name = ""
    private var args: [String] = []
    private var word = ""
    private var keys: [String] = []
    private var inKeys = false
    private var escape = ""
    private var out: [FlashRilStep] = []
    private var run = ""

    public init() {}

    public mutating func feed(_ s: Substring) -> [FlashRilStep] {
        out = []
        for c in s { take(c) }
        if !run.isEmpty {
            out.append(.text(run))
            run = ""
        }
        return out
    }

    /// Parse terminal ending (`done!"..."`, `fail!"..."`, `answer!"..."`) from a complete RIL string.
    public static func parseEnding(_ ril: String) -> (summary: String, failed: Bool)? {
        var r = FlashRilReader()
        var last: FlashRilStep?
        for x in r.feed(Substring(ril)) {
            last = x
        }
        guard case .event(let n, let a, _)? = last, ["done", "fail", "answer"].contains(n) else {
            return nil
        }
        let t = (a.first ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let summary = t.isEmpty ? (n == "fail" ? "Could not do it" : "Done") : t
        return (summary, n == "fail")
    }

    private mutating func endWord() {
        let w = word.trimmingCharacters(in: .whitespaces)
        word = ""
        if !w.isEmpty {
            if inKeys { keys.append(w) } else { args.append(w) }
        }
    }

    private mutating func endEvent() {
        endWord()
        let n = name.trimmingCharacters(in: .whitespacesAndNewlines)
        if at != .after && !n.isEmpty {
            out.append(.event(n, args, keys))
        }
        name = ""
        args = []
        keys = []
        inKeys = false
    }

    private mutating func inString(_ c: Character) -> (String?, Bool) {
        if escape.isEmpty {
            if c == "\\" { escape = "\\"; return (nil, false) }
            return c == "\"" ? (nil, true) : (String(c), false)
        }
        escape.append(c)
        if escape.count == 2 {
            switch c {
            case "n": escape = ""; return ("\n", false)
            case "t": escape = ""; return ("\t", false)
            case "r": escape = ""; return ("\r", false)
            case "u": return (nil, false)
            default: escape = ""; return (String(c), false)
            }
        }
        if escape.count == 6 {
            let v = UInt32(escape.dropFirst(2), radix: 16)
            escape = ""
            return (v.flatMap(Unicode.Scalar.init).map { String(Character($0)) } ?? "", false)
        }
        return (nil, false)
    }

    private mutating func take(_ c: Character) {
        switch at {
        case .outside:
            if c == "«" { at = .name }
        case .name:
            if c == "!" {
                at = .args
                name = name.trimmingCharacters(in: .whitespacesAndNewlines)
            } else if c == "»" {
                if !name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    out.append(.bad(name))
                }
                name = ""
                at = .outside
            } else if c.isLetter || c == "_" || c.isWhitespace {
                name.append(c)
            } else {
                fail(c)
            }
        case .args:
            if c == "\"" {
                if name == "type" { at = .typed } else { at = .quoted; word = "" }
            } else if c == "," {
                endWord()
            } else if c == "(" {
                endWord(); inKeys = true
            } else if c == ")" {
                endWord(); inKeys = false
            } else if c == ">" {
                endEvent(); at = .name
            } else if c == "»" {
                endEvent(); at = .outside
            } else {
                word.append(c)
            }
        case .quoted:
            let (s, done) = inString(c)
            if let s { word += s }
            if done {
                if inKeys { keys.append(word) } else { args.append(word) }
                word = ""
                at = .args
            }
        case .typed:
            let (s, done) = inString(c)
            if let s { run += s }
            if done {
                if !run.isEmpty { out.append(.text(run)); run = "" }
                at = .after
            }
        case .after:
            if c == ">" {
                endEvent(); at = .name
            } else if c == "»" {
                endEvent(); at = .outside
            } else if !c.isWhitespace {
                fail(c)
            }
        case .broken:
            if c == "»" { at = .outside }
        }
    }

    private mutating func fail(_ c: Character) {
        out.append(.bad("\(name)\(c)"))
        name = ""
        args = []
        keys = []
        word = ""
        inKeys = false
        at = c == "»" ? .outside : .broken
    }
}
