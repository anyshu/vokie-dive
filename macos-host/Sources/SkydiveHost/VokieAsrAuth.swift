import Foundation

// MARK: - Vokie Gateway Defaults & Environment / Desktop Session Discovery

enum VokieGatewayDefaults {
    static let baseUrl = ""
    static let realtimeAsrWebSocketUrl = ""
    static let realtimeQuicUrl = ""
    static let realtimeCredentialsPath = "/v1/realtime/credentials"
    static let oauthTokenPath = "/oauth/token"
    static let oauthClientId = "7db2868f26f04ba3b26feeb22d5f858d"
    static let oauthScope = "openid profile email"
    static let defaultStreamingModel = "vokie-streaming-asr"
    static let defaultFallbackModel = "vokie-asr"
    static let defaultHotwordLimit = 30
    static let quicConnectTimeoutMs = VokieQuicConstants.connectTimeoutMs
}

/// Codable schema matching Vokie desktop's `<userData>/.oauth-session.json` (`StoredAuth`).
struct VokieStoredAuth: Codable, Sendable, Equatable {
    var accessToken: String
    var refreshToken: String
    var tokenType: String
    var scope: String
    var expiresAt: Date
    var userEmail: String?
    var userName: String?
    var userUid: String?
    var userAccountId: String?
    var expiresIn: TimeInterval?

    static let defaultRefreshSkewSeconds: TimeInterval = 60

    func refreshSkewSeconds(maxSkew: TimeInterval = Self.defaultRefreshSkewSeconds) -> TimeInterval {
        guard let expiresIn, expiresIn.isFinite, expiresIn > 0 else { return maxSkew }
        return min(maxSkew, max(5, expiresIn * 0.2))
    }

    func isValid(now: Date = Date()) -> Bool {
        expiresAt.timeIntervalSince(now) > refreshSkewSeconds()
    }
}

/// Codable schema matching Vokie desktop's `<userData>/client-config-cache.json`.
private struct VokieClientConfigCacheRecord: Codable {
    var accountKey: String
    var configId: String
    var configVersion: String
    var updatedAt: String
    var resolvedAt: String
    var contentJSON: Data
}

struct VokieAsrResolvedConfig: Sendable, Equatable {
    var quicURL: String
    var wssURL: String
    var signalingBaseURL: String
    var oauthBaseURL: String
    var model: String
    var language: String?
    var hotwordLimit: Int
    var transportPolicy: VokieRealtimeTransportPolicy
    var audioFormat: VokieAudioTransportFormat
    var quicConnectTimeoutSec: TimeInterval
    var authSourceDescription: String
    var directRealtimeToken: String?
    var directOAuthToken: String?
    var discoveredSessionFile: URL?
}

enum VokieAsrAuthError: Error, LocalizedError, Equatable {
    case loginRequired
    case credentialExchangeFailed(String)
    case oauthRefreshFailed(Int)

    var errorDescription: String? {
        switch self {
        case .loginRequired:
            return "未检测到 Vokie 登录态（请先登录 Vokie 客户端或在 .env 配置 VOKIE_ASR_TOKEN）"
        case .credentialExchangeFailed(let detail):
            return detail.isEmpty ? "获取 Vokie 实时语音凭证失败" : "获取 Vokie 实时语音凭证失败: \(detail)"
        case .oauthRefreshFailed(let status):
            return "刷新 Vokie 登录会话失败 (HTTP \(status))"
        }
    }
}

enum VokieAsrConfigResolver {
    /// Merges process environment with workspace `.env` (if `SkydiveHost` was launched directly).
    static func effectiveEnvironment(
        processEnv: [String: String] = ProcessInfo.processInfo.environment
    ) -> [String: String] {
        var merged = loadDotEnvFallback()
        for (k, v) in processEnv {
            merged[k] = v
        }
        return merged
    }

    private static func loadDotEnvFallback() -> [String: String] {
        var candidates: [URL] = []
        let cwd = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
        candidates.append(cwd.appendingPathComponent(".env"))
        candidates.append(cwd.deletingLastPathComponent().appendingPathComponent(".env"))
        let execURL = URL(fileURLWithPath: CommandLine.arguments.first ?? "").resolvingSymlinksInPath()
        // .../vokie-dive/macos-host/.build/release/SkydiveHost -> .../vokie-dive/.env
        let rootCandidate = execURL
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appendingPathComponent(".env")
        candidates.append(rootCandidate)

        for fileURL in candidates {
            guard let content = try? String(contentsOf: fileURL, encoding: .utf8) else { continue }
            var out: [String: String] = [:]
            for rawLine in content.split(whereSeparator: \.isNewline) {
                var line = rawLine.trimmingCharacters(in: .whitespaces)
                if line.isEmpty || line.hasPrefix("#") { continue }
                if line.hasPrefix("export ") {
                    line = String(line.dropFirst("export ".count)).trimmingCharacters(in: .whitespaces)
                }
                guard let eqIdx = line.firstIndex(of: "=") else { continue }
                let key = line[..<eqIdx].trimmingCharacters(in: .whitespaces)
                var val = line[line.index(after: eqIdx)...].trimmingCharacters(in: .whitespaces)
                if val.count >= 2,
                   (val.hasPrefix("\"") && val.hasSuffix("\"")) || (val.hasPrefix("'") && val.hasSuffix("'")) {
                    val = String(val.dropFirst().dropLast())
                } else if let hashRange = val.range(of: " #") {
                    val = val[..<hashRange.lowerBound].trimmingCharacters(in: .whitespaces)
                }
                if !key.isEmpty {
                    out[key] = val
                }
            }
            if !out.isEmpty { return out }
        }
        return [:]
    }

    static func candidateVokieDataDirectories(env: [String: String]) -> [URL] {
        var dirs: [URL] = []
        if let explicit = nonEmpty(env["VOKIE_USER_DATA_DIR"]) {
            dirs.append(URL(fileURLWithPath: (explicit as NSString).expandingTildeInPath, isDirectory: true))
        }
        let appSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support", isDirectory: true)
        if let overrideName = nonEmpty(env["VOKIE_DATA_DIR_NAME"]) {
            dirs.append(appSupport.appendingPathComponent(overrideName, isDirectory: true))
        }
        for name in ["vokie", "vokie-dev", "com.vokie.native"] {
            let candidate = appSupport.appendingPathComponent(name, isDirectory: true)
            if !dirs.contains(candidate) {
                dirs.append(candidate)
            }
        }
        return dirs
    }

    static func loadStoredAuth(from sessionFileURL: URL) -> VokieStoredAuth? {
        guard let data = try? Data(contentsOf: sessionFileURL), !data.isEmpty,
              let auth = try? JSONDecoder().decode(VokieStoredAuth.self, from: data),
              !auth.accessToken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return nil
        }
        return auth
    }

    /// Discovers the best local Vokie `.oauth-session.json` across `vokie` / `vokie-dev`.
    static func discoverSessionFile(env: [String: String]) -> (dir: URL, sessionFile: URL, auth: VokieStoredAuth)? {
        var firstRefreshable: (URL, URL, VokieStoredAuth)?
        for dir in candidateVokieDataDirectories(env: env) {
            let file = dir.appendingPathComponent(".oauth-session.json", isDirectory: false)
            guard let auth = loadStoredAuth(from: file) else { continue }
            if auth.isValid() {
                return (dir, file, auth)
            }
            if firstRefreshable == nil {
                firstRefreshable = (dir, file, auth)
            }
        }
        return firstRefreshable
    }

    static func deriveQuicURL(fromWebSocketURL wssURL: String) -> String {
        guard var comp = URLComponents(string: wssURL),
              comp.host?.isEmpty == false else {
            return VokieGatewayDefaults.realtimeQuicUrl
        }
        comp.scheme = (comp.scheme?.lowercased() == "ws") ? "http" : "https"
        var path = comp.path
        while path.hasSuffix("/") { path.removeLast() }
        if !path.hasSuffix("/quic") { path += "/quic" }
        comp.path = path
        return comp.string ?? VokieGatewayDefaults.realtimeQuicUrl
    }

    static func deriveSignalingBaseURL(fromWebSocketURL wssURL: String) -> String? {
        guard var comp = URLComponents(string: wssURL),
              let host = comp.host, !host.isEmpty else {
            return nil
        }
        comp.scheme = (comp.scheme?.lowercased() == "ws") ? "http" : "https"
        var path = comp.path
        if let range = path.range(of: "/v1/realtime/transcriptions") {
            path = String(path[..<range.lowerBound])
        } else {
            path = ""
        }
        comp.path = path
        comp.query = nil
        comp.fragment = nil
        return comp.string?.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
    }

    private static func loadBundledVokieYamlFields() -> [String: String] {
        let yamlPaths = [
            "/Applications/Vokie.app/Contents/Resources/local-config.yaml"
        ]
        for path in yamlPaths {
            guard let content = try? String(contentsOfFile: path, encoding: .utf8) else { continue }
            var fields: [String: String] = [:]
            for rawLine in content.split(whereSeparator: \.isNewline) {
                let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
                if line.isEmpty || line.hasPrefix("#") { continue }
                guard let colon = line.firstIndex(of: ":") else { continue }
                let key = line[..<colon].trimmingCharacters(in: .whitespaces)
                var val = line[line.index(after: colon)...].trimmingCharacters(in: .whitespaces)
                if val.count >= 2,
                   (val.hasPrefix("\"") && val.hasSuffix("\"")) || (val.hasPrefix("'") && val.hasSuffix("'")) {
                    val = String(val.dropFirst().dropLast())
                }
                fields[key] = val
            }
            if !fields.isEmpty { return fields }
        }
        return [:]
    }

    private static func loadCachedCloudConfigFields(in dataDir: URL, matching auth: VokieStoredAuth) -> [String: Any] {
        let cacheURL = dataDir.appendingPathComponent("client-config-cache.json", isDirectory: false)
        guard let raw = try? Data(contentsOf: cacheURL),
              let record = try? JSONDecoder().decode(VokieClientConfigCacheRecord.self, from: raw) else {
            return [:]
        }
        let uid = auth.userUid?.trimmingCharacters(in: .whitespacesAndNewlines)
        let acct = auth.userAccountId?.trimmingCharacters(in: .whitespacesAndNewlines)
        if let uid, !uid.isEmpty, record.accountKey != uid, record.accountKey != acct {
            return [:]
        }
        guard let obj = try? JSONSerialization.jsonObject(with: record.contentJSON) as? [String: Any] else {
            return [:]
        }
        return obj
    }

    static func resolve(
        processEnv: [String: String] = ProcessInfo.processInfo.environment
    ) -> VokieAsrResolvedConfig {
        let env = effectiveEnvironment(processEnv: processEnv)
        let yaml = loadBundledVokieYamlFields()
        let discovered = discoverSessionFile(env: env)
        let cloud: [String: Any] = discovered.map { loadCachedCloudConfigFields(in: $0.dir, matching: $0.auth) } ?? [:]

        let cloudWss = nonEmpty(cloud["websocket-realtime-url"] as? String)
        let yamlWss = nonEmpty(yaml["websocket-realtime-url"])
        let wssURL = nonEmpty(env["VOKIE_ASR_WSS_URL"])
            ?? nonEmpty(env["VOKIE_ASR_URL"])
            ?? cloudWss
            ?? yamlWss
            ?? VokieGatewayDefaults.realtimeAsrWebSocketUrl

        let cloudQuic = nonEmpty(cloud["quic-realtime-url"] as? String)
        let yamlQuic = nonEmpty(yaml["quic-realtime-url"])
        let quicURL: String
        if let explicitQuic = nonEmpty(env["VOKIE_ASR_QUIC_URL"]) {
            quicURL = explicitQuic
        } else if nonEmpty(env["VOKIE_ASR_WSS_URL"]) != nil || nonEmpty(env["VOKIE_ASR_URL"]) != nil {
            quicURL = deriveQuicURL(fromWebSocketURL: wssURL)
        } else {
            quicURL = cloudQuic ?? yamlQuic ?? deriveQuicURL(fromWebSocketURL: wssURL)
        }

        let cloudSig = nonEmpty(cloud["webrtc-domestic-signaling-url"] as? String)
        let yamlSig = nonEmpty(yaml["webrtc-domestic-signaling-url"])
        let signalingBaseURL = nonEmpty(env["VOKIE_ASR_SIGNALING_URL"])
            ?? nonEmpty(env["VOKIE_BASE_URL"])
            ?? deriveSignalingBaseURL(fromWebSocketURL: wssURL)
            ?? cloudSig
            ?? yamlSig
            ?? VokieGatewayDefaults.baseUrl

        let oauthBaseURL = nonEmpty(env["VOKIE_BASE_URL"])
            ?? deriveSignalingBaseURL(fromWebSocketURL: wssURL)
            ?? yamlSig
            ?? signalingBaseURL

        // Live transcription streaming model resolution (1:1 with Vokie ClientConfigService:
        // when cloud client-config-cache.json is present, it replaces bundled YAML completely
        // so an omitted `asr-streaming-model` in cloud config falls back to cloud `asr-model-select`
        // rather than leaking bundled YAML's `asr-streaming-model`).
        let model: String
        if let envModel = nonEmpty(env["VOKIE_ASR_MODEL"]) {
            model = envModel
        } else if !cloud.isEmpty {
            let cloudLiveModel = nonEmpty(cloud["asr-live-transcribe-model"] as? String)
            let cloudStreamModel = nonEmpty(cloud["asr-streaming-model"] as? String)
            let cloudSelectModel = nonEmpty(cloud["asr-model-select"] as? String)
            model = cloudLiveModel
                ?? cloudStreamModel
                ?? cloudSelectModel
                ?? VokieGatewayDefaults.defaultFallbackModel
        } else {
            let yamlLiveModel = nonEmpty(yaml["asr-live-transcribe-model"])
            let yamlStreamModel = nonEmpty(yaml["asr-streaming-model"])
            let yamlSelectModel = nonEmpty(yaml["asr-model-select"])
            model = yamlLiveModel
                ?? yamlStreamModel
                ?? yamlSelectModel
                ?? VokieGatewayDefaults.defaultFallbackModel
        }

        let policyStr = nonEmpty(env["VOKIE_ASR_TRANSPORT"])
            ?? nonEmpty(cloud["realtime-transport-policy"] as? String)
            ?? nonEmpty(yaml["realtime-transport-policy"])
        let transportPolicy = VokieRealtimeTransportPolicy.fromString(policyStr)
        let audioFormat = VokieAudioTransportFormat.fromEnvironment(env)

        let timeoutMs: Int = {
            if let raw = nonEmpty(env["VOKIE_ASR_QUIC_TIMEOUT_MS"]), let v = Int(raw), v >= 100 {
                return v
            }
            if let num = cloud["quic-connect-timeout-ms"] as? NSNumber, num.intValue >= 100 {
                return num.intValue
            }
            return VokieGatewayDefaults.quicConnectTimeoutMs
        }()

        let hotwordLimit: Int = {
            if let num = cloud["asr-hotword-total-limit"] as? NSNumber, num.intValue > 0 {
                return num.intValue
            }
            if let s = cloud["asr-hotword-total-limit"] as? String, let v = Int(s), v > 0 {
                return v
            }
            if let s = yaml["asr-hotword-total-limit"], let v = Int(s), v > 0 {
                return v
            }
            return VokieGatewayDefaults.defaultHotwordLimit
        }()

        let rawLang = env["VOKIE_ASR_LANGUAGE"]?.trimmingCharacters(in: .whitespacesAndNewlines)
        let language: String?
        if let rawLang {
            language = (rawLang.isEmpty || rawLang.lowercased() == "auto") ? nil : rawLang
        } else {
            language = "zh"
        }

        let directRealtimeToken = nonEmpty(env["VOKIE_ASR_TOKEN"])
        let directOAuthToken = nonEmpty(env["VOKIE_OAUTH_TOKEN"])

        let authSource: String
        if directRealtimeToken != nil {
            authSource = "env:VOKIE_ASR_TOKEN"
        } else if directOAuthToken != nil {
            authSource = "env:VOKIE_OAUTH_TOKEN"
        } else if let disc = discovered {
            authSource = "vokie-desktop:\(disc.dir.lastPathComponent)"
        } else {
            authSource = "unauthenticated"
        }

        return VokieAsrResolvedConfig(
            quicURL: quicURL,
            wssURL: wssURL,
            signalingBaseURL: signalingBaseURL,
            oauthBaseURL: oauthBaseURL,
            model: model,
            language: language,
            hotwordLimit: hotwordLimit,
            transportPolicy: transportPolicy,
            audioFormat: audioFormat,
            quicConnectTimeoutSec: Double(max(100, timeoutMs)) / 1000.0,
            authSourceDescription: authSource,
            directRealtimeToken: directRealtimeToken,
            directOAuthToken: directOAuthToken,
            discoveredSessionFile: discovered?.sessionFile
        )
    }

    private static func nonEmpty(_ raw: String?) -> String? {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }
}

// MARK: - Realtime Credential Provider (OAuth Refresh + /v1/realtime/credentials Exchange)

final class VokieCredentialProvider: @unchecked Sendable {
    static let shared = VokieCredentialProvider()

    private struct CachedRealtimeCredential {
        let token: String
        let expiresAt: Date
        let oauthToken: String
        let signalingBaseURL: String
    }

    private static let realtimeRefreshSkew: TimeInterval = 300
    private let lock = NSLock()
    private var cached: CachedRealtimeCredential?
    private var inFlight: Task<String, Error>?
    private let urlSession: URLSession

    init() {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 10
        cfg.timeoutIntervalForResource = 15
        self.urlSession = URLSession(configuration: cfg)
    }

    func invalidate() {
        lock.lock()
        cached = nil
        inFlight = nil
        lock.unlock()
    }

    func credential(for config: VokieAsrResolvedConfig) async throws -> String {
        if let direct = config.directRealtimeToken, !direct.isEmpty {
            return direct
        }

        let taskToAwait: Task<String, Error> = lock.withLock {
            if let existing = inFlight {
                return existing
            }
            let task = Task<String, Error> { [weak self] in
                guard let self else { throw VokieAsrAuthError.loginRequired }
                return try await self.resolveOrExchangeCredential(config: config)
            }
            inFlight = task
            return task
        }

        do {
            let token = try await taskToAwait.value
            lock.withLock {
                if inFlight == taskToAwait { inFlight = nil }
            }
            return token
        } catch {
            lock.withLock {
                if inFlight == taskToAwait { inFlight = nil }
            }
            throw error
        }
    }

    private func resolveOrExchangeCredential(config: VokieAsrResolvedConfig) async throws -> String {
        var oauthToken = try await resolveValidOAuthAccessToken(config: config, forceRefresh: false)

        if let hit = lookupCachedCredential(oauthToken: oauthToken, signalingBaseURL: config.signalingBaseURL) {
            return hit
        }

        let endpointStr = config.signalingBaseURL.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            + VokieGatewayDefaults.realtimeCredentialsPath
        guard let url = URL(string: endpointStr) else {
            throw VokieAsrAuthError.credentialExchangeFailed("无效的凭证地址")
        }

        var (data, status, issuedAt) = try await postRealtimeCredentialRequest(url: url, oauthToken: oauthToken)
        if status == 401 && config.directOAuthToken == nil {
            oauthToken = try await resolveValidOAuthAccessToken(config: config, forceRefresh: true)
            (data, status, issuedAt) = try await postRealtimeCredentialRequest(url: url, oauthToken: oauthToken)
        }

        guard status == 200 else {
            if status == 401 {
                throw VokieAsrAuthError.loginRequired
            }
            throw VokieAsrAuthError.credentialExchangeFailed("HTTP \(status)")
        }

        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let rtToken = (json["access_token"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !rtToken.isEmpty,
              let expiresIn = (json["expires_in"] as? NSNumber)?.doubleValue,
              expiresIn > 0 else {
            throw VokieAsrAuthError.credentialExchangeFailed("响应格式无效")
        }

        let entry = CachedRealtimeCredential(
            token: rtToken,
            expiresAt: issuedAt.addingTimeInterval(expiresIn),
            oauthToken: oauthToken,
            signalingBaseURL: config.signalingBaseURL
        )
        lock.withLock {
            cached = entry
        }
        return rtToken
    }

    private func lookupCachedCredential(oauthToken: String, signalingBaseURL: String) -> String? {
        lock.withLock {
            guard let c = cached,
                  c.oauthToken == oauthToken,
                  c.signalingBaseURL == signalingBaseURL,
                  c.expiresAt.timeIntervalSinceNow > Self.realtimeRefreshSkew else {
                return nil
            }
            return c.token
        }
    }

    private func postRealtimeCredentialRequest(url: URL, oauthToken: String) async throws -> (Data, Int, Date) {
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 10
        req.setValue("Bearer \(oauthToken)", forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let issuedAt = Date()
        let (data, resp) = try await urlSession.data(for: req)
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        return (data, status, issuedAt)
    }

    private func resolveValidOAuthAccessToken(
        config: VokieAsrResolvedConfig,
        forceRefresh: Bool
    ) async throws -> String {
        if let directOAuth = config.directOAuthToken, !directOAuth.isEmpty {
            return directOAuth
        }
        // Always re-discover/re-read disk so we immediately pick up tokens refreshed by Vokie.app
        let env = VokieAsrConfigResolver.effectiveEnvironment()
        let sessionURL = config.discoveredSessionFile
            ?? VokieAsrConfigResolver.discoverSessionFile(env: env)?.sessionFile
        guard let sessionURL,
              let stored = VokieAsrConfigResolver.loadStoredAuth(from: sessionURL) else {
            throw VokieAsrAuthError.loginRequired
        }

        if !forceRefresh && stored.isValid() {
            return stored.accessToken
        }
        guard !stored.refreshToken.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            if stored.expiresAt.timeIntervalSinceNow > 0 && !forceRefresh {
                return stored.accessToken
            }
            throw VokieAsrAuthError.loginRequired
        }
        return try await refreshOAuthSession(stored: stored, sessionURL: sessionURL, oauthBaseURL: config.oauthBaseURL)
    }

    private func refreshOAuthSession(
        stored: VokieStoredAuth,
        sessionURL: URL,
        oauthBaseURL: String
    ) async throws -> String {
        let tokenURLStr = oauthBaseURL.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            + VokieGatewayDefaults.oauthTokenPath
        guard let url = URL(string: tokenURLStr) else {
            throw VokieAsrAuthError.oauthRefreshFailed(0)
        }
        var comp = URLComponents()
        comp.queryItems = [
            URLQueryItem(name: "grant_type", value: "refresh_token"),
            URLQueryItem(name: "client_id", value: VokieGatewayDefaults.oauthClientId),
            URLQueryItem(name: "refresh_token", value: stored.refreshToken)
        ]
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 10
        req.setValue("application/x-www-form-urlencoded", forHTTPHeaderField: "Content-Type")
        req.httpBody = Data((comp.percentEncodedQuery ?? "").utf8)

        let now = Date()
        let (data, resp) = try await urlSession.data(for: req)
        let status = (resp as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else {
            // Re-read disk once in case Vokie.app concurrently rotated refresh_token
            if let raced = VokieAsrConfigResolver.loadStoredAuth(from: sessionURL),
               raced.accessToken != stored.accessToken,
               raced.isValid() {
                return raced.accessToken
            }
            if status == 400 || status == 401 {
                throw VokieAsrAuthError.loginRequired
            }
            throw VokieAsrAuthError.oauthRefreshFailed(status)
        }

        guard let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let access = (json["access_token"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !access.isEmpty else {
            throw VokieAsrAuthError.oauthRefreshFailed(200)
        }
        let refresh = (json["refresh_token"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? stored.refreshToken
        let rawExpires = (json["expires_in"] as? NSNumber)?.doubleValue ?? 3600
        let expiresIn = (rawExpires.isFinite && rawExpires > 0) ? rawExpires : 3600
        let updated = VokieStoredAuth(
            accessToken: access,
            refreshToken: refresh,
            tokenType: (json["token_type"] as? String) ?? stored.tokenType,
            scope: (json["scope"] as? String) ?? stored.scope,
            expiresAt: now.addingTimeInterval(expiresIn),
            userEmail: stored.userEmail,
            userName: stored.userName,
            userUid: stored.userUid,
            userAccountId: stored.userAccountId,
            expiresIn: expiresIn
        )
        if let encoded = try? JSONEncoder().encode(updated) {
            try? encoded.write(to: sessionURL, options: .atomic)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: sessionURL.path)
        }
        return updated.accessToken
    }
}
