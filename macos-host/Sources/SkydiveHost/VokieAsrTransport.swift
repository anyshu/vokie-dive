import CoreFoundation
import Foundation
import Network

// MARK: - Realtime Transport Kind & Policy

enum VokieRealtimeTransportKind: String, Sendable {
    case quic
    case wss
}

enum VokieRealtimeTransportPolicy: String, Sendable {
    case quicFirst = "quic_first"
    case wssOnly = "wss_only"

    var prefersQuic: Bool { self == .quicFirst }

    static func fromString(_ raw: String?) -> VokieRealtimeTransportPolicy {
        let cleaned = raw?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if cleaned == "wss_only" || cleaned == "wss" {
            return .wssOnly
        }
        return .quicFirst
    }
}

// MARK: - Inbound / Outbound Wire Messages

struct VokieRealtimeFinalSegment: Sendable, Equatable {
    var fid: Int
    var kind: String?
    var text: String
    var startTime: Double
    var endTime: Double
    var speaker: String?
}

enum VokieRealtimeInboundMessage: Sendable, Equatable {
    case ready
    case preRollAck(bytes: Int, chunks: Int)
    case partial(id: Int, text: String)
    case final(VokieRealtimeFinalSegment)
    case refined(text: String)
    case done(traceId: String?)
    case error(code: String?, message: String?)
    case nack(missingSeqs: [UInt32])
    case unknown(type: String?)
}

enum VokieRealtimeInboundParser {
    static func parse(text: String) -> VokieRealtimeInboundMessage? {
        guard let data = text.data(using: .utf8) else { return nil }
        return parse(data: data)
    }

    static func parse(data: Data) -> VokieRealtimeInboundMessage? {
        guard let obj = try? JSONSerialization.jsonObject(with: data),
              let payload = obj as? [String: Any] else {
            return nil
        }
        return parse(payload: payload)
    }

    static func parse(payload: [String: Any]) -> VokieRealtimeInboundMessage? {
        let type = payload["type"] as? String
        switch type {
        case "ready":
            return .ready
        case "pre_roll_ack":
            return .preRollAck(bytes: integer(payload["bytes"]), chunks: integer(payload["chunks"]))
        case "partial":
            guard let text = trimmed(payload["text"]), !text.isEmpty else { return nil }
            return .partial(id: integer(payload["id"] ?? payload["fid"]), text: text)
        case "final":
            guard let text = trimmed(payload["text"]), !text.isEmpty else { return nil }
            return .final(VokieRealtimeFinalSegment(
                fid: integer(payload["fid"] ?? payload["id"]),
                kind: string(payload["kind"]),
                text: text,
                startTime: number(payload["start"]),
                endTime: number(payload["end"]),
                speaker: string(payload["speaker"])
            ))
        case "refined":
            guard let text = trimmed(payload["text"]), !text.isEmpty else { return nil }
            return .refined(text: text)
        case "done":
            return .done(traceId: string(payload["trace_id"]))
        case "error":
            return .error(
                code: string(payload["code"]),
                message: string(payload["message"] ?? payload["error"])
            )
        case "nack":
            let missing = uint32List(payload["missing_seqs"])
            guard !missing.isEmpty else { return nil }
            return .nack(missingSeqs: missing)
        default:
            return .unknown(type: type)
        }
    }

    private static func uint32List(_ value: Any?) -> [UInt32] {
        guard let items = value as? [Any] else { return [] }
        var out: [UInt32] = []
        for item in items {
            if let num = item as? NSNumber {
                if CFGetTypeID(num) == CFBooleanGetTypeID() { continue }
                let d = num.doubleValue
                if d.isFinite, d >= 0, d <= Double(UInt32.max) {
                    out.append(UInt32(d))
                }
            } else if let s = item as? String,
                      let parsed = UInt32(s.trimmingCharacters(in: .whitespacesAndNewlines)) {
                out.append(parsed)
            }
        }
        return out
    }

    private static func string(_ v: Any?) -> String? {
        if let s = v as? String { return s }
        if let n = v as? NSNumber { return n.stringValue }
        return nil
    }

    private static func trimmed(_ v: Any?) -> String? {
        guard let s = string(v) else { return nil }
        return s.trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func integer(_ v: Any?) -> Int {
        if let i = v as? Int { return i }
        if let d = v as? Double { return Int(d) }
        if let n = v as? NSNumber { return n.intValue }
        if let s = v as? String, let d = Double(s) { return Int(d) }
        return 0
    }

    private static func number(_ v: Any?) -> Double {
        if let d = v as? Double { return d }
        if let i = v as? Int { return Double(i) }
        if let n = v as? NSNumber { return n.doubleValue }
        if let s = v as? String, let d = Double(s) { return d }
        return 0
    }
}

enum VokieRealtimeOutboundEncoder {
    enum FinalizationMode: String, Sendable {
        case fullASR = "full_asr"
        case drainRealtime = "drain_realtime"
        case streamOnly = "stream_only"
    }

    static let quicStartFormat = "opus_frames"

    static func auth(token: String) throws -> Data {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            throw NSError(domain: "VokieRealtimeOutbound", code: 1, userInfo: [NSLocalizedDescriptionKey: "Empty auth token"])
        }
        return try JSONSerialization.data(withJSONObject: ["type": "auth", "token": trimmed])
    }

    static func start(
        model: String,
        language: String?,
        hotwords: String,
        sampleRate: Int = VokiePcmFormat.sampleRate,
        finalizationMode: FinalizationMode = .streamOnly,
        finalizationModel: String? = nil,
        audioFormat: VokieAudioTransportFormat = .opus,
        isQuic: Bool
    ) throws -> Data {
        var finalization: [String: Any] = ["mode": finalizationMode.rawValue]
        if finalizationMode != .streamOnly,
           let fm = normalized(finalizationModel) {
            finalization["model"] = fm
        }
        var payload: [String: Any] = [
            "type": "start",
            "model": model,
            "format": isQuic ? quicStartFormat : audioFormat.rawValue,
            "sample_rate": sampleRate,
            "finalization": finalization
        ]
        if isQuic {
            payload["quic"] = [
                "jitter_ms": VokieQuicConstants.jitterMs,
                "backfill": VokieQuicConstants.backfillEnabled,
                "backfill_timeout_ms": VokieQuicConstants.backfillTimeoutMs
            ]
        } else if audioFormat == .opus {
            payload["audio_packet_protocol"] = VokieAudioTransportFormat.opusPacketProtocol
        }
        if let lang = normalized(language) {
            payload["language"] = lang
        }
        if let hw = normalized(hotwords) {
            payload["hotwords"] = hw
        }
        return try JSONSerialization.data(withJSONObject: payload)
    }

    static func stop(
        finalizationMode: FinalizationMode = .streamOnly,
        finalizationModel: String? = nil,
        lastSeq: UInt32? = nil
    ) throws -> Data {
        var finalization: [String: Any] = ["mode": finalizationMode.rawValue]
        if finalizationMode != .streamOnly,
           let fm = normalized(finalizationModel) {
            finalization["model"] = fm
        }
        var payload: [String: Any] = [
            "type": "stop",
            "finalization": finalization
        ]
        if let lastSeq {
            payload["last_seq"] = Int(lastSeq)
        }
        return try JSONSerialization.data(withJSONObject: payload)
    }

    private static func normalized(_ value: String?) -> String? {
        guard let trimmed = value?.trimmingCharacters(in: .whitespacesAndNewlines),
              !trimmed.isEmpty else {
            return nil
        }
        return trimmed
    }
}

// MARK: - Native QUIC Client (Control Stream + Audio Datagrams + Backfill Stream)

enum VokieQuicError: Error, Equatable, LocalizedError {
    case invalidEndpoint
    case connectTimeout
    case connectFailed(String)
    case closed

    var errorDescription: String? {
        switch self {
        case .invalidEndpoint: return "Vokie QUIC 地址无效"
        case .connectTimeout: return "Vokie QUIC 连接超时"
        case .connectFailed(let d): return d.isEmpty ? "Vokie QUIC 连接失败" : d
        case .closed: return "Vokie QUIC 连接已关闭"
        }
    }
}

final class VokieQuicClient: @unchecked Sendable {
    var onControlMessage: ((Data) -> Void)?
    var onError: ((Error) -> Void)?
    var onClose: ((Error?) -> Void)?

    private let endpoint: NWEndpoint
    private let alpn: [String]
    private let queue = DispatchQueue(label: "skydive.vokie.quic")
    private let queueKey = DispatchSpecificKey<UInt8>()

    private var group: NWConnectionGroup?
    private var controlStream: NWConnection?
    private var datagramChannel: NWConnection?
    private var backfillStream: NWConnection?
    private var backfillReady = false
    private var backfillPending: [Data] = []
    private var backfillFinRequested = false
    private var controlParser = VokieQuicControlStreamParser()
    private var closed = false
    private var didBecomeReady = false
    private var readyContinuation: CheckedContinuation<Void, Error>?

    init(url: URL, alpn: [String] = [VokieQuicConstants.alpn]) throws {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              let scheme = components.scheme?.lowercased(),
              (scheme == "https" || scheme == "quic"),
              let host = components.host,
              !host.isEmpty,
              components.user == nil,
              components.password == nil else {
            throw VokieQuicError.invalidEndpoint
        }
        let portVal = components.port ?? Int(VokieQuicConstants.defaultPort)
        guard let port = UInt16(exactly: portVal),
              let nwPort = NWEndpoint.Port(rawValue: port) else {
            throw VokieQuicError.invalidEndpoint
        }
        self.endpoint = .hostPort(host: NWEndpoint.Host(host), port: nwPort)
        self.alpn = alpn.isEmpty ? [VokieQuicConstants.alpn] : alpn
        queue.setSpecific(key: queueKey, value: 1)
    }

    func connect(timeout: TimeInterval) async throws {
        try await withThrowingTaskGroup(of: Void.self) { taskGroup in
            taskGroup.addTask { [weak self] in
                guard let self else { throw VokieQuicError.closed }
                try await self.waitUntilReady()
            }
            taskGroup.addTask {
                try await Task.sleep(nanoseconds: UInt64(max(0.05, timeout) * 1_000_000_000))
                throw VokieQuicError.connectTimeout
            }
            do {
                try await taskGroup.next()
                taskGroup.cancelAll()
            } catch {
                taskGroup.cancelAll()
                close()
                throw error
            }
        }
    }

    private func waitUntilReady() async throws {
        try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
            queue.async { [weak self] in
                guard let self else {
                    cont.resume(throwing: VokieQuicError.closed)
                    return
                }
                if self.didBecomeReady {
                    cont.resume()
                    return
                }
                if self.closed {
                    cont.resume(throwing: VokieQuicError.closed)
                    return
                }
                self.readyContinuation = cont
                if self.group == nil {
                    self.startOnQueue()
                }
            }
        }
    }

    private func startOnQueue() {
        let params = NWParameters(quic: quicGroupOptions())
        let mux = NWMultiplexGroup(to: endpoint)
        let grp = NWConnectionGroup(with: mux, using: params)
        grp.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                self.openStreamsOnQueue()
            case .failed(let error):
                self.failOnQueue(VokieQuicError.connectFailed(error.localizedDescription))
            case .cancelled:
                if !self.closed { self.failOnQueue(VokieQuicError.closed) }
            default:
                break
            }
        }
        grp.newConnectionHandler = { conn in
            conn.start(queue: self.queue)
            Self.drain(conn)
        }
        grp.start(queue: queue)
        self.group = grp
    }

    private func openStreamsOnQueue() {
        guard let group, !closed else { return }
        if controlStream == nil {
            guard let ctrl = NWConnection(from: group, using: quicStreamOptions(bidirectional: true)) else {
                failOnQueue(VokieQuicError.connectFailed("QUIC control stream unavailable"))
                return
            }
            ctrl.stateUpdateHandler = { [weak self] state in
                guard let self else { return }
                switch state {
                case .ready:
                    self.receiveControlOnQueue()
                    self.markReadyOnQueue()
                case .failed(let err):
                    self.failOnQueue(err)
                case .cancelled:
                    if !self.closed { self.failOnQueue(VokieQuicError.closed) }
                default:
                    break
                }
            }
            controlStream = ctrl
            ctrl.start(queue: queue)
        }
        if datagramChannel == nil {
            guard let dgram = NWConnection(from: group, using: quicDatagramOptions()) else {
                failOnQueue(VokieQuicError.connectFailed("QUIC datagram channel unavailable"))
                return
            }
            dgram.stateUpdateHandler = { [weak self] state in
                guard let self else { return }
                switch state {
                case .failed(let err):
                    self.failOnQueue(err)
                case .cancelled:
                    if !self.closed { self.failOnQueue(VokieQuicError.closed) }
                default:
                    break
                }
            }
            datagramChannel = dgram
            dgram.start(queue: queue)
        }
    }

    private func markReadyOnQueue() {
        guard !didBecomeReady else { return }
        didBecomeReady = true
        let cont = readyContinuation
        readyContinuation = nil
        cont?.resume()
    }

    private func receiveControlOnQueue() {
        guard !closed, let stream = controlStream else { return }
        stream.receive(minimumIncompleteLength: 1, maximumLength: 64 * 1_024) { [weak self] data, _, isComplete, error in
            guard let self else { return }
            self.queue.async {
                if let data, !data.isEmpty {
                    do {
                        let messages = try self.controlParser.append(data)
                        for msg in messages {
                            self.onControlMessage?(msg)
                        }
                    } catch {
                        self.onError?(error)
                        self.shutdownOnQueue(error: error, notify: true)
                        return
                    }
                }
                if let error {
                    self.failOnQueue(error)
                    return
                }
                if isComplete {
                    self.shutdownOnQueue(error: nil, notify: true)
                    return
                }
                self.receiveControlOnQueue()
            }
        }
    }

    func sendControl(_ message: Data) {
        sendControls([message])
    }

    func sendControls(_ messages: [Data]) {
        let framed = messages.compactMap { try? VokieQuicControlFraming.frame($0) }
        guard !framed.isEmpty else { return }
        var combined = Data(capacity: framed.reduce(0) { $0 + $1.count })
        for item in framed { combined.append(item) }
        queue.async { [weak self] in
            guard let self, !self.closed, let stream = self.controlStream else { return }
            stream.send(content: combined, completion: .contentProcessed { [weak self] err in
                if let err { self?.onError?(err) }
            })
        }
    }

    func sendDatagram(_ datagram: Data) {
        guard !datagram.isEmpty else { return }
        queue.async { [weak self] in
            guard let self, !self.closed, let channel = self.datagramChannel else { return }
            channel.send(content: datagram, isComplete: true, completion: .contentProcessed { _ in })
        }
    }

    func sendBackfill(frames: [VokieQuicOpusFrame]) {
        guard !frames.isEmpty else { return }
        let payloads = frames.compactMap { try? VokieQuicBackfillFraming.encode($0) }
        guard !payloads.isEmpty else { return }
        queue.async { [weak self] in
            guard let self, !self.closed, !self.backfillFinRequested else { return }
            self.backfillPending.append(contentsOf: payloads)
            self.ensureBackfillStreamOnQueue()
            self.flushBackfillOnQueue()
        }
    }

    func finishBackfill() {
        queue.async { [weak self] in
            guard let self, !self.closed else { return }
            self.backfillFinRequested = true
            guard self.backfillStream != nil else { return }
            self.flushBackfillOnQueue()
        }
    }

    func close() {
        queue.async { [weak self] in
            self?.shutdownOnQueue(error: nil, notify: false)
        }
    }

    private func ensureBackfillStreamOnQueue() {
        guard backfillStream == nil, let group, !closed else { return }
        guard let stream = NWConnection(from: group, using: quicStreamOptions(bidirectional: false)) else {
            backfillPending.removeAll()
            return
        }
        stream.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                self.backfillReady = true
                self.flushBackfillOnQueue()
            case .failed, .cancelled:
                self.backfillPending.removeAll()
                self.backfillStream = nil
                self.backfillReady = false
            default:
                break
            }
        }
        stream.start(queue: queue)
        backfillStream = stream
    }

    private func flushBackfillOnQueue() {
        guard !closed, let stream = backfillStream, backfillReady else { return }
        if !backfillPending.isEmpty {
            let next = backfillPending.removeFirst()
            stream.send(content: next, completion: .contentProcessed { [weak self] err in
                guard let self else { return }
                if err != nil {
                    self.backfillPending.removeAll()
                    return
                }
                self.flushBackfillOnQueue()
            })
            return
        }
        guard backfillFinRequested else { return }
        stream.send(content: nil, contentContext: .finalMessage, isComplete: true, completion: .contentProcessed { [weak self] _ in
            guard let self, let stream = self.backfillStream else { return }
            stream.cancel()
            self.backfillStream = nil
            self.backfillReady = false
        })
    }

    private func failOnQueue(_ error: Error) {
        shutdownOnQueue(error: error, notify: true)
    }

    private func shutdownOnQueue(error: Error?, notify: Bool) {
        guard !closed else { return }
        closed = true
        let cont = readyContinuation
        readyContinuation = nil
        controlStream?.stateUpdateHandler = nil
        datagramChannel?.stateUpdateHandler = nil
        backfillStream?.stateUpdateHandler = nil
        controlStream?.cancel()
        datagramChannel?.cancel()
        backfillStream?.cancel()
        group?.stateUpdateHandler = nil
        group?.newConnectionHandler = nil
        group?.cancel()
        controlStream = nil
        datagramChannel = nil
        backfillStream = nil
        group = nil
        controlParser.removeAll()
        backfillPending.removeAll()
        backfillReady = false
        cont?.resume(throwing: error ?? VokieQuicError.closed)
        if notify { onClose?(error) }
    }

    private func quicGroupOptions() -> NWProtocolQUIC.Options {
        let opts = quicStreamOptions(bidirectional: true)
        opts.isDatagram = true
        opts.maxDatagramFrameSize = VokieQuicConstants.maxDatagramFrameSize
        return opts
    }

    private func quicStreamOptions(bidirectional: Bool) -> NWProtocolQUIC.Options {
        let opts = NWProtocolQUIC.Options(alpn: alpn)
        opts.isDatagram = false
        opts.direction = bidirectional ? .bidirectional : .unidirectional
        return opts
    }

    private func quicDatagramOptions() -> NWProtocolQUIC.Options {
        let opts = quicStreamOptions(bidirectional: true)
        opts.isDatagram = true
        opts.maxDatagramFrameSize = VokieQuicConstants.maxDatagramFrameSize
        return opts
    }

    private static func drain(_ conn: NWConnection) {
        conn.receive(minimumIncompleteLength: 1, maximumLength: 16 * 1_024) { _, _, isComplete, err in
            if err != nil || isComplete { return }
            Self.drain(conn)
        }
    }
}

// MARK: - WSS Fallback Transport (Sec-WebSocket-Protocol Auth + 20s Heartbeat)

enum VokieWebSocketError: Error, Equatable, LocalizedError {
    case handshakeTimeout
    case handshakeFailed(Int)
    case pongTimeout
    case closed

    var errorDescription: String? {
        switch self {
        case .handshakeTimeout: return "Vokie WSS 连接超时"
        case .handshakeFailed(let s): return "Vokie WSS 握手失败 (HTTP \(s))"
        case .pongTimeout: return "Vokie WSS 心跳超时"
        case .closed: return "Vokie WSS 连接已关闭"
        }
    }
}

final class VokieWebSocketClient: NSObject, URLSessionWebSocketDelegate, @unchecked Sendable {
    var onText: ((String) -> Void)?
    var onClose: ((Int, String?) -> Void)?
    var onError: ((Error) -> Void)?

    private let url: URL
    private let protocols: [String]
    private var session: URLSession?
    private var task: URLSessionWebSocketTask?
    private let queue = DispatchQueue(label: "skydive.vokie.wss")
    private let queueKey = DispatchSpecificKey<UInt8>()
    private var receiveLoopRunning = false
    private var closed = false
    private var didOpen = false
    private var openWaiters: [CheckedContinuation<Void, Error>] = []
    private var heartbeatTimer: DispatchSourceTimer?
    private var pongPending = false

    init(url: URL, credential: String) {
        self.url = url
        self.protocols = [
            "vokie-realtime-v1",
            "vokie-auth." + credential
        ]
        super.init()
        queue.setSpecific(key: queueKey, value: 1)
    }

    private func readState<T>(_ body: () -> T) -> T {
        if DispatchQueue.getSpecific(key: queueKey) != nil { return body() }
        return queue.sync(execute: body)
    }

    func connect(handshakeTimeout: TimeInterval = 3.0) async throws {
        guard !readState({ closed }) else { throw VokieWebSocketError.closed }
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = max(10, handshakeTimeout + 5)
        var request = URLRequest(url: url)
        request.timeoutInterval = config.timeoutIntervalForRequest
        request.setValue(protocols.joined(separator: ", "), forHTTPHeaderField: "Sec-WebSocket-Protocol")

        let urlSession = URLSession(configuration: config, delegate: self, delegateQueue: nil)
        let wsTask = urlSession.webSocketTask(with: request)
        readState {
            guard !self.closed else { return }
            self.session = urlSession
            self.task = wsTask
        }
        guard readState({ self.task === wsTask }) else {
            urlSession.invalidateAndCancel()
            throw VokieWebSocketError.closed
        }
        wsTask.resume()

        try await withThrowingTaskGroup(of: Void.self) { grp in
            grp.addTask { [weak self] in
                try await self?.waitForOpen()
            }
            grp.addTask {
                try await Task.sleep(nanoseconds: UInt64(max(0.1, handshakeTimeout) * 1_000_000_000))
                throw VokieWebSocketError.handshakeTimeout
            }
            do {
                try await grp.next()
                grp.cancelAll()
            } catch {
                grp.cancelAll()
                self.close()
                throw error
            }
        }
        startReceiveLoop()
        startHeartbeat()
    }

    private func waitForOpen() async throws {
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (cont: CheckedContinuation<Void, Error>) in
                queue.async {
                    if self.didOpen {
                        cont.resume()
                    } else if self.closed {
                        cont.resume(throwing: VokieWebSocketError.closed)
                    } else {
                        self.openWaiters.append(cont)
                    }
                }
            }
        } onCancel: {
            self.close()
        }
    }

    private func startReceiveLoop() {
        queue.async {
            guard !self.receiveLoopRunning, let wsTask = self.task else { return }
            self.receiveLoopRunning = true
            self.receiveNext(task: wsTask)
        }
    }

    private func receiveNext(task wsTask: URLSessionWebSocketTask) {
        wsTask.receive { [weak self] result in
            guard let self else { return }
            switch result {
            case .success(let msg):
                switch msg {
                case .string(let text):
                    self.onText?(text)
                case .data(let data):
                    if let text = String(data: data, encoding: .utf8) {
                        self.onText?(text)
                    }
                @unknown default:
                    break
                }
                self.queue.async { self.receiveNext(task: wsTask) }
            case .failure(let err):
                self.queue.async {
                    self.receiveLoopRunning = false
                    if self.closed || wsTask.closeCode != .invalid {
                        let code = wsTask.closeCode != .invalid ? Int(wsTask.closeCode.rawValue) : 1000
                        self.finishOnQueue(error: nil, closeCode: code, reason: nil)
                    } else {
                        self.finishOnQueue(error: err, closeCode: nil, reason: nil)
                    }
                }
            }
        }
    }

    private func startHeartbeat(interval: TimeInterval = 20) {
        queue.async { [self] in
            guard !self.closed, self.task != nil else { return }
            self.heartbeatTimer?.cancel()
            let timer = DispatchSource.makeTimerSource(queue: self.queue)
            timer.schedule(deadline: .now() + interval, repeating: interval)
            timer.setEventHandler { [weak self] in
                guard let self, let wsTask = self.task, !self.closed else { return }
                if self.pongPending {
                    self.finishOnQueue(error: VokieWebSocketError.pongTimeout, closeCode: nil, reason: nil)
                    wsTask.cancel(with: .goingAway, reason: nil)
                    return
                }
                self.pongPending = true
                wsTask.sendPing { [weak self] err in
                    guard let self else { return }
                    self.queue.async {
                        guard !self.closed else { return }
                        self.pongPending = false
                        if let err {
                            self.finishOnQueue(error: err, closeCode: nil, reason: nil)
                        }
                    }
                }
            }
            timer.resume()
            self.heartbeatTimer = timer
        }
    }

    func send(text: String) {
        queue.async { [self] in
            guard let wsTask = self.task, !self.closed else { return }
            wsTask.send(.string(text)) { [weak self] err in
                guard let self, let err else { return }
                self.queue.async {
                    if !self.closed { self.onError?(err) }
                }
            }
        }
    }

    func send(data: Data) {
        queue.async { [self] in
            guard let wsTask = self.task, !self.closed else { return }
            wsTask.send(.data(data)) { [weak self] err in
                guard let self, let err else { return }
                self.queue.async {
                    if !self.closed { self.onError?(err) }
                }
            }
        }
    }

    func close(code: URLSessionWebSocketTask.CloseCode = .normalClosure) {
        queue.async {
            guard !self.closed else { return }
            let wsTask = self.task
            self.finishOnQueue(error: nil, closeCode: Int(code.rawValue), reason: nil)
            wsTask?.cancel(with: code, reason: nil)
        }
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didOpenWithProtocol protocol: String?
    ) {
        queue.async {
            guard !self.closed else { return }
            self.didOpen = true
            let waiters = self.openWaiters
            self.openWaiters.removeAll()
            for w in waiters { w.resume() }
        }
    }

    func urlSession(
        _ session: URLSession,
        webSocketTask: URLSessionWebSocketTask,
        didCloseWith closeCode: URLSessionWebSocketTask.CloseCode,
        reason: Data?
    ) {
        queue.async {
            self.finishOnQueue(
                error: nil,
                closeCode: Int(closeCode.rawValue),
                reason: reason.flatMap { String(data: $0, encoding: .utf8) }
            )
        }
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        didCompleteWithError error: Error?
    ) {
        queue.async {
            if let error {
                self.finishOnQueue(error: error, closeCode: nil, reason: nil)
            } else if !self.didOpen {
                let status = (task.response as? HTTPURLResponse)?.statusCode
                let err = status.map { VokieWebSocketError.handshakeFailed($0) } ?? VokieWebSocketError.closed
                self.finishOnQueue(error: err, closeCode: nil, reason: nil)
            }
        }
    }

    private func finishOnQueue(error: Error?, closeCode: Int?, reason: String?) {
        guard !closed else { return }
        closed = true
        receiveLoopRunning = false
        pongPending = false
        heartbeatTimer?.cancel()
        heartbeatTimer = nil
        let waiters = openWaiters
        openWaiters.removeAll()
        for w in waiters {
            w.resume(throwing: error ?? VokieWebSocketError.closed)
        }
        let notifyErr = onError
        let notifyClose = onClose
        task = nil
        onText = nil
        onError = nil
        onClose = nil
        session?.invalidateAndCancel()
        session = nil
        if let error { notifyErr?(error) }
        notifyClose?(closeCode ?? 1006, reason ?? error?.localizedDescription)
    }
}
