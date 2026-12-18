import AudioToolbox
import Foundation
import Network

// MARK: - 16 kHz Mono Int16 PCM Constants

enum VokiePcmFormat {
    static let sampleRate: Int = 16_000
    static let channels: Int = 1
    static let bytesPerSample: Int = 2
    /// 20 ms at 16 kHz = 320 samples = 640 bytes.
    static let samplesPerChunk: Int = 320
    static let chunkBytes: Int = samplesPerChunk * bytesPerSample
}

// MARK: - Audio Transport Format

enum VokieAudioTransportFormat: String, Sendable, Equatable {
    case pcm
    case opus

    static let opusPacketProtocol = VokieVopuPacketCodec.packetProtocol

    static func fromEnvironment(_ env: [String: String]) -> VokieAudioTransportFormat {
        let raw = (env["VOKIE_ASR_AUDIO_FORMAT"] ?? env["VOKIE_REALTIME_AUDIO_FORMAT"])?
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        return raw == VokieAudioTransportFormat.pcm.rawValue ? .pcm : .opus
    }
}

// MARK: - RFC 6716 Opus TOC Parser & VOPU (opus-frames-v1) Codec for WSS Fallback

enum VokieOpusTocParser {
    static let maxSamples16kPerPacket = 1_920
    static let maxFramesPerPacket = 48

    enum ParseError: Error, Equatable, LocalizedError {
        case emptyPacket
        case truncatedFrameCount
        case invalidFrameCount(Int)
        case samplesExceeded(Int)

        var errorDescription: String? {
            switch self {
            case .emptyPacket:
                return "Opus packet is empty"
            case .truncatedFrameCount:
                return "Opus packet is too short to carry its frame count"
            case .invalidFrameCount(let count):
                return "Opus packet frame count \(count) is out of range"
            case .samplesExceeded(let samples):
                return "Opus packet covers \(samples) samples, above the 120 ms limit"
            }
        }
    }

    static func frameSamples16k(config: Int) -> Int {
        switch config {
        case 0..<12:
            return [160, 320, 640, 960][config & 0x03]
        case 12..<16:
            return [160, 320][config & 0x01]
        default:
            return [40, 80, 160, 320][config & 0x03]
        }
    }

    static func samples16k(in packet: Data) throws -> Int {
        guard let toc = packet.first else { throw ParseError.emptyPacket }
        let config = Int((toc >> 3) & 0x1F)
        let code = toc & 0x03

        let frameCount: Int
        switch code {
        case 0:
            frameCount = 1
        case 1, 2:
            frameCount = 2
        default:
            guard packet.count >= 2 else { throw ParseError.truncatedFrameCount }
            frameCount = Int(packet[packet.startIndex + 1] & 0x3F)
            guard frameCount >= 1, frameCount <= maxFramesPerPacket else {
                throw ParseError.invalidFrameCount(frameCount)
            }
        }

        let samples = frameSamples16k(config: config) * frameCount
        guard samples <= maxSamples16kPerPacket else {
            throw ParseError.samplesExceeded(samples)
        }
        return samples
    }
}

struct VokieVopuPacket: Sendable, Equatable {
    var version: UInt8 = VokieVopuPacketCodec.version
    var frames: [Data]
    var startSample: UInt64?
    var endSample: UInt64?
    var sampleCount: Int
}

enum VokieVopuPacketCodec {
    static let packetProtocol = "opus-frames-v1"
    static let magic: [UInt8] = [0x56, 0x4F, 0x50, 0x55]  // "VOPU"
    static let version: UInt8 = 1
    static let headerBytes = 26
    static let timelineFlag: UInt8 = 0x01
    static let maxFramesPerPacket = 25
    static let maxPacketBytes = 32_768
    static let maxFrameBytes = Int(UInt16.max)

    enum CodecError: Error, Equatable, LocalizedError {
        case invalidFrameCount(Int)
        case emptyFrame(index: Int)
        case frameTooLarge(index: Int, bytes: Int)
        case invalidFrame(index: Int, reason: VokieOpusTocParser.ParseError)
        case packetTooLarge(Int)
        case malformedPacket(String)

        var errorDescription: String? {
            switch self {
            case .invalidFrameCount(let c): return "VOPU invalid frame count \(c)"
            case .emptyFrame(let i): return "VOPU empty frame \(i)"
            case .frameTooLarge(let i, let b): return "VOPU frame \(i) too large (\(b))"
            case .invalidFrame(let i, let r): return "VOPU frame \(i) invalid: \(r.localizedDescription)"
            case .packetTooLarge(let b): return "VOPU packet too large (\(b))"
            case .malformedPacket(let msg): return "VOPU malformed: \(msg)"
            }
        }
    }

    static func encode(frames: [Data], startSample: UInt64? = nil) throws -> Data {
        guard frames.count >= 1, frames.count <= maxFramesPerPacket else {
            throw CodecError.invalidFrameCount(frames.count)
        }
        var sampleCount = 0
        var bodyBytes = headerBytes
        for (index, frame) in frames.enumerated() {
            guard !frame.isEmpty else { throw CodecError.emptyFrame(index: index) }
            guard frame.count <= maxFrameBytes else {
                throw CodecError.frameTooLarge(index: index, bytes: frame.count)
            }
            do {
                sampleCount += try VokieOpusTocParser.samples16k(in: frame)
            } catch let err as VokieOpusTocParser.ParseError {
                throw CodecError.invalidFrame(index: index, reason: err)
            }
            bodyBytes += 2 + frame.count
            guard bodyBytes <= maxPacketBytes else {
                throw CodecError.packetTooLarge(bodyBytes)
            }
        }

        let endSample = startSample.map { $0 &+ UInt64(sampleCount) }
        var packet = Data(capacity: bodyBytes)
        packet.append(contentsOf: magic)
        packet.append(version)
        packet.append(startSample == nil ? 0 : timelineFlag)
        appendUInt16LE(UInt16(headerBytes), to: &packet)
        appendUInt64LE(startSample ?? 0, to: &packet)
        appendUInt64LE(endSample ?? 0, to: &packet)
        appendUInt16LE(UInt16(frames.count), to: &packet)
        for frame in frames {
            appendUInt16LE(UInt16(frame.count), to: &packet)
            packet.append(frame)
        }
        return packet
    }

    static func decode(_ data: Data) throws -> VokieVopuPacket {
        guard data.count >= headerBytes, data.count <= maxPacketBytes else {
            throw CodecError.malformedPacket("size \(data.count)")
        }
        guard data.prefix(4).elementsEqual(magic) else {
            throw CodecError.malformedPacket("bad magic")
        }
        let ver = data[data.startIndex + 4]
        guard ver == version else {
            throw CodecError.malformedPacket("version \(ver)")
        }
        let flags = data[data.startIndex + 5]
        let hdrSize = readUInt16LE(data, at: 6)
        guard Int(hdrSize) == headerBytes else {
            throw CodecError.malformedPacket("hdrSize \(hdrSize)")
        }
        let startSample = readUInt64LE(data, at: 8)
        let endSample = readUInt64LE(data, at: 16)
        let frameCount = Int(readUInt16LE(data, at: 24))
        guard frameCount >= 1, frameCount <= maxFramesPerPacket else {
            throw CodecError.invalidFrameCount(frameCount)
        }
        let hasTimeline = (flags & timelineFlag) != 0
        var offset = headerBytes
        var frames: [Data] = []
        frames.reserveCapacity(frameCount)
        var sampleCount = 0
        for idx in 0..<frameCount {
            guard offset + 2 <= data.count else {
                throw CodecError.malformedPacket("truncated len at \(idx)")
            }
            let len = Int(readUInt16LE(data, at: offset))
            offset += 2
            guard len >= 1, offset + len <= data.count else {
                throw CodecError.malformedPacket("truncated payload at \(idx)")
            }
            let frame = Data(data[(data.startIndex + offset)..<(data.startIndex + offset + len)])
            offset += len
            do {
                sampleCount += try VokieOpusTocParser.samples16k(in: frame)
            } catch let err as VokieOpusTocParser.ParseError {
                throw CodecError.invalidFrame(index: idx, reason: err)
            }
            frames.append(frame)
        }
        guard offset == data.count else {
            throw CodecError.malformedPacket("trailing bytes")
        }
        return VokieVopuPacket(
            version: ver,
            frames: frames,
            startSample: hasTimeline ? startSample : nil,
            endSample: hasTimeline ? endSample : nil,
            sampleCount: sampleCount
        )
    }

    private static func appendUInt16LE(_ value: UInt16, to data: inout Data) {
        data.append(UInt8(value & 0xFF))
        data.append(UInt8((value >> 8) & 0xFF))
    }

    private static func appendUInt64LE(_ value: UInt64, to data: inout Data) {
        for shift in stride(from: 0, through: 56, by: 8) {
            data.append(UInt8((value >> UInt64(shift)) & 0xFF))
        }
    }

    private static func readUInt16LE(_ data: Data, at offset: Int) -> UInt16 {
        let low = UInt16(data[data.startIndex + offset])
        let high = UInt16(data[data.startIndex + offset + 1])
        return low | (high << 8)
    }

    private static func readUInt64LE(_ data: Data, at offset: Int) -> UInt64 {
        var value: UInt64 = 0
        for i in 0..<8 {
            value |= UInt64(data[data.startIndex + offset + i]) << UInt64(i * 8)
        }
        return value
    }
}

// MARK: - AudioToolbox 16 kHz Mono 20 ms Opus Stream Encoder

final class VokieOpusStreamEncoder {
    static let sampleRate = VokiePcmFormat.sampleRate
    static let frameSamples = VokiePcmFormat.samplesPerChunk
    static let frameBytes = VokiePcmFormat.chunkBytes
    static let defaultBitrate: UInt32 = 32_000
    private static let fallbackLeadingFrames = 104

    enum EncoderError: Error, Equatable, LocalizedError {
        case converterCreationFailed(OSStatus)
        case bitrateRejected(OSStatus)
        case encodingFailed(OSStatus)

        var errorDescription: String? {
            switch self {
            case .converterCreationFailed(let s):
                return "AudioToolbox Opus encoder init failed (OSStatus \(s))"
            case .bitrateRejected(let s):
                return "AudioToolbox Opus encoder rejected bitrate (OSStatus \(s))"
            case .encodingFailed(let s):
                return "AudioToolbox Opus encode failed (OSStatus \(s))"
            }
        }
    }

    let bitrate: UInt32
    let leadingFrames: Int
    let flushFrameCount: Int
    private(set) var encodedFrameCount = 0
    private(set) var isFinished = false

    private let converter: AudioConverterRef
    private let outputCapacity: Int
    private let outputBuffer: UnsafeMutableRawPointer
    private var pending: [UInt8] = []

    init(bitrate: UInt32 = VokieOpusStreamEncoder.defaultBitrate) throws {
        var input = AudioStreamBasicDescription(
            mSampleRate: Float64(Self.sampleRate),
            mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kLinearPCMFormatFlagIsSignedInteger | kLinearPCMFormatFlagIsPacked,
            mBytesPerPacket: UInt32(VokiePcmFormat.bytesPerSample),
            mFramesPerPacket: 1,
            mBytesPerFrame: UInt32(VokiePcmFormat.bytesPerSample),
            mChannelsPerFrame: UInt32(VokiePcmFormat.channels),
            mBitsPerChannel: 16,
            mReserved: 0
        )
        var output = AudioStreamBasicDescription(
            mSampleRate: Float64(Self.sampleRate),
            mFormatID: kAudioFormatOpus,
            mFormatFlags: 0,
            mBytesPerPacket: 0,
            mFramesPerPacket: UInt32(Self.frameSamples),
            mBytesPerFrame: 0,
            mChannelsPerFrame: UInt32(VokiePcmFormat.channels),
            mBitsPerChannel: 0,
            mReserved: 0
        )

        var reference: AudioConverterRef?
        let createStatus = AudioConverterNew(&input, &output, &reference)
        guard createStatus == noErr, let converter = reference else {
            throw EncoderError.converterCreationFailed(createStatus)
        }

        var target = bitrate
        let bitrateStatus = AudioConverterSetProperty(
            converter,
            kAudioConverterEncodeBitRate,
            UInt32(MemoryLayout<UInt32>.size),
            &target
        )
        guard bitrateStatus == noErr else {
            AudioConverterDispose(converter)
            throw EncoderError.bitrateRejected(bitrateStatus)
        }

        var primeInfo = AudioConverterPrimeInfo(leadingFrames: 0, trailingFrames: 0)
        var primeSize = UInt32(MemoryLayout<AudioConverterPrimeInfo>.size)
        let primeStatus = AudioConverterGetProperty(
            converter,
            kAudioConverterPrimeInfo,
            &primeSize,
            &primeInfo
        )
        let leadingFrames = (primeStatus == noErr && primeInfo.leadingFrames > 0)
            ? Int(primeInfo.leadingFrames)
            : Self.fallbackLeadingFrames

        var maxPacketSize: UInt32 = 0
        var propSize = UInt32(MemoryLayout<UInt32>.size)
        _ = AudioConverterGetProperty(
            converter,
            kAudioConverterPropertyMaximumOutputPacketSize,
            &propSize,
            &maxPacketSize
        )

        self.converter = converter
        self.bitrate = bitrate
        self.leadingFrames = leadingFrames
        self.flushFrameCount = max(1, (leadingFrames + Self.frameSamples - 1) / Self.frameSamples)
        self.outputCapacity = max(Int(maxPacketSize), 1_024)
        self.outputBuffer = UnsafeMutableRawPointer.allocate(
            byteCount: outputCapacity,
            alignment: 16
        )
    }

    deinit {
        AudioConverterDispose(converter)
        outputBuffer.deallocate()
    }

    @discardableResult
    func append(pcm16: Data) throws -> [Data] {
        guard !isFinished else { return [] }
        if !pcm16.isEmpty {
            pending.append(contentsOf: pcm16)
        }
        return try drainCompleteFrames()
    }

    func finish() throws -> [Data] {
        guard !isFinished else { return [] }
        isFinished = true
        var frames: [Data] = []
        if !pending.isEmpty {
            let remainder = pending.count % Self.frameBytes
            if remainder != 0 {
                pending.append(contentsOf: [UInt8](repeating: 0, count: Self.frameBytes - remainder))
            }
            frames.append(contentsOf: try drainCompleteFrames())
        }
        let silence = [UInt8](repeating: 0, count: Self.frameBytes)
        for _ in 0..<flushFrameCount {
            frames.append(contentsOf: try encodeFrame(silence))
        }
        pending.removeAll()
        return frames
    }

    private func drainCompleteFrames() throws -> [Data] {
        guard pending.count >= Self.frameBytes else { return [] }
        var frames: [Data] = []
        var consumed = 0
        while pending.count - consumed >= Self.frameBytes {
            let start = consumed
            let end = consumed + Self.frameBytes
            frames.append(contentsOf: try encodeFrame(Array(pending[start..<end])))
            consumed = end
        }
        if consumed > 0 {
            pending.removeFirst(consumed)
        }
        return frames
    }

    private func encodeFrame(_ pcm: [UInt8]) throws -> [Data] {
        let input = FrameInput(pcm: pcm)
        let userData = Unmanaged.passUnretained(input).toOpaque()
        var packets: [Data] = []
        while input.remainingFrames > 0 {
            var outputPackets: UInt32 = 1
            var packetDescription = AudioStreamPacketDescription()
            var buffers = AudioBufferList(
                mNumberBuffers: 1,
                mBuffers: AudioBuffer(
                    mNumberChannels: UInt32(VokiePcmFormat.channels),
                    mDataByteSize: UInt32(outputCapacity),
                    mData: outputBuffer
                )
            )
            let status = AudioConverterFillComplexBuffer(
                converter,
                Self.provideInput,
                userData,
                &outputPackets,
                &buffers,
                &packetDescription
            )
            if status != noErr {
                throw EncoderError.encodingFailed(status)
            }
            guard outputPackets > 0, packetDescription.mDataByteSize > 0 else {
                break
            }
            let offset = Int(packetDescription.mStartOffset)
            let byteSize = Int(packetDescription.mDataByteSize)
            guard offset >= 0, byteSize > 0, offset + byteSize <= outputCapacity else {
                throw EncoderError.encodingFailed(-1)
            }
            packets.append(Data(bytes: outputBuffer.advanced(by: offset), count: byteSize))
            encodedFrameCount += 1
        }
        return packets
    }

    private final class FrameInput {
        let buffer: UnsafeMutableRawPointer
        let totalFrames: Int
        let bytesPerFrame = VokiePcmFormat.bytesPerSample
        var consumedFrames = 0

        init(pcm: [UInt8]) {
            totalFrames = pcm.count / bytesPerFrame
            buffer = UnsafeMutableRawPointer.allocate(byteCount: max(1, pcm.count), alignment: 16)
            if !pcm.isEmpty {
                pcm.withUnsafeBytes { raw in
                    if let base = raw.baseAddress {
                        buffer.copyMemory(from: base, byteCount: pcm.count)
                    }
                }
            }
        }

        deinit {
            buffer.deallocate()
        }

        var remainingFrames: Int { totalFrames - consumedFrames }
    }

    private static let provideInput: AudioConverterComplexInputDataProc = {
        _, packetCount, data, _, userData in
        guard let userData else {
            packetCount.pointee = 0
            return noErr
        }
        let input = Unmanaged<FrameInput>.fromOpaque(userData).takeUnretainedValue()
        let remaining = input.remainingFrames
        guard remaining > 0 else {
            packetCount.pointee = 0
            data.pointee.mNumberBuffers = 1
            data.pointee.mBuffers.mData = nil
            data.pointee.mBuffers.mDataByteSize = 0
            return noErr
        }
        let frames = min(Int(packetCount.pointee), remaining)
        let byteCount = frames * input.bytesPerFrame
        let startByte = input.consumedFrames * input.bytesPerFrame
        input.consumedFrames += frames

        packetCount.pointee = UInt32(frames)
        data.pointee.mNumberBuffers = 1
        data.pointee.mBuffers.mNumberChannels = UInt32(VokiePcmFormat.channels)
        data.pointee.mBuffers.mDataByteSize = UInt32(byteCount)
        data.pointee.mBuffers.mData = UnsafeMutableRawPointer(
            mutating: UnsafeRawPointer(input.buffer).advanced(by: startByte)
        )
        return noErr
    }
}

/// Thread-safe 20 ms Opus frame encoder with process-wide availability cache.
final class VokieOpusFrameEncoder: @unchecked Sendable {
    static let frameBytes = VokiePcmFormat.chunkBytes

    private static let availabilityLock = NSLock()
    private static var cachedAvailability: Bool?

    private let lock = NSLock()
    private let encoder: VokieOpusStreamEncoder

    static func isAvailable() -> Bool {
        availabilityLock.lock()
        defer { availabilityLock.unlock() }
        if let cached = cachedAvailability { return cached }
        let ok: Bool
        do {
            let probe = try VokieOpusStreamEncoder()
            _ = try probe.append(pcm16: Data(count: frameBytes))
            ok = true
        } catch {
            ok = false
        }
        cachedAvailability = ok
        return ok
    }

    static func makeIfAvailable() -> VokieOpusFrameEncoder? {
        guard isAvailable() else { return nil }
        return try? VokieOpusFrameEncoder()
    }

    init(bitrate: UInt32 = VokieOpusStreamEncoder.defaultBitrate) throws {
        encoder = try VokieOpusStreamEncoder(bitrate: bitrate)
    }

    var encodedFrameCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return encoder.encodedFrameCount
    }

    func encode(pcm: Data) throws -> [Data] {
        lock.lock()
        defer { lock.unlock() }
        return try encoder.append(pcm16: pcm)
    }

    func finish() throws -> [Data] {
        lock.lock()
        defer { lock.unlock() }
        return try encoder.finish()
    }
}

/// Groups raw 20 ms Opus frames into `VOPU` packets for WSS fallback streaming.
final class VokieOpusPacketizer {
    static let realtimeFramesPerPacket = 2
    static let preRollFramesPerPacket = 5

    var framesPerPacket: Int
    private var buffered: [Data] = []
    private var timelineSample: UInt64?

    init(
        framesPerPacket: Int = VokieOpusPacketizer.realtimeFramesPerPacket,
        startSample: UInt64? = nil
    ) {
        self.framesPerPacket = min(max(1, framesPerPacket), VokieVopuPacketCodec.maxFramesPerPacket)
        self.timelineSample = startSample
    }

    func append(_ frames: [Data]) throws -> [Data] {
        var packets: [Data] = []
        for frame in frames {
            buffered.append(frame)
            if buffered.count >= framesPerPacket {
                packets.append(try emit(buffered))
                buffered.removeAll(keepingCapacity: true)
            }
        }
        return packets
    }

    func flush() throws -> [Data] {
        guard !buffered.isEmpty else { return [] }
        let pkt = try emit(buffered)
        buffered.removeAll(keepingCapacity: true)
        return [pkt]
    }

    private func emit(_ frames: [Data]) throws -> Data {
        let pkt = try VokieVopuPacketCodec.encode(frames: frames, startSample: timelineSample)
        if let start = timelineSample {
            let samples = try frames.reduce(0) { $0 + (try VokieOpusTocParser.samples16k(in: $1)) }
            timelineSample = start &+ UInt64(samples)
        }
        return pkt
    }
}

// MARK: - QUIC Datagram, Control Stream & Backfill Wire Protocol

enum VokieQuicConstants {
    static let alpn = "vokie-quic-v1"
    static let defaultPort: UInt16 = 443
    static let datagramVersion: UInt8 = 1
    static let frameHeaderBytes = 12
    static let maxDatagramFrameSize = 1_400
    static let defaultFrameSamples: UInt16 = 320
    static let allowedFrameSamples: [UInt16] = [40, 80, 160, 320, 640, 960]

    static let maxControlFrameBytes = 256 * 1_024
    static let controlLengthPrefixBytes = 4
    static let backfillLengthPrefixBytes = 2

    static let jitterMs = 60
    static let backfillEnabled = true
    static let backfillTimeoutMs = 1_500
    static let ringBufferCapacity = 500

    static let failureThreshold = 2
    static let cooldown: TimeInterval = 30 * 60
    static let connectTimeoutMs = 1_500
}

enum VokieQuicOpusFrameFlags {
    static let backfill: UInt8 = 0x01
    static let fec: UInt8 = 0x02
    static let supportedMask: UInt8 = 0x03
}

/// 12-byte big-endian QUIC Audio Datagram header + raw 20 ms Opus payload.
struct VokieQuicOpusFrame: Sendable, Equatable {
    var version: UInt8 = VokieQuicConstants.datagramVersion
    var flags: UInt8 = 0
    var frameSamples: UInt16 = VokieQuicConstants.defaultFrameSamples
    var seq: UInt32
    var sampleOffset: UInt32
    var opus: Data

    var byteCount: Int {
        VokieQuicConstants.frameHeaderBytes + opus.count
    }

    var isBackfill: Bool {
        (flags & VokieQuicOpusFrameFlags.backfill) != 0
    }

    func encoded() -> Data {
        var data = Data(capacity: byteCount)
        data.append(version)
        data.append(flags)
        VokieQuicBinary.appendUInt16BE(frameSamples, to: &data)
        VokieQuicBinary.appendUInt32BE(seq, to: &data)
        VokieQuicBinary.appendUInt32BE(sampleOffset, to: &data)
        data.append(opus)
        return data
    }

    static func decode(_ data: Data) throws -> VokieQuicOpusFrame {
        let hdr = VokieQuicConstants.frameHeaderBytes
        guard data.count > hdr, data.count <= VokieQuicConstants.maxDatagramFrameSize else {
            throw NSError(domain: "VokieQuicOpusFrame", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid QUIC datagram size \(data.count)"])
        }
        let ver = data[data.startIndex]
        let flags = data[data.startIndex + 1]
        guard ver == VokieQuicConstants.datagramVersion,
              (flags & ~VokieQuicOpusFrameFlags.supportedMask) == 0 else {
            throw NSError(domain: "VokieQuicOpusFrame", code: 2, userInfo: [NSLocalizedDescriptionKey: "Unsupported QUIC datagram header"])
        }
        let frameSamples = VokieQuicBinary.readUInt16BE(data, at: 2)
        guard VokieQuicConstants.allowedFrameSamples.contains(frameSamples) else {
            throw NSError(domain: "VokieQuicOpusFrame", code: 3, userInfo: [NSLocalizedDescriptionKey: "Invalid frame_samples \(frameSamples)"])
        }
        let seq = VokieQuicBinary.readUInt32BE(data, at: 4)
        let sampleOffset = VokieQuicBinary.readUInt32BE(data, at: 8)
        let opus = Data(data.dropFirst(hdr))
        return VokieQuicOpusFrame(
            version: ver,
            flags: flags,
            frameSamples: frameSamples,
            seq: seq,
            sampleOffset: sampleOffset,
            opus: opus
        )
    }
}

enum VokieQuicBinary {
    static func appendUInt16BE(_ value: UInt16, to data: inout Data) {
        data.append(UInt8((value >> 8) & 0xFF))
        data.append(UInt8(value & 0xFF))
    }

    static func appendUInt32BE(_ value: UInt32, to data: inout Data) {
        for shift in stride(from: 24, through: 0, by: -8) {
            data.append(UInt8((value >> UInt32(shift)) & 0xFF))
        }
    }

    static func readUInt16BE(_ data: Data, at offset: Int) -> UInt16 {
        let hi = UInt16(data[data.startIndex + offset])
        let lo = UInt16(data[data.startIndex + offset + 1])
        return (hi << 8) | lo
    }

    static func readUInt32BE(_ data: Data, at offset: Int) -> UInt32 {
        var v: UInt32 = 0
        for i in 0..<4 {
            v = (v << 8) | UInt32(data[data.startIndex + offset + i])
        }
        return v
    }
}

/// Splits incoming 16 kHz Int16 PCM into exact 640-byte (20 ms) frames for QUIC Opus encoding.
struct VokieQuicPcmFramer: Sendable {
    static let frameBytes = VokiePcmFormat.chunkBytes
    private var buffer: [UInt8] = []

    mutating func append(_ pcm: Data) -> [Data] {
        guard !pcm.isEmpty else { return [] }
        buffer.append(contentsOf: pcm)
        guard buffer.count >= Self.frameBytes else { return [] }
        var frames: [Data] = []
        var consumed = 0
        while buffer.count - consumed >= Self.frameBytes {
            frames.append(Data(buffer[consumed..<(consumed + Self.frameBytes)]))
            consumed += Self.frameBytes
        }
        if consumed > 0 {
            buffer.removeFirst(consumed)
        }
        return frames
    }

    mutating func reset() {
        buffer.removeAll(keepingCapacity: false)
    }
}

/// QUIC Control Stream framing: `uint32_be` length prefix + UTF-8 JSON.
enum VokieQuicControlFraming {
    static func frame(_ payload: Data) throws -> Data {
        guard !payload.isEmpty, payload.count <= VokieQuicConstants.maxControlFrameBytes else {
            throw NSError(domain: "VokieQuicControlFraming", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid control frame size \(payload.count)"])
        }
        var out = Data(capacity: 4 + payload.count)
        VokieQuicBinary.appendUInt32BE(UInt32(payload.count), to: &out)
        out.append(payload)
        return out
    }
}

struct VokieQuicControlStreamParser: Sendable {
    private var buffer: [UInt8] = []

    mutating func append(_ data: Data) throws -> [Data] {
        guard !data.isEmpty else { return [] }
        buffer.append(contentsOf: data)
        var messages: [Data] = []
        let prefixBytes = VokieQuicConstants.controlLengthPrefixBytes
        while buffer.count >= prefixBytes {
            var length: UInt32 = 0
            for idx in 0..<prefixBytes {
                length = (length << 8) | UInt32(buffer[idx])
            }
            guard length > 0, Int(length) <= VokieQuicConstants.maxControlFrameBytes else {
                throw NSError(domain: "VokieQuicControlStreamParser", code: 1, userInfo: [NSLocalizedDescriptionKey: "Invalid QUIC control frame length \(length)"])
            }
            let total = prefixBytes + Int(length)
            guard buffer.count >= total else { break }
            messages.append(Data(buffer[prefixBytes..<total]))
            buffer.removeFirst(total)
        }
        return messages
    }

    mutating func removeAll() {
        buffer.removeAll(keepingCapacity: false)
    }
}

/// QUIC Backfill Stream framing: `uint16_be` length prefix + 12-byte datagram header (`flags |= 0x01`) + Opus.
enum VokieQuicBackfillFraming {
    static func encode(_ frame: VokieQuicOpusFrame) throws -> Data {
        var marked = frame
        marked.flags |= VokieQuicOpusFrameFlags.backfill
        let body = marked.encoded()
        guard body.count <= Int(UInt16.max) else {
            throw NSError(domain: "VokieQuicBackfillFraming", code: 1, userInfo: [NSLocalizedDescriptionKey: "Backfill frame too large"])
        }
        var out = Data(capacity: 2 + body.count)
        VokieQuicBinary.appendUInt16BE(UInt16(body.count), to: &out)
        out.append(body)
        return out
    }

    static func decode(_ data: Data) throws -> VokieQuicOpusFrame {
        guard data.count >= 2 else {
            throw NSError(domain: "VokieQuicBackfillFraming", code: 2, userInfo: [NSLocalizedDescriptionKey: "Missing backfill prefix"])
        }
        let len = Int(VokieQuicBinary.readUInt16BE(data, at: 0))
        guard data.count == 2 + len else {
            throw NSError(domain: "VokieQuicBackfillFraming", code: 3, userInfo: [NSLocalizedDescriptionKey: "Backfill length mismatch"])
        }
        let decoded = try VokieQuicOpusFrame.decode(Data(data.dropFirst(2)))
        guard decoded.isBackfill else {
            throw NSError(domain: "VokieQuicBackfillFraming", code: 4, userInfo: [NSLocalizedDescriptionKey: "Backfill flag missing"])
        }
        return decoded
    }
}

/// Ring buffer of recent 500 QUIC Opus frames (~10s) for `nack` retransmission.
struct VokieQuicOpusRingBuffer: Sendable {
    let capacity: Int
    private var frames: [UInt32: VokieQuicOpusFrame] = [:]
    private var order: [UInt32] = []

    init(capacity: Int = VokieQuicConstants.ringBufferCapacity) {
        self.capacity = max(1, capacity)
    }

    var count: Int { frames.count }

    mutating func store(_ frame: VokieQuicOpusFrame) {
        if frames[frame.seq] == nil {
            order.append(frame.seq)
        }
        frames[frame.seq] = frame
        while order.count > capacity {
            let evicted = order.removeFirst()
            frames.removeValue(forKey: evicted)
        }
    }

    func frames(for seqs: [UInt32]) -> [VokieQuicOpusFrame] {
        var result: [VokieQuicOpusFrame] = []
        result.reserveCapacity(seqs.count)
        var seen = Set<UInt32>()
        for seq in seqs where seen.insert(seq).inserted {
            if let frame = frames[seq] {
                result.append(frame)
            }
        }
        return result
    }

    mutating func removeAll() {
        frames.removeAll(keepingCapacity: false)
        order.removeAll(keepingCapacity: false)
    }
}

// MARK: - Network Path Watcher & QUIC Negative Cache

final class VokieNetworkPathWatcher: @unchecked Sendable {
    static let shared = VokieNetworkPathWatcher()

    private let lock = NSLock()
    private let monitor = NWPathMonitor()
    private var currentSignature = "unknown"
    private var currentSatisfied = true

    init() {
        monitor.pathUpdateHandler = { [weak self] path in
            self?.apply(path)
        }
        monitor.start(queue: DispatchQueue(label: "skydive.vokie.netpath"))
    }

    var signature: String {
        lock.lock()
        defer { lock.unlock() }
        return currentSignature
    }

    var isOnline: Bool {
        lock.lock()
        defer { lock.unlock() }
        return currentSatisfied
    }

    private func apply(_ path: NWPath) {
        let interfaces = path.availableInterfaces
            .map { String(describing: $0.type) }
            .sorted()
            .joined(separator: ",")
        let satisfied = (path.status != .unsatisfied)
        let status = path.status == .satisfied ? "up" : "down"
        let sig = "\(status)|\(interfaces)|exp=\(path.isExpensive)|con=\(path.isConstrained)"
        lock.lock()
        currentSignature = sig
        currentSatisfied = satisfied
        lock.unlock()
    }
}

final class VokieQuicFallbackCooldownStore: @unchecked Sendable {
    static let shared = VokieQuicFallbackCooldownStore()

    private let lock = NSLock()
    private var networkKey: String?
    private var consecutiveFailures = 0
    private var cooldownUntil: Date?

    func isCoolingDown(networkKey key: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        noteNetworkLocked(key)
        guard let until = cooldownUntil else { return false }
        return Date() < until
    }

    @discardableResult
    func recordFailure(networkKey key: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        noteNetworkLocked(key)
        cooldownUntil = nil
        consecutiveFailures += 1
        guard consecutiveFailures >= VokieQuicConstants.failureThreshold else {
            return false
        }
        consecutiveFailures = 0
        cooldownUntil = Date().addingTimeInterval(VokieQuicConstants.cooldown)
        return true
    }

    func recordSuccess(networkKey key: String) {
        lock.lock()
        defer { lock.unlock() }
        noteNetworkLocked(key)
        consecutiveFailures = 0
        cooldownUntil = nil
    }

    private func noteNetworkLocked(_ key: String) {
        guard key != networkKey else { return }
        networkKey = key
        consecutiveFailures = 0
        cooldownUntil = nil
    }
}
