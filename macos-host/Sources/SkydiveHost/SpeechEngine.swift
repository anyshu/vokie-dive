import AVFoundation
import CoreMedia
import Foundation
import Speech

final class SpeechEngine: @unchecked Sendable {
    var onTranscript: ((String, Bool) -> Void)?
    var onAudioPacket160ms: ((Data) -> Void)?
    var onStatusChange: ((String) -> Void)?

    private let engine = AVAudioEngine()
    private var analyzer: SpeechAnalyzer?
    private var transcriber: SpeechTranscriber?
    private var inputContinuation: AsyncStream<AnalyzerInput>.Continuation?
    private var speechConverter: AnalyzerInputConverter?
    private var pcmConverter: AVAudioConverter?
    private let targetPCMFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16,
        sampleRate: 16000,
        channels: 1,
        interleaved: true
    )!

    private struct TranscriptSegment {
        let start: Double
        let end: Double
        let text: String
        let isFinal: Bool
    }

    private let stateLock = NSLock()
    private var segments: [TranscriptSegment] = []
    private var cutoffEndSec: Double = 0.0
    private var latestSeenEndSec: Double = 0.0
    private var pcmAccumulator = Data()
    private var isMuted = false
    private var isRunning = false
    private(set) var isAECEnabled = false
    private var configObserver: NSObjectProtocol?
    private var configRestartWorkItem: DispatchWorkItem?

    func hasMicrophonePermission() -> Bool {
        return AVCaptureDevice.authorizationStatus(for: .audio) == .authorized
    }

    func requestMicrophonePermission() async -> Bool {
        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        switch status {
        case .authorized:
            return true
        case .notDetermined:
            return await AVCaptureDevice.requestAccess(for: .audio)
        default:
            return false
        }
    }

    static func checkAvailability() async -> (available: Bool, localeID: String, assetStatus: String) {
        let available = SpeechTranscriber.isAvailable
        let desired = Locale(identifier: "zh-CN")
        let resolved = await SpeechTranscriber.supportedLocale(equivalentTo: desired) ?? desired
        let transcriber = SpeechTranscriber(locale: resolved, preset: .progressiveTranscription)
        let status = await AssetInventory.status(forModules: [transcriber])
        let statusStr: String
        switch status {
        case .installed: statusStr = "installed"
        case .supported: statusStr = "supported"
        case .downloading: statusStr = "downloading"
        case .unsupported: statusStr = "unsupported"
        @unknown default: statusStr = "unknown"
        }
        return (available, resolved.identifier, statusStr)
    }

    func setMuted(_ muted: Bool) {
        stateLock.lock()
        isMuted = muted
        stateLock.unlock()
    }

    func commitUtterance() {
        stateLock.lock()
        cutoffEndSec = latestSeenEndSec
        segments.removeAll()
        stateLock.unlock()
    }

    private func configureVoiceProcessingIfSupported(on inputNode: AVAudioInputNode) {
        guard ProcessInfo.processInfo.environment["SKYDIVE_AEC"] != "0" else {
            isAECEnabled = false
            return
        }
        do {
            try inputNode.setVoiceProcessingEnabled(true)
            inputNode.voiceProcessingOtherAudioDuckingConfiguration = AVAudioVoiceProcessingOtherAudioDuckingConfiguration(
                enableAdvancedDucking: false,
                duckingLevel: .min
            )
            isAECEnabled = true
        } catch {
            isAECEnabled = false
            fputs("[SpeechEngine] VoiceProcessing AEC unsupported on current device: \(error.localizedDescription)\n", stderr)
        }
    }

    func start() async throws {
        guard !isRunning else { return }
        guard SpeechTranscriber.isAvailable else {
            throw NSError(domain: "SpeechEngine", code: 1, userInfo: [NSLocalizedDescriptionKey: "SpeechTranscriber unavailable"])
        }

        let desired = Locale(identifier: "zh-CN")
        let locale = await SpeechTranscriber.supportedLocale(equivalentTo: desired) ?? desired
        let transcriber = SpeechTranscriber(locale: locale, preset: .progressiveTranscription)
        self.transcriber = transcriber

        let status = await AssetInventory.status(forModules: [transcriber])
        if status == .supported || status == .downloading {
            onStatusChange?("正在准备本地语音模型(\(locale.identifier))...")
            if let req = try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) {
                try await req.downloadAndInstall()
            }
        } else if status == .unsupported {
            throw NSError(domain: "SpeechEngine", code: 2, userInfo: [NSLocalizedDescriptionKey: "Locale \(locale.identifier) unsupported"])
        }

        let converter = try await AnalyzerInputConverter.converter(compatibleWith: [transcriber])
        self.speechConverter = converter

        let (stream, continuation) = AsyncStream<AnalyzerInput>.makeStream()
        self.inputContinuation = continuation

        let analyzer = SpeechAnalyzer(modules: [transcriber])
        self.analyzer = analyzer

        Task.detached { [weak self] in
            do {
                try await analyzer.start(inputSequence: stream)
            } catch {
                fputs("[SpeechEngine] SpeechAnalyzer start error: \(error)\n", stderr)
                self?.onStatusChange?("ASR 错误: \(error.localizedDescription)")
            }
        }

        Task.detached { [weak self] in
            do {
                for try await result in transcriber.results {
                    self?.handleTranscriberResult(result)
                }
            } catch {
                fputs("[SpeechEngine] transcriber.results error: \(error)\n", stderr)
            }
        }

        let inputNode = engine.inputNode
        configureVoiceProcessingIfSupported(on: inputNode)
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0 else {
            throw NSError(domain: "SpeechEngine", code: 3, userInfo: [NSLocalizedDescriptionKey: "Invalid audio input format"])
        }
        guard let pcmConv = AVAudioConverter(from: hwFormat, to: targetPCMFormat) else {
            throw NSError(domain: "SpeechEngine", code: 4, userInfo: [NSLocalizedDescriptionKey: "Cannot create PCM converter"])
        }
        self.pcmConverter = pcmConv

        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 2048, format: hwFormat) { [weak self] buffer, when in
            self?.processAudioBuffer(buffer, at: when)
        }

        if let prevObs = configObserver {
            NotificationCenter.default.removeObserver(prevObs)
        }
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: engine,
            queue: nil
        ) { [weak self] _ in
            self?.scheduleAudioReconfigure()
        }

        engine.prepare()
        try engine.start()
        isRunning = true
        onStatusChange?("本地语音已就绪")
    }

    private func scheduleAudioReconfigure() {
        stateLock.lock()
        let running = isRunning
        configRestartWorkItem?.cancel()
        guard running else {
            stateLock.unlock()
            return
        }
        let work = DispatchWorkItem { [weak self] in
            self?.reconfigureAudioInput()
        }
        configRestartWorkItem = work
        stateLock.unlock()
        DispatchQueue.global(qos: .userInitiated).asyncAfter(deadline: .now() + 0.35, execute: work)
    }

    private func reconfigureAudioInput() {
        stateLock.lock()
        let running = isRunning
        stateLock.unlock()
        guard running else { return }

        engine.stop()
        let inputNode = engine.inputNode
        inputNode.removeTap(onBus: 0)
        configureVoiceProcessingIfSupported(on: inputNode)
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0,
              let newConv = AVAudioConverter(from: hwFormat, to: targetPCMFormat) else {
            onStatusChange?("音频设备切换失败，请检查麦克风")
            return
        }
        stateLock.lock()
        self.pcmConverter = newConv
        stateLock.unlock()

        inputNode.installTap(onBus: 0, bufferSize: 2048, format: hwFormat) { [weak self] buffer, when in
            self?.processAudioBuffer(buffer, at: when)
        }
        engine.prepare()
        do {
            try engine.start()
            onStatusChange?("音频设备已切换，语音流已自动恢复")
        } catch {
            fputs("[SpeechEngine] Reconfigure restart failed: \(error)\n", stderr)
            onStatusChange?("音频恢复失败: \(error.localizedDescription)")
        }
    }

    func stop() {
        guard isRunning else { return }
        isRunning = false
        stateLock.lock()
        configRestartWorkItem?.cancel()
        configRestartWorkItem = nil
        stateLock.unlock()
        if let obs = configObserver {
            NotificationCenter.default.removeObserver(obs)
            configObserver = nil
        }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        inputContinuation?.finish()
    }

    private func handleTranscriberResult(_ result: SpeechTranscriber.Result) {
        let startSec = result.range.start.seconds
        let durationSec = max(0.0, result.range.duration.seconds)
        let endSec = startSec + durationSec
        let fullSegmentText = String(result.text.characters)
        let cleaned = fullSegmentText.trimmingCharacters(in: .whitespacesAndNewlines)

        stateLock.lock()
        if endSec > latestSeenEndSec {
            latestSeenEndSec = endSec
        }
        if endSec <= cutoffEndSec + 0.12 {
            stateLock.unlock()
            return
        }

        segments.removeAll { seg in
            let overlap = min(seg.end, endSec) - max(seg.start, startSec)
            return overlap > 0.04 || abs(seg.start - startSec) < 0.28
        }
        if !cleaned.isEmpty {
            segments.append(TranscriptSegment(
                start: startSec,
                end: endSec,
                text: fullSegmentText,
                isFinal: result.isFinal
            ))
            segments.sort { $0.start < $1.start }
        }
        let combined = segments.map(\.text).joined()
        stateLock.unlock()

        onTranscript?(combined, result.isFinal)
    }

    private func processAudioBuffer(_ buffer: AVAudioPCMBuffer, at when: AVAudioTime) {
        stateLock.lock()
        let muted = isMuted
        stateLock.unlock()

        if muted {
            return
        }

        // Branch A: Feed native macOS SpeechAnalyzer
        if let speechConverter = self.speechConverter, let continuation = self.inputContinuation {
            do {
                let inputs = try speechConverter.convert(buffer, at: when)
                for item in inputs {
                    continuation.yield(item)
                }
            } catch {
                // Ignore transient conversion hiccup
            }
        }

        // Branch B: Convert to 16kHz mono int16 PCM and emit 5120-byte (160ms) chunks
        guard let pcmConv = self.pcmConverter else { return }
        let ratio = targetPCMFormat.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(max(64, Int(ceil(Double(buffer.frameLength) * ratio)) + 16))
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetPCMFormat, frameCapacity: capacity) else { return }

        var err: NSError?
        var provided = false
        let status = pcmConv.convert(to: outBuf, error: &err) { _, outStatus in
            if provided {
                outStatus.pointee = .noDataNow
                return nil
            }
            provided = true
            outStatus.pointee = .haveData
            return buffer
        }

        if status == .error || err != nil {
            return
        }

        let frameCount = Int(outBuf.frameLength)
        guard frameCount > 0, let int16Ptr = outBuf.int16ChannelData?[0] else { return }
        let byteCount = frameCount * 2
        let rawBytes = Data(bytes: int16Ptr, count: byteCount)

        var packetsToSend: [Data] = []
        stateLock.lock()
        pcmAccumulator.append(rawBytes)
        while pcmAccumulator.count >= 5120 {
            let chunk = Data(pcmAccumulator.prefix(5120))
            pcmAccumulator.removeFirst(5120)
            packetsToSend.append(chunk)
        }
        stateLock.unlock()

        for pkt in packetsToSend {
            onAudioPacket160ms?(pkt)
        }
    }
}
