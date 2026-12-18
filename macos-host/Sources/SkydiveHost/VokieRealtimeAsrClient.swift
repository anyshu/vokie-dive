import Foundation

// MARK: - Utterance Slicer for Continuous Vokie Streaming Sessions

struct VokieUtteranceSlicer: Sendable {
    private static let leadingTrailingPunctuation = CharacterSet(
        charactersIn: " \t\r\n,，.。!！?？;；:：、~～…—-"
    )

    private var finals: [(fid: Int, text: String)] = []
    private var rawLivePartial: String = ""
    private var livePartialId: Int = 0
    private var cutoffFid: Int = 0
    private var maxSeenFid: Int = 0
    /// Normalized prefix of an in-flight server segment that was already committed
    /// early by Jev turn-completion or instant-stop before the server emitted `final`.
    private var pendingSkipSegmentNorm: String = ""
    private var pendingSkipSegmentId: Int = 0
    /// Uncommitted text carried across a mid-utterance transport reconnect.
    private var reconnectCarryPrefix: String = ""

    init() {}

    static func normalizeForPrefixMatch(_ text: String) -> String {
        var scalars: [UnicodeScalar] = []
        scalars.reserveCapacity(text.unicodeScalars.count)
        for s in text.lowercased().unicodeScalars {
            if leadingTrailingPunctuation.contains(s) || CharacterSet.punctuationCharacters.contains(s) || CharacterSet.whitespacesAndNewlines.contains(s) {
                continue
            }
            scalars.append(s)
        }
        return String(String.UnicodeScalarView(scalars))
    }

    /// Strips the raw prefix corresponding to `normPrefix` characters (ignoring punctuation/spaces),
    /// plus any immediate trailing punctuation after that prefix.
    static func stripNormalizedPrefix(_ normPrefix: String, from rawText: String) -> String? {
        guard !normPrefix.isEmpty else { return rawText }
        let prefixScalars = Array(normPrefix.unicodeScalars)
        var matched = 0
        var idx = rawText.unicodeScalars.startIndex
        let end = rawText.unicodeScalars.endIndex

        while idx < end && matched < prefixScalars.count {
            let s = rawText.unicodeScalars[idx]
            if leadingTrailingPunctuation.contains(s) || CharacterSet.punctuationCharacters.contains(s) || CharacterSet.whitespacesAndNewlines.contains(s) {
                idx = rawText.unicodeScalars.index(after: idx)
                continue
            }
            let lower = String(s).lowercased().unicodeScalars.first ?? s
            if lower == prefixScalars[matched] {
                matched += 1
                idx = rawText.unicodeScalars.index(after: idx)
            } else {
                return nil
            }
        }
        guard matched == prefixScalars.count else {
            return nil
        }
        while idx < end {
            let s = rawText.unicodeScalars[idx]
            if leadingTrailingPunctuation.contains(s) || CharacterSet.whitespacesAndNewlines.contains(s) {
                idx = rawText.unicodeScalars.index(after: idx)
            } else {
                break
            }
        }
        return String(rawText.unicodeScalars[idx..<end])
    }

    /// Processes a server `partial` frame. Returns `(text, isFinal=false)` when displayable text changed, or `nil` if suppressed.
    mutating func applyPartial(id: Int, text: String) -> (text: String, isFinal: Bool)? {
        if id > 0 && id <= cutoffFid {
            return nil
        }
        if !pendingSkipSegmentNorm.isEmpty {
            if id > 0 && pendingSkipSegmentId > 0 && id > pendingSkipSegmentId {
                pendingSkipSegmentNorm = ""
                pendingSkipSegmentId = 0
            } else {
                let incomingNorm = Self.normalizeForPrefixMatch(text)
                if incomingNorm.isEmpty || pendingSkipSegmentNorm.hasPrefix(incomingNorm) {
                    // Late or punctuation-only update for already-committed partial
                    return nil
                }
                if let remainder = Self.stripNormalizedPrefix(pendingSkipSegmentNorm, from: text) {
                    let trimmedRem = remainder.trimmingCharacters(in: .whitespacesAndNewlines)
                    if trimmedRem.isEmpty {
                        return nil
                    }
                    rawLivePartial = text
                    livePartialId = id
                    return (composeCurrentText(activePartial: trimmedRem), false)
                }
                // Segment diverged completely (new segment on servers with id==0)
                pendingSkipSegmentNorm = ""
                pendingSkipSegmentId = 0
            }
        }

        rawLivePartial = text
        livePartialId = id
        let composed = composeCurrentText(activePartial: text)
        return composed.isEmpty ? nil : (composed, false)
    }

    /// Processes a server `final` segment. Returns `(text, isFinal=true)` or `nil` if already committed.
    mutating func applyFinal(_ segment: VokieRealtimeFinalSegment) -> (text: String, isFinal: Bool)? {
        if segment.kind == "full" {
            return nil
        }
        let fid = segment.fid
        if fid > maxSeenFid {
            maxSeenFid = fid
        }
        if fid > 0 && fid <= cutoffFid {
            return nil
        }

        var effectiveText = segment.text
        if !pendingSkipSegmentNorm.isEmpty {
            let incomingNorm = Self.normalizeForPrefixMatch(segment.text)
            let sameSegment = (fid == 0 || pendingSkipSegmentId == 0 || fid == pendingSkipSegmentId)
            if sameSegment {
                if incomingNorm.isEmpty || pendingSkipSegmentNorm.hasPrefix(incomingNorm) {
                    // Exact/shorter final of the already early-committed partial: consume & suppress!
                    pendingSkipSegmentNorm = ""
                    pendingSkipSegmentId = 0
                    if fid > cutoffFid { cutoffFid = fid }
                    rawLivePartial = ""
                    livePartialId = 0
                    return nil
                }
                if let remainder = Self.stripNormalizedPrefix(pendingSkipSegmentNorm, from: segment.text) {
                    pendingSkipSegmentNorm = ""
                    pendingSkipSegmentId = 0
                    effectiveText = remainder.trimmingCharacters(in: .whitespacesAndNewlines)
                    if effectiveText.isEmpty {
                        if fid > cutoffFid { cutoffFid = fid }
                        rawLivePartial = ""
                        livePartialId = 0
                        return nil
                    }
                } else {
                    pendingSkipSegmentNorm = ""
                    pendingSkipSegmentId = 0
                }
            } else if fid > pendingSkipSegmentId {
                pendingSkipSegmentNorm = ""
                pendingSkipSegmentId = 0
            }
        }

        let assignedFid = fid > 0 ? fid : (finals.last.map { $0.fid + 1 } ?? (cutoffFid + 1))
        if assignedFid > maxSeenFid {
            maxSeenFid = assignedFid
        }
        if let existingIdx = finals.firstIndex(where: { $0.fid == assignedFid }) {
            finals[existingIdx] = (assignedFid, effectiveText)
        } else {
            finals.append((assignedFid, effectiveText))
            finals.sort { $0.fid < $1.fid }
        }
        rawLivePartial = ""
        livePartialId = 0
        let composed = composeCurrentText(activePartial: "")
        return composed.isEmpty ? nil : (composed, true)
    }

    /// Marks the current utterance committed (called when `orchestrator` fires `commit_utterance`).
    mutating func commitUtterance() {
        cutoffFid = maxSeenFid
        finals.removeAll()
        reconnectCarryPrefix = ""
        let trimmedPartial = rawLivePartial.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedPartial.isEmpty {
            pendingSkipSegmentNorm = Self.normalizeForPrefixMatch(trimmedPartial)
            pendingSkipSegmentId = livePartialId
        } else {
            pendingSkipSegmentNorm = ""
            pendingSkipSegmentId = 0
        }
        rawLivePartial = ""
        livePartialId = 0
    }

    /// Preserves any uncommitted utterance across a socket drop while resetting per-socket `fid` tracking.
    mutating func noteTransportReconnect() {
        let activePartial: String
        if !pendingSkipSegmentNorm.isEmpty,
           let rem = Self.stripNormalizedPrefix(pendingSkipSegmentNorm, from: rawLivePartial) {
            activePartial = rem
        } else if !pendingSkipSegmentNorm.isEmpty {
            activePartial = ""
        } else {
            activePartial = rawLivePartial
        }
        reconnectCarryPrefix = composeCurrentText(activePartial: activePartial)
        finals.removeAll()
        rawLivePartial = ""
        livePartialId = 0
        cutoffFid = 0
        maxSeenFid = 0
        pendingSkipSegmentNorm = ""
        pendingSkipSegmentId = 0
    }

    mutating func resetAll() {
        finals.removeAll()
        rawLivePartial = ""
        livePartialId = 0
        cutoffFid = 0
        maxSeenFid = 0
        pendingSkipSegmentNorm = ""
        pendingSkipSegmentId = 0
        reconnectCarryPrefix = ""
    }

    private func composeCurrentText(activePartial: String) -> String {
        let finalsJoined = finals.map(\.text).joined()
        var out = reconnectCarryPrefix + finalsJoined
        let cleanPartial = activePartial.trimmingCharacters(in: .whitespacesAndNewlines)
        if !cleanPartial.isEmpty {
            if !finalsJoined.isEmpty && cleanPartial.hasPrefix(finalsJoined) {
                out = reconnectCarryPrefix + cleanPartial
            } else {
                out += cleanPartial
            }
        }
        return out.trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

// MARK: - Single Vokie Realtime Session (Happy Eyeballs QUIC+Opus -> WSS+Opus Fallback)

final class VokieRealtimeSession: @unchecked Sendable {
    enum Event: Sendable {
        case ready(VokieRealtimeTransportKind)
        case partial(id: Int, text: String)
        case final(VokieRealtimeFinalSegment)
        case serverError(String)
        case transportClosed(String?)
    }

    var onEvent: ((Event) -> Void)?

    private static let maxQueuedOpusFrames = 750  // 15s of 20 ms pre-roll protection
    private let config: VokieAsrResolvedConfig
    private let hotwords: String
    private let lock = NSLock()

    private let audioFormat: VokieAudioTransportFormat
    private var opusEncoder: VokieOpusFrameEncoder?
    private var opusPacketizer: VokieOpusPacketizer?

    private var quicClient: VokieQuicClient?
    private var wssClient: VokieWebSocketClient?
    private var pendingQuic: VokieQuicClient?
    private var pendingWss: VokieWebSocketClient?

    private var transport: VokieRealtimeTransportKind = .quic
    private var quicActive = false
    private var quicReady = false
    private var startSent = false
    private var cancelled = false

    private var quicPcmFramer = VokieQuicPcmFramer()
    private var quicRing = VokieQuicOpusRingBuffer()
    private var quicNextSeq: UInt32 = 0
    private var quicSampleOffset: UInt32 = 0
    private var queuedOpusFrames: [Data] = []
    private var queuedPcm: [Data] = []

    init(config: VokieAsrResolvedConfig, hotwords: String) {
        self.config = config
        self.hotwords = hotwords
        if config.audioFormat == .opus, let enc = VokieOpusFrameEncoder.makeIfAvailable() {
            self.audioFormat = .opus
            self.opusEncoder = enc
            self.opusPacketizer = VokieOpusPacketizer()
        } else {
            self.audioFormat = .pcm
            self.opusEncoder = nil
            self.opusPacketizer = nil
        }
    }

    var activeTransport: VokieRealtimeTransportKind {
        lock.withLock { transport }
    }

    var activeAudioFormat: VokieAudioTransportFormat {
        audioFormat
    }

    func connect() async throws {
        let credential = try await VokieCredentialProvider.shared.credential(for: config)
        try Task.checkCancellation()
        guard lock.withLock({ !cancelled }) else {
            throw CancellationError()
        }
        guard let wssURL = URL(string: config.wssURL) else {
            throw NSError(domain: "VokieRealtimeSession", code: 1, userInfo: [NSLocalizedDescriptionKey: "无效的 Vokie WSS 地址: \(config.wssURL)"])
        }

        let networkKey = VokieNetworkPathWatcher.shared.signature
        let canAttemptQuic = (
            audioFormat == .opus
            && config.transportPolicy.prefersQuic
            && !VokieQuicFallbackCooldownStore.shared.isCoolingDown(networkKey: networkKey)
            && opusEncoder != nil
        )

        if canAttemptQuic, let quicURL = URL(string: config.quicURL) {
            if let candidate = try? VokieQuicClient(url: quicURL) {
                try await connectHappyEyeballs(
                    quicCandidate: candidate,
                    wssURL: wssURL,
                    credential: credential,
                    networkKey: networkKey
                )
                return
            } else {
                VokieQuicFallbackCooldownStore.shared.recordFailure(networkKey: networkKey)
            }
        }

        try await connectWebSocketDirect(wssURL: wssURL, credential: credential)
    }

    private enum RaceEvent: Sendable {
        case quicReady(VokieQuicClient)
        case quicFailed(Error)
        case wssReady(VokieWebSocketClient)
        case wssFailed(Error)
        case headStartElapsed
    }

    private func connectHappyEyeballs(
        quicCandidate: VokieQuicClient,
        wssURL: URL,
        credential: String,
        networkKey: String
    ) async throws {
        let quicTimeout = config.quicConnectTimeoutSec
        let headStart = min(0.35, quicTimeout)

        let registered = lock.withLock { () -> Bool in
            guard !cancelled else { return false }
            pendingQuic = quicCandidate
            return true
        }
        guard registered else {
            quicCandidate.close()
            throw CancellationError()
        }

        let winner: (quic: VokieQuicClient?, wss: VokieWebSocketClient?) = try await withTaskCancellationHandler {
            try await withThrowingTaskGroup(of: RaceEvent.self) { group in
                var wssLaunched = false
                var quicDone = false
                var wssDone = false
                var lastErr: Error?
                var recordedQuicFail = false

                func launchWss() {
                    guard !wssLaunched else { return }
                    wssLaunched = true
                    let wss = VokieWebSocketClient(url: wssURL, credential: credential)
                    let ok = self.lock.withLock { () -> Bool in
                        guard !self.cancelled else { return false }
                        self.pendingWss = wss
                        return true
                    }
                    guard ok else {
                        wss.close()
                        return
                    }
                    group.addTask {
                        do {
                            try await wss.connect(handshakeTimeout: 3.5)
                            return .wssReady(wss)
                        } catch {
                            wss.close()
                            return .wssFailed(error)
                        }
                    }
                }

                group.addTask {
                    do {
                        try await quicCandidate.connect(timeout: quicTimeout)
                        return .quicReady(quicCandidate)
                    } catch {
                        quicCandidate.close()
                        return .quicFailed(error)
                    }
                }

                group.addTask {
                    try? await Task.sleep(nanoseconds: UInt64(headStart * 1_000_000_000))
                    return .headStartElapsed
                }

                while let evt = try await group.next() {
                    if Task.isCancelled || self.lock.withLock({ self.cancelled }) {
                        group.cancelAll()
                        self.teardownPending()
                        throw CancellationError()
                    }
                    switch evt {
                    case .quicReady(let quic):
                        let losingWss = self.lock.withLock { () -> VokieWebSocketClient? in
                            self.pendingQuic = nil
                            let w = self.pendingWss
                            self.pendingWss = nil
                            return w
                        }
                        group.cancelAll()
                        losingWss?.close()
                        return (quic, nil)

                    case .wssReady(let wss):
                        let losingQuic = self.lock.withLock { () -> VokieQuicClient? in
                            self.pendingWss = nil
                            let q = self.pendingQuic
                            self.pendingQuic = nil
                            return q
                        }
                        group.cancelAll()
                        losingQuic?.close()
                        if !recordedQuicFail {
                            recordedQuicFail = true
                            VokieQuicFallbackCooldownStore.shared.recordFailure(networkKey: networkKey)
                        }
                        return (nil, wss)

                    case .headStartElapsed:
                        if !quicDone && !wssLaunched {
                            launchWss()
                        }

                    case .quicFailed(let err):
                        quicDone = true
                        lastErr = err
                        self.lock.withLock { self.pendingQuic = nil }
                        if !recordedQuicFail {
                            recordedQuicFail = true
                            VokieQuicFallbackCooldownStore.shared.recordFailure(networkKey: networkKey)
                        }
                        if !wssLaunched {
                            launchWss()
                        } else if wssDone {
                            VokieCredentialProvider.shared.invalidate()
                            throw lastErr ?? err
                        }

                    case .wssFailed(let err):
                        wssDone = true
                        lastErr = err
                        self.lock.withLock { self.pendingWss = nil }
                        if quicDone {
                            VokieCredentialProvider.shared.invalidate()
                            throw err
                        }
                    }
                }
                self.teardownPending()
                throw lastErr ?? VokieQuicError.connectTimeout
            }
        } onCancel: {
            self.teardownPending()
        }

        if let quic = winner.quic {
            try activateQuic(quic, credential: credential, networkKey: networkKey)
            return
        }
        if let wss = winner.wss {
            try activateWss(wss)
            return
        }
        throw VokieQuicError.connectTimeout
    }

    private func connectWebSocketDirect(wssURL: URL, credential: String) async throws {
        let wss = VokieWebSocketClient(url: wssURL, credential: credential)
        let ok = lock.withLock { () -> Bool in
            guard !cancelled else { return false }
            pendingWss = wss
            return true
        }
        guard ok else {
            wss.close()
            throw CancellationError()
        }
        do {
            try await wss.connect(handshakeTimeout: 3.5)
        } catch {
            lock.withLock {
                if pendingWss === wss { pendingWss = nil }
            }
            wss.close()
            VokieCredentialProvider.shared.invalidate()
            throw error
        }
        lock.withLock {
            if pendingWss === wss { pendingWss = nil }
        }
        try activateWss(wss)
    }

    private func activateQuic(_ quic: VokieQuicClient, credential: String, networkKey: String) throws {
        let controls = [
            try VokieRealtimeOutboundEncoder.auth(token: credential),
            try VokieRealtimeOutboundEncoder.start(
                model: config.model,
                language: config.language,
                hotwords: hotwords,
                finalizationMode: .streamOnly,
                audioFormat: .opus,
                isQuic: true
            )
        ]
        quic.onControlMessage = { [weak self] data in
            guard let text = String(data: data, encoding: .utf8) else { return }
            self?.handleInbound(text: text)
        }
        quic.onError = { [weak self] err in
            self?.handleDisconnect(reason: err.localizedDescription)
        }
        quic.onClose = { [weak self] err in
            self?.handleDisconnect(reason: err?.localizedDescription)
        }

        let attached = lock.withLock { () -> Bool in
            guard !cancelled else { return false }
            quicClient = quic
            quicActive = true
            quicReady = false
            transport = .quic
            startSent = true
            return true
        }
        guard attached else {
            quic.close()
            throw CancellationError()
        }
        quic.sendControls(controls)
        VokieQuicFallbackCooldownStore.shared.recordSuccess(networkKey: networkKey)
    }

    private func activateWss(_ wss: VokieWebSocketClient) throws {
        let startData = try VokieRealtimeOutboundEncoder.start(
            model: config.model,
            language: config.language,
            hotwords: hotwords,
            finalizationMode: .streamOnly,
            audioFormat: audioFormat,
            isQuic: false
        )
        guard let startText = String(data: startData, encoding: .utf8) else {
            wss.close()
            throw VokieWebSocketError.closed
        }

        wss.onText = { [weak self] text in
            self?.handleInbound(text: text)
        }
        wss.onError = { [weak self] err in
            self?.handleDisconnect(reason: err.localizedDescription)
        }
        wss.onClose = { [weak self] _, reason in
            self?.handleDisconnect(reason: reason)
        }

        let (attached, pcmPreRoll, opusPreRoll) = lock.withLock { () -> (Bool, [Data], [Data]) in
            guard !cancelled else { return (false, [], []) }
            wssClient = wss
            quicActive = false
            transport = .wss
            startSent = true
            let pcm = queuedPcm
            queuedPcm.removeAll()
            return (true, pcm, drainWssOpusPreRollLocked())
        }
        guard attached else {
            wss.close()
            throw CancellationError()
        }

        wss.send(text: startText)
        for chunk in pcmPreRoll { wss.send(data: chunk) }
        for pkt in opusPreRoll { wss.send(data: pkt) }
    }

    /// Feeds 16 kHz mono Int16 PCM directly from CoreAudio conversion.
    func send(pcm: Data) {
        guard !pcm.isEmpty else { return }
        lock.lock()
        guard !cancelled else {
            lock.unlock()
            return
        }

        if quicActive {
            guard let encoder = opusEncoder else {
                lock.unlock()
                return
            }
            if quicReady, let client = quicClient {
                let frames = encodeQuicFramesLocked(pcm: pcm, encoder: encoder)
                lock.unlock()
                for f in frames {
                    client.sendDatagram(f.encoded())
                }
                return
            }
            if let rawFrames = try? encoder.encode(pcm: pcm), !rawFrames.isEmpty {
                enqueueOpusFramesLocked(rawFrames)
            }
            lock.unlock()
            return
        }

        if audioFormat == .opus, let encoder = opusEncoder, let packetizer = opusPacketizer {
            let sock = startSent ? wssClient : nil
            var packets: [Data] = []
            if let rawFrames = try? encoder.encode(pcm: pcm), !rawFrames.isEmpty {
                if sock != nil {
                    packets = (try? packetizer.append(rawFrames)) ?? []
                } else {
                    enqueueOpusFramesLocked(rawFrames)
                }
            }
            lock.unlock()
            for pkt in packets {
                sock?.send(data: pkt)
            }
            return
        }

        // Raw PCM WSS fallback
        if startSent, let sock = wssClient {
            lock.unlock()
            sock.send(data: pcm)
        } else {
            if queuedPcm.count < 500 {
                queuedPcm.append(pcm)
            }
            lock.unlock()
        }
    }

    /// Flushes any buffered WSS `VOPU` packetizer frame immediately on speech pause (`prepare_utterance`).
    func flushPendingAudio() {
        let (sock, packets) = lock.withLock { () -> (VokieWebSocketClient?, [Data]) in
            guard !cancelled, !quicActive, startSent,
                  let wss = wssClient,
                  let packetizer = opusPacketizer else {
                return (nil, [])
            }
            let flushed = (try? packetizer.flush()) ?? []
            return (wss, flushed)
        }
        for pkt in packets {
            sock?.send(data: pkt)
        }
    }

    func cancel() {
        let (quic, wss, pQuic, pWss) = lock.withLock { () -> (VokieQuicClient?, VokieWebSocketClient?, VokieQuicClient?, VokieWebSocketClient?) in
            cancelled = true
            let q = quicClient
            let w = wssClient
            let pq = pendingQuic
            let pw = pendingWss
            quicClient = nil
            wssClient = nil
            pendingQuic = nil
            pendingWss = nil
            onEvent = nil
            quicActive = false
            quicReady = false
            quicRing.removeAll()
            quicPcmFramer.reset()
            queuedOpusFrames.removeAll(keepingCapacity: false)
            queuedPcm.removeAll(keepingCapacity: false)
            return (q, w, pq, pw)
        }
        quic?.onControlMessage = nil
        quic?.onError = nil
        quic?.onClose = nil
        quic?.close()
        wss?.onText = nil
        wss?.onError = nil
        wss?.onClose = nil
        wss?.close()
        pQuic?.close()
        pWss?.close()
    }

    private func teardownPending() {
        let (pq, pw) = lock.withLock { () -> (VokieQuicClient?, VokieWebSocketClient?) in
            let q = pendingQuic
            let w = pendingWss
            pendingQuic = nil
            pendingWss = nil
            return (q, w)
        }
        pq?.close()
        pw?.close()
    }

    private func enqueueOpusFramesLocked(_ frames: [Data]) {
        for frame in frames {
            if queuedOpusFrames.count >= Self.maxQueuedOpusFrames {
                queuedOpusFrames.removeFirst()
            }
            queuedOpusFrames.append(frame)
        }
    }

    private func encodeQuicFramesLocked(pcm: Data, encoder: VokieOpusFrameEncoder) -> [VokieQuicOpusFrame] {
        let chunks = quicPcmFramer.append(pcm)
        guard !chunks.isEmpty else { return [] }
        var payloads: [Data] = []
        for chunk in chunks {
            if let encoded = try? encoder.encode(pcm: chunk) {
                payloads.append(contentsOf: encoded)
            }
        }
        return appendQuicFramesLocked(payloads: payloads)
    }

    private func appendQuicFramesLocked(payloads: [Data]) -> [VokieQuicOpusFrame] {
        guard !payloads.isEmpty else { return [] }
        var out: [VokieQuicOpusFrame] = []
        out.reserveCapacity(payloads.count)
        for payload in payloads {
            let frame = VokieQuicOpusFrame(
                flags: 0,
                frameSamples: VokieQuicConstants.defaultFrameSamples,
                seq: quicNextSeq,
                sampleOffset: quicSampleOffset,
                opus: payload
            )
            quicNextSeq &+= 1
            quicSampleOffset &+= UInt32(VokiePcmFormat.samplesPerChunk)
            quicRing.store(frame)
            out.append(frame)
        }
        return out
    }

    private func drainWssOpusPreRollLocked() -> [Data] {
        guard audioFormat == .opus, let packetizer = opusPacketizer, !queuedOpusFrames.isEmpty else {
            return []
        }
        let frames = queuedOpusFrames
        queuedOpusFrames.removeAll(keepingCapacity: false)
        let prev = packetizer.framesPerPacket
        packetizer.framesPerPacket = VokieOpusPacketizer.preRollFramesPerPacket
        var packets = (try? packetizer.append(frames)) ?? []
        packets.append(contentsOf: (try? packetizer.flush()) ?? [])
        packetizer.framesPerPacket = prev
        return packets
    }

    private func handleInbound(text: String) {
        guard let msg = VokieRealtimeInboundParser.parse(text: text) else { return }
        switch msg {
        case .ready:
            var preRollFrames: [VokieQuicOpusFrame] = []
            var client: VokieQuicClient?
            var activeKind: VokieRealtimeTransportKind = .wss
            lock.lock()
            guard !cancelled else {
                lock.unlock()
                return
            }
            activeKind = transport
            if quicActive, let encoder = opusEncoder, let quic = quicClient {
                quicReady = true
                client = quic
                let preOpus = queuedOpusFrames
                queuedOpusFrames.removeAll(keepingCapacity: false)
                preRollFrames.append(contentsOf: appendQuicFramesLocked(payloads: preOpus))
                let prePcm = queuedPcm
                queuedPcm.removeAll(keepingCapacity: false)
                for chunk in prePcm {
                    preRollFrames.append(contentsOf: encodeQuicFramesLocked(pcm: chunk, encoder: encoder))
                }
            }
            lock.unlock()

            for f in preRollFrames {
                client?.sendDatagram(f.encoded())
            }
            onEvent?(.ready(activeKind))

        case .nack(let missingSeqs):
            let (quic, replay) = lock.withLock { () -> (VokieQuicClient?, [VokieQuicOpusFrame]) in
                guard !cancelled, quicActive else { return (nil, []) }
                return (quicClient, quicRing.frames(for: missingSeqs))
            }
            if !replay.isEmpty {
                quic?.sendBackfill(frames: replay)
            }

        case .partial(let id, let partialText):
            guard lock.withLock({ !cancelled }) else { return }
            onEvent?(.partial(id: id, text: partialText))

        case .final(let seg):
            guard lock.withLock({ !cancelled }) else { return }
            onEvent?(.final(seg))

        case .error(let code, let message):
            let combined = [code, message].compactMap { $0 }.joined(separator: ": ")
            if let code, ["access_denied", "credential_invalid", "unauthorized", "auth_timeout"].contains(code.lowercased()) {
                VokieCredentialProvider.shared.invalidate()
            }
            let callback = lock.withLock { () -> ((Event) -> Void)? in
                guard !cancelled else { return nil }
                cancelled = true
                return onEvent
            }
            callback?(.serverError(combined))

        case .done:
            handleDisconnect(reason: "server_done")

        case .preRollAck, .refined, .unknown:
            break
        }
    }

    private func handleDisconnect(reason: String?) {
        let callback = lock.withLock { () -> ((Event) -> Void)? in
            guard !cancelled else { return nil }
            cancelled = true
            return onEvent
        }
        callback?(.transportClosed(reason))
    }
}

// MARK: - Continuous Vokie ASR Stream Supervisor (Reconnect Backoff + Stall Watchdog)

final class VokieContinuousAsrManager: @unchecked Sendable {
    private static let retryDelaysMs: [Int] = [1_500, 3_000, 6_000, 12_000, 24_000, 30_000]
    private static let voicedRmsThreshold: Float = 50.0 / 32_768.0
    private static let stallVoicedMsThreshold: Int = 30_000

    var onTranscript: ((String, Bool) -> Void)?
    var onStatusChange: ((String) -> Void)?

    private let lock = NSLock()
    private var running = false
    private var generation: UInt64 = 0
    private var activeDeviceLabel: String = "默认麦克风"
    private var currentSession: VokieRealtimeSession?
    private var supervisorTask: Task<Void, Never>?
    private var slicer = VokieUtteranceSlicer()
    private var reconnectAttempt = 0
    private var voicedMsSinceOutput = 0
    private var activeTransportSummary: String = ""
    private var runtimeModelOverride: String? = nil

    static func serializeHotwords(_ terms: [String], limit: Int) -> String {
        let cleaned = terms
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        return Array(cleaned.prefix(max(0, limit))).joined(separator: "、")
    }

    static func pcmRms(_ pcm16: Data) -> Float {
        let samples = pcm16.count / 2
        guard samples > 0 else { return 0 }
        var sum: Double = 0
        pcm16.withUnsafeBytes { raw in
            let buf = raw.bindMemory(to: Int16.self)
            for i in 0..<samples {
                let s = Double(buf[i])
                sum += s * s
            }
        }
        return Float((sum / Double(samples)).squareRoot() / 32_768.0)
    }

    func start(deviceName: String) {
        let gen: UInt64 = lock.withLock {
            running = true
            generation &+= 1
            activeDeviceLabel = deviceName
            slicer.resetAll()
            reconnectAttempt = 0
            voicedMsSinceOutput = 0
            supervisorTask?.cancel()
            currentSession?.cancel()
            currentSession = nil
            return generation
        }
        launchSessionLoop(generation: gen, initialDelayMs: 0)
    }

    func updateDeviceName(_ deviceName: String) {
        let statusMsg: String? = lock.withLock {
            activeDeviceLabel = deviceName
            guard running, !activeTransportSummary.isEmpty else { return nil }
            return "Vokie ASR 已就绪 (\(activeTransportSummary) · \(deviceName))"
        }
        if let statusMsg {
            onStatusChange?(statusMsg)
        }
    }

    func stop() {
        let (oldTask, oldSession) = lock.withLock { () -> (Task<Void, Never>?, VokieRealtimeSession?) in
            running = false
            generation &+= 1
            let t = supervisorTask
            let s = currentSession
            supervisorTask = nil
            currentSession = nil
            activeTransportSummary = ""
            slicer.resetAll()
            voicedMsSinceOutput = 0
            return (t, s)
        }
        oldTask?.cancel()
        oldSession?.cancel()
    }

    func commitUtterance() {
        lock.withLock {
            slicer.commitUtterance()
        }
    }

    func prepareFinalize() {
        let session = lock.withLock { currentSession }
        session?.flushPendingAudio()
    }

    func send(pcm16: Data) {
        guard !pcm16.isEmpty else { return }
        let rms = Self.pcmRms(pcm16)
        let durMs = Int((Double(pcm16.count / 2) / Double(VokiePcmFormat.sampleRate)) * 1000.0)

        var sessionToFeed: VokieRealtimeSession?
        var stallReconnectGen: UInt64?

        lock.lock()
        guard running else {
            lock.unlock()
            return
        }
        sessionToFeed = currentSession
        if sessionToFeed != nil && rms >= Self.voicedRmsThreshold && durMs > 0 {
            voicedMsSinceOutput += durMs
            if voicedMsSinceOutput >= Self.stallVoicedMsThreshold {
                voicedMsSinceOutput = 0
                generation &+= 1
                stallReconnectGen = generation
                slicer.noteTransportReconnect()
            }
        }
        lock.unlock()

        if let stallGen = stallReconnectGen {
            fputs("[VokieASR] Voiced stall watchdog triggered (30s without captions); rebuilding session...\n", stderr)
            sessionToFeed?.cancel()
            launchSessionLoop(generation: stallGen, initialDelayMs: 300)
            return
        }
        sessionToFeed?.send(pcm: pcm16)
    }

    private func launchSessionLoop(generation gen: UInt64, initialDelayMs: Int) {
        let task = Task.detached { [weak self] in
            if initialDelayMs > 0 {
                try? await Task.sleep(nanoseconds: UInt64(initialDelayMs) * 1_000_000)
            }
            guard !Task.isCancelled, let self else { return }
            await self.connectOnce(generation: gen)
        }
        lock.withLock {
            if running && generation == gen {
                supervisorTask = task
            } else {
                task.cancel()
            }
        }
    }

    private func connectOnce(generation gen: UInt64) async {
        guard lock.withLock({ running && generation == gen }) else { return }

        var config = VokieAsrConfigResolver.resolve()
        if let overrideModel = lock.withLock({ runtimeModelOverride }) {
            config.model = overrideModel
        }
        let hotwords = Self.serializeHotwords(
            SpeechContextCatalog.contextualStrings(),
            limit: config.hotwordLimit
        )
        let session = VokieRealtimeSession(config: config, hotwords: hotwords)

        session.onEvent = { [weak self, weak session] event in
            guard let self, let session else { return }
            self.handleSessionEvent(event, from: session, generation: gen)
        }

        let installed = lock.withLock { () -> Bool in
            guard running && generation == gen else { return false }
            currentSession?.cancel()
            currentSession = session
            return true
        }
        guard installed else {
            session.cancel()
            return
        }

        do {
            try await session.connect()
        } catch is CancellationError {
            return
        } catch {
            session.cancel()
            scheduleReconnectAfterFailure(generation: gen, error: error)
        }
    }

    private func handleSessionEvent(
        _ event: VokieRealtimeSession.Event,
        from session: VokieRealtimeSession,
        generation gen: UInt64
    ) {
        switch event {
        case .ready(let transportKind):
            let protoLabel = "\(transportKind.rawValue.uppercased())·\(session.activeAudioFormat.rawValue.uppercased())"
            let statusMsg: String? = lock.withLock {
                guard running && generation == gen && currentSession === session else { return nil }
                reconnectAttempt = 0
                voicedMsSinceOutput = 0
                activeTransportSummary = protoLabel
                return "Vokie ASR 已就绪 (\(protoLabel) · \(activeDeviceLabel))"
            }
            if let statusMsg {
                onStatusChange?(statusMsg)
            }

        case .partial(let id, let text):
            let emitted: (text: String, isFinal: Bool)? = lock.withLock {
                guard running && generation == gen && currentSession === session else { return nil }
                reconnectAttempt = 0
                voicedMsSinceOutput = 0
                return slicer.applyPartial(id: id, text: text)
            }
            if let emitted {
                onTranscript?(emitted.text, emitted.isFinal)
            }

        case .final(let seg):
            let emitted: (text: String, isFinal: Bool)? = lock.withLock {
                guard running && generation == gen && currentSession === session else { return nil }
                reconnectAttempt = 0
                voicedMsSinceOutput = 0
                return slicer.applyFinal(seg)
            }
            if let emitted {
                onTranscript?(emitted.text, emitted.isFinal)
            }

        case .serverError(let detail):
            fputs("[VokieASR] Server error: \(detail)\n", stderr)
            let isPlanMismatch = detail.lowercased().contains("model_not_in_plan")
            let (nextGen, switchedToFallback): (UInt64?, Bool) = lock.withLock {
                guard running && generation == gen && currentSession === session else { return (nil, false) }
                currentSession = nil
                activeTransportSummary = ""
                var didSwitch = false
                if isPlanMismatch && runtimeModelOverride != VokieGatewayDefaults.defaultFallbackModel {
                    runtimeModelOverride = VokieGatewayDefaults.defaultFallbackModel
                    reconnectAttempt = 0
                    didSwitch = true
                }
                slicer.noteTransportReconnect()
                generation &+= 1
                return (generation, didSwitch)
            }
            session.cancel()
            guard let nextGen else { return }
            if switchedToFallback {
                fputs("[VokieASR] Plan does not include streaming model; auto-switching to \(VokieGatewayDefaults.defaultFallbackModel)\n", stderr)
                launchSessionLoop(generation: nextGen, initialDelayMs: 100)
                return
            }
            onStatusChange?("Vokie ASR 服务异常 (\(detail))，重连中...")
            let delay = nextBackoffMs()
            launchSessionLoop(generation: nextGen, initialDelayMs: delay)

        case .transportClosed(let reason):
            let nextGen: UInt64? = lock.withLock {
                guard running && generation == gen && currentSession === session else { return nil }
                currentSession = nil
                activeTransportSummary = ""
                slicer.noteTransportReconnect()
                generation &+= 1
                return generation
            }
            session.cancel()
            guard let nextGen else { return }
            if let reason, !reason.isEmpty, reason != "server_done" {
                fputs("[VokieASR] Transport closed (\(reason)); reconnecting...\n", stderr)
            }
            let delay = (reason == "server_done") ? 200 : nextBackoffMs()
            launchSessionLoop(generation: nextGen, initialDelayMs: delay)
        }
    }

    private func scheduleReconnectAfterFailure(generation gen: UInt64, error: Error) {
        let isLoginReq = (error as? VokieAsrAuthError) == .loginRequired
        let (nextGen, delayMs): (UInt64?, Int) = lock.withLock {
            guard running && generation == gen else { return (nil, 0) }
            currentSession = nil
            activeTransportSummary = ""
            reconnectAttempt += 1
            let idx = max(0, min(reconnectAttempt - 1, Self.retryDelaysMs.count - 1))
            let delay = isLoginReq ? 5_000 : Self.retryDelaysMs[idx]
            generation &+= 1
            return (generation, delay)
        }
        guard let nextGen else { return }
        if isLoginReq {
            onStatusChange?(error.localizedDescription)
        } else {
            fputs("[VokieASR] Connect error: \(error.localizedDescription); retrying in \(delayMs)ms\n", stderr)
            onStatusChange?("Vokie ASR 连接重试中 (\(error.localizedDescription))")
        }
        launchSessionLoop(generation: nextGen, initialDelayMs: delayMs)
    }

    private func nextBackoffMs() -> Int {
        lock.withLock {
            reconnectAttempt += 1
            let idx = max(0, min(reconnectAttempt - 1, Self.retryDelaysMs.count - 1))
            return Self.retryDelaysMs[idx]
        }
    }
}
