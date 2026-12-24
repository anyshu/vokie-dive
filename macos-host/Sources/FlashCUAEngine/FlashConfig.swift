import Foundation

public struct FlashCUARuntimeConfig: Equatable, Sendable {
    public var relay: String
    public var key: String
    public var width: Int
    public var height: Int
    public var tickMs: Double
    public var keepPointer: Bool
    public var overlayEnabled: Bool
    public var dryRun: Bool
    public var exactOnly: Bool
    public var promptFile: String
    public var profileName: String
    public var mode: String

    public init(
        relay: String = "",
        key: String = "",
        width: Int = 1280,
        height: Int = 736,
        tickMs: Double = 100.0,
        keepPointer: Bool = true,
        overlayEnabled: Bool = true,
        dryRun: Bool = false,
        exactOnly: Bool = false,
        promptFile: String = "",
        profileName: String = "",
        mode: String = "native_quic"
    ) {
        self.relay = relay
        self.key = key
        self.width = width
        self.height = height
        self.tickMs = tickMs
        self.keepPointer = keepPointer
        self.overlayEnabled = overlayEnabled
        self.dryRun = dryRun
        self.exactOnly = exactOnly
        self.promptFile = promptFile
        self.profileName = profileName
        self.mode = mode
    }

    public static func parseSize(_ raw: String) -> (Int, Int) {
        let parts = raw
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
            .split(separator: "x")
            .compactMap { Int($0) }
        guard parts.count == 2,
              parts.allSatisfy({ (32...65504).contains($0) && $0 % 32 == 0 }) else {
            return (1280, 736)
        }
        return (parts[0], parts[1])
    }

    public static func fromDictionary(_ dict: [String: Any], fallback: FlashCUARuntimeConfig = FlashCUARuntimeConfig.loadFallbackEndpointJSON()) -> FlashCUARuntimeConfig {
        var cfg = fallback
        if let relay = dict["relay"] as? String {
            cfg.relay = relay.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if let key = dict["key"] as? String {
            cfg.key = key
        }
        if let sizeStr = dict["size"] as? String, !sizeStr.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let (w, h) = parseSize(sizeStr)
            cfg.width = w
            cfg.height = h
        } else {
            if let w = (dict["width"] as? NSNumber)?.intValue, (32...65504).contains(w), w % 32 == 0 {
                cfg.width = w
            }
            if let h = (dict["height"] as? NSNumber)?.intValue, (32...65504).contains(h), h % 32 == 0 {
                cfg.height = h
            }
        }
        if let tick = (dict["tick_ms"] as? NSNumber)?.doubleValue, tick >= 16, tick <= 2000 {
            cfg.tickMs = tick
        }
        if let keep = dict["keep_pointer"] as? Bool {
            cfg.keepPointer = keep
        }
        if let overlay = dict["overlay"] as? Bool {
            cfg.overlayEnabled = overlay
        }
        if let dry = dict["dry_run"] as? Bool {
            cfg.dryRun = dry
        }
        if let exact = dict["exact_only"] as? Bool {
            cfg.exactOnly = exact
        }
        if let pf = dict["prompt_file"] as? String {
            cfg.promptFile = pf.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if let pn = dict["profile_name"] as? String {
            cfg.profileName = pn.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        if let m = dict["mode"] as? String, !m.isEmpty {
            cfg.mode = m
        }
        return cfg
    }

    /// Read-only fallback from ~/live/endpoint.json and FLASHCUA_* env vars.
    public static func loadFallbackEndpointJSON() -> FlashCUARuntimeConfig {
        let env = ProcessInfo.processInfo.environment
        var cfg = FlashCUARuntimeConfig()

        let epURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("live/endpoint.json")
        if let data = try? Data(contentsOf: epURL),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            if let relay = obj["relay"] as? String {
                cfg.relay = relay.trimmingCharacters(in: .whitespacesAndNewlines)
            }
            if let key = obj["key"] as? String {
                cfg.key = key
            }
        }

        if let envRelay = env["FLASHCUA_RELAY"]?.trimmingCharacters(in: .whitespacesAndNewlines), !envRelay.isEmpty {
            cfg.relay = envRelay
        }
        if let envKey = env["FLASHCUA_KEY"], !envKey.isEmpty {
            cfg.key = envKey
        }
        if let envSize = env["FLASHCUA_SIZE"], !envSize.isEmpty {
            let (w, h) = parseSize(envSize)
            cfg.width = w
            cfg.height = h
        }
        if let envTick = env["FLASHCUA_TICK_MS"].flatMap(Double.init), envTick >= 16, envTick <= 2000 {
            cfg.tickMs = envTick
        }
        if let envKeep = env["FLASHCUA_KEEP_POINTER"] {
            cfg.keepPointer = envKeep != "0"
        }
        if let envOverlay = env["FLASHCUA_OVERLAY"] {
            cfg.overlayEnabled = envOverlay != "0"
        }
        if let envExact = env["FLASHCUA_EXACT_ONLY"] {
            cfg.exactOnly = envExact == "1"
        }
        if let envPrompt = env["FLASHCUA_PROMPT_FILE"]?.trimmingCharacters(in: .whitespacesAndNewlines), !envPrompt.isEmpty {
            cfg.promptFile = envPrompt
        }
        return cfg
    }
}
