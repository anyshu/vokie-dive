import AVFoundation
import AudioToolbox
import CoreAudio
import CoreMedia
import Foundation
import Speech

struct AudioInputDeviceInfo: Codable, Equatable, Sendable {
    let id: UInt32
    let uid: String
    let name: String
    let channels: Int
    let isDefault: Bool
}

final class SpeechEngine: @unchecked Sendable {
    private static let selectedMicDefaultsKey = "skydive.selectedMicUID"

    var onTranscript: ((String, Bool) -> Void)?
    var onAudioPacket160ms: ((Data) -> Void)?
    var onStatusChange: ((String) -> Void)?
    var onDevicesChanged: (([AudioInputDeviceInfo], String) -> Void)?

    private let engine = AVAudioEngine()
    private var analyzer: SpeechAnalyzer?
    private var transcriber: SpeechTranscriber?
    private var inputContinuation: AsyncStream<AnalyzerInput>.Continuation?
    private var speechConverter: AnalyzerInputConverter?
    private var pcmConverter: AVAudioConverter?
    private var monoFloatFormat: AVAudioFormat?
    private var didLogSpeechConvertError = false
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
    private var selectedDeviceUID: String = UserDefaults.standard.string(forKey: SpeechEngine.selectedMicDefaultsKey) ?? ""
    private var configObserver: NSObjectProtocol?
    private var configRestartWorkItem: DispatchWorkItem?
    private let hwListenerQueue = DispatchQueue(label: "skydive.audio.hwlistener", qos: .userInitiated)
    private var devicesListenerBlock: AudioObjectPropertyListenerBlock?
    private var defaultInputListenerBlock: AudioObjectPropertyListenerBlock?

    deinit {
        uninstallAudioHardwareListeners()
    }

    var currentSelectedDeviceUID: String {
        stateLock.lock()
        defer { stateLock.unlock() }
        return selectedDeviceUID
    }

    static func defaultInputDeviceID() -> AudioDeviceID {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var deviceID: AudioDeviceID = 0
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        let status = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr,
            0,
            nil,
            &size,
            &deviceID
        )
        return status == noErr ? deviceID : AudioDeviceID(kAudioObjectUnknown)
    }

    private static func audioDeviceStringProperty(_ deviceID: AudioDeviceID, selector: AudioObjectPropertySelector) -> String? {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfStr: CFString = "" as CFString
        var size = UInt32(MemoryLayout<CFString>.size)
        let status = withUnsafeMutablePointer(to: &cfStr) { ptr -> OSStatus in
            AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, ptr)
        }
        guard status == noErr else { return nil }
        return (cfStr as String).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    private static func audioDeviceInputChannelCount(_ deviceID: AudioDeviceID) -> Int {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var dataSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceID, &addr, 0, nil, &dataSize) == noErr,
              dataSize >= UInt32(MemoryLayout<AudioBufferList>.size) else {
            return 0
        }
        let rawPtr = UnsafeMutableRawPointer.allocate(
            byteCount: Int(dataSize),
            alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { rawPtr.deallocate() }
        guard AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &dataSize, rawPtr) == noErr else {
            return 0
        }
        let ablPtr = rawPtr.assumingMemoryBound(to: AudioBufferList.self)
        let buffers = UnsafeMutableAudioBufferListPointer(ablPtr)
        return buffers.reduce(0) { $0 + Int($1.mNumberChannels) }
    }

    private static func audioDeviceIsVirtual(_ deviceID: AudioDeviceID) -> Bool {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyTransportType,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var transport: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        let status = AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &transport)
        guard status == noErr else { return false }
        return transport == kAudioDeviceTransportTypeVirtual
    }

    static func listInputDevices() -> [AudioInputDeviceInfo] {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var dataSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &dataSize) == noErr,
              dataSize > 0 else {
            return []
        }
        let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
        var deviceIDs = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &dataSize, &deviceIDs) == noErr else {
            return []
        }

        let defaultID = defaultInputDeviceID()
        var collected: [(info: AudioInputDeviceInfo, isVirtual: Bool)] = []
        for devID in deviceIDs {
            let inChannels = audioDeviceInputChannelCount(devID)
            guard inChannels > 0 else { continue }
            guard let uid = audioDeviceStringProperty(devID, selector: kAudioDevicePropertyDeviceUID),
                  !uid.isEmpty,
                  !uid.hasPrefix("VPAUAggregateAudioDevice") else {
                continue
            }
            let name = audioDeviceStringProperty(devID, selector: kAudioObjectPropertyName) ?? "Audio Input \(devID)"
            if name.contains("CADefaultDeviceAggregate") {
                continue
            }
            let isVirtual = audioDeviceIsVirtual(devID)
            let info = AudioInputDeviceInfo(
                id: devID,
                uid: uid,
                name: name,
                channels: inChannels,
                isDefault: devID == defaultID
            )
            collected.append((info: info, isVirtual: isVirtual))
        }

        collected.sort { a, b in
            if a.info.isDefault != b.info.isDefault {
                return a.info.isDefault
            }
            if a.isVirtual != b.isVirtual {
                return !a.isVirtual
            }
            return a.info.name.localizedCaseInsensitiveCompare(b.info.name) == .orderedAscending
        }
        return collected.map(\.info)
    }

    func selectInputDevice(uid: String) {
        let devices = Self.listInputDevices()
        let resolvedUID = (uid.isEmpty || devices.contains(where: { $0.uid == uid })) ? uid : ""
        stateLock.lock()
        selectedDeviceUID = resolvedUID
        let running = isRunning
        stateLock.unlock()

        UserDefaults.standard.set(resolvedUID, forKey: Self.selectedMicDefaultsKey)
        onDevicesChanged?(devices, resolvedUID)
        if running {
            reconfigureAudioInput()
        }
    }

    private func installAudioHardwareListeners() {
        uninstallAudioHardwareListeners()
        let systemObj = AudioObjectID(kAudioObjectSystemObject)

        var devicesAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let devBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.handleAudioHardwareChange(isDefaultChanged: false)
        }
        if AudioObjectAddPropertyListenerBlock(systemObj, &devicesAddr, hwListenerQueue, devBlock) == noErr {
            devicesListenerBlock = devBlock
        }

        var defaultAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let defBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.handleAudioHardwareChange(isDefaultChanged: true)
        }
        if AudioObjectAddPropertyListenerBlock(systemObj, &defaultAddr, hwListenerQueue, defBlock) == noErr {
            defaultInputListenerBlock = defBlock
        }
    }

    private func uninstallAudioHardwareListeners() {
        let systemObj = AudioObjectID(kAudioObjectSystemObject)
        if let devBlock = devicesListenerBlock {
            var devicesAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDevices,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(systemObj, &devicesAddr, hwListenerQueue, devBlock)
            devicesListenerBlock = nil
        }
        if let defBlock = defaultInputListenerBlock {
            var defaultAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(systemObj, &defaultAddr, hwListenerQueue, defBlock)
            defaultInputListenerBlock = nil
        }
    }

    private func handleAudioHardwareChange(isDefaultChanged: Bool) {
        let devices = Self.listInputDevices()
        stateLock.lock()
        let selUID = selectedDeviceUID
        let running = isRunning
        stateLock.unlock()

        onDevicesChanged?(devices, selUID)
        if running && (!isDefaultChanged || selUID.isEmpty) {
            scheduleAudioReconfigure()
        }
    }

    @discardableResult
    private func bindSelectedInputDevice(on inputNode: AVAudioInputNode) -> String {
        let selUID = currentSelectedDeviceUID
        let devices = Self.listInputDevices()
        let defaultID = Self.defaultInputDeviceID()
        let matched: AudioInputDeviceInfo?
        if !selUID.isEmpty, let found = devices.first(where: { $0.uid == selUID }) {
            matched = found
        } else {
            matched = devices.first(where: { $0.id == defaultID }) ?? devices.first
        }
        let targetID: AudioDeviceID = matched?.id ?? defaultID
        let deviceName = matched?.name ?? "系统默认"

        configureVoiceProcessingIfSupported(on: inputNode)

        guard targetID != AudioDeviceID(kAudioObjectUnknown), targetID != 0 else {
            return deviceName
        }

        let setCurrentDevice: () -> OSStatus = {
            var dev = targetID
            return inputNode.withAudioUnit { au in
                guard let au = au else { return kAudioUnitErr_InvalidElement }
                return AudioUnitSetProperty(
                    au,
                    kAudioOutputUnitProperty_CurrentDevice,
                    kAudioUnitScope_Global,
                    0,
                    &dev,
                    UInt32(MemoryLayout<AudioDeviceID>.size)
                )
            }
        }

        var status = setCurrentDevice()
        if status != noErr && isAECEnabled {
            fputs("[SpeechEngine] CurrentDevice bind (\(deviceName)) failed with VPIO (\(status)); retrying without VPIO\n", stderr)
            try? inputNode.setVoiceProcessingEnabled(false)
            isAECEnabled = false
            status = setCurrentDevice()
        }
        if status != noErr {
            fputs("[SpeechEngine] AudioUnitSetProperty(CurrentDevice=\(deviceName)) status=\(status)\n", stderr)
        }
        return deviceName
    }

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

    private func updateAudioConverters(monoFormat: AVAudioFormat, pcmConverter: AVAudioConverter) {
        stateLock.lock()
        self.monoFloatFormat = monoFormat
        self.pcmConverter = pcmConverter
        self.didLogSpeechConvertError = false
        stateLock.unlock()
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
        let activeDeviceName = bindSelectedInputDevice(on: inputNode)
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0 else {
            throw NSError(domain: "SpeechEngine", code: 3, userInfo: [NSLocalizedDescriptionKey: "Invalid audio input format"])
        }
        guard let monoFmt = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: hwFormat.sampleRate,
            channels: 1,
            interleaved: false
        ), let pcmConv = AVAudioConverter(from: monoFmt, to: targetPCMFormat) else {
            throw NSError(domain: "SpeechEngine", code: 4, userInfo: [NSLocalizedDescriptionKey: "Cannot create PCM converter"])
        }
        updateAudioConverters(monoFormat: monoFmt, pcmConverter: pcmConv)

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

        installAudioHardwareListeners()
        engine.prepare()
        try engine.start()
        isRunning = true
        onStatusChange?("本地语音已就绪 (\(activeDeviceName))")
        onDevicesChanged?(Self.listInputDevices(), currentSelectedDeviceUID)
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
        configRestartWorkItem?.cancel()
        configRestartWorkItem = nil
        stateLock.unlock()
        guard running else { return }

        engine.stop()
        let inputNode = engine.inputNode
        inputNode.removeTap(onBus: 0)
        let activeDeviceName = bindSelectedInputDevice(on: inputNode)
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0,
              let monoFmt = AVAudioFormat(
                  commonFormat: .pcmFormatFloat32,
                  sampleRate: hwFormat.sampleRate,
                  channels: 1,
                  interleaved: false
              ),
              let newConv = AVAudioConverter(from: monoFmt, to: targetPCMFormat) else {
            onStatusChange?("音频设备切换失败，请检查麦克风")
            return
        }
        stateLock.lock()
        self.monoFloatFormat = monoFmt
        self.pcmConverter = newConv
        self.didLogSpeechConvertError = false
        stateLock.unlock()

        inputNode.installTap(onBus: 0, bufferSize: 2048, format: hwFormat) { [weak self] buffer, when in
            self?.processAudioBuffer(buffer, at: when)
        }
        engine.prepare()
        do {
            try engine.start()
            onStatusChange?("音频设备已切换至 \(activeDeviceName)，语音流已自动恢复")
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
        uninstallAudioHardwareListeners()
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

    static func extractMonoFloatBuffer(_ buffer: AVAudioPCMBuffer, monoFormat: AVAudioFormat) -> AVAudioPCMBuffer? {
        let frameCount = buffer.frameLength
        guard frameCount > 0,
              let outBuf = AVAudioPCMBuffer(pcmFormat: monoFormat, frameCapacity: frameCount),
              let dst = outBuf.floatChannelData?[0] else {
            return nil
        }
        outBuf.frameLength = frameCount
        let n = Int(frameCount)
        let chCount = max(1, Int(buffer.format.channelCount))

        switch buffer.format.commonFormat {
        case .pcmFormatFloat32:
            guard let srcPtr = buffer.floatChannelData?[0] else { return nil }
            if !buffer.format.isInterleaved || chCount == 1 {
                memcpy(dst, srcPtr, n * MemoryLayout<Float>.size)
            } else {
                for i in 0..<n {
                    dst[i] = srcPtr[i * chCount]
                }
            }
            return outBuf

        case .pcmFormatInt16:
            guard let srcPtr = buffer.int16ChannelData?[0] else { return nil }
            let step = buffer.format.isInterleaved ? chCount : 1
            for i in 0..<n {
                dst[i] = Float(srcPtr[i * step]) / 32768.0
            }
            return outBuf

        default:
            return nil
        }
    }

    static func verifyMultiChannelDownmix() -> Bool {
        guard let sevenChLayout = AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_DiscreteInOrder | 7) else {
            return false
        }
        let sevenChFmt = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: 48000,
            interleaved: false,
            channelLayout: sevenChLayout
        )
        guard let monoFmt = AVAudioFormat(
                  commonFormat: .pcmFormatFloat32,
                  sampleRate: 48000,
                  channels: 1,
                  interleaved: false
              ),
              let targetFmt = AVAudioFormat(
                  commonFormat: .pcmFormatInt16,
                  sampleRate: 16000,
                  channels: 1,
                  interleaved: true
              ),
              let inBuf = AVAudioPCMBuffer(pcmFormat: sevenChFmt, frameCapacity: 2048) else {
            return false
        }
        inBuf.frameLength = 2048
        guard let ch0 = inBuf.floatChannelData?[0] else { return false }
        for i in 0..<2048 {
            ch0[i] = Float(0.3 * sin(2.0 * Double.pi * 440.0 * Double(i) / 48000.0))
        }

        guard let monoBuf = extractMonoFloatBuffer(inBuf, monoFormat: monoFmt),
              let conv = AVAudioConverter(from: monoFmt, to: targetFmt),
              let outBuf = AVAudioPCMBuffer(pcmFormat: targetFmt, frameCapacity: 1024) else {
            return false
        }

        var err: NSError?
        var provided = false
        let status = conv.convert(to: outBuf, error: &err) { _, outStatus in
            if provided {
                outStatus.pointee = .endOfStream
                return nil
            }
            provided = true
            outStatus.pointee = .haveData
            return monoBuf
        }
        guard status != .error, err == nil, outBuf.frameLength > 500,
              let int16Ptr = outBuf.int16ChannelData?[0] else {
            return false
        }
        var maxAbsSample = 0
        for i in 0..<Int(outBuf.frameLength) {
            let v = abs(Int(int16Ptr[i]))
            if v > maxAbsSample {
                maxAbsSample = v
            }
        }
        return maxAbsSample > 5000
    }

    private func processAudioBuffer(_ buffer: AVAudioPCMBuffer, at when: AVAudioTime) {
        stateLock.lock()
        let muted = isMuted
        let monoFmt = monoFloatFormat
        let pcmConv = pcmConverter
        stateLock.unlock()

        if muted {
            return
        }

        guard let monoFmt = monoFmt,
              let monoBuf = Self.extractMonoFloatBuffer(buffer, monoFormat: monoFmt) else {
            return
        }

        // Branch A: Feed native macOS SpeechAnalyzer with 1-ch Float32 buffer
        if let speechConverter = self.speechConverter, let continuation = self.inputContinuation {
            do {
                let inputs = try speechConverter.convert(monoBuf, at: when)
                for item in inputs {
                    continuation.yield(item)
                }
            } catch {
                var shouldLog = false
                stateLock.lock()
                if !didLogSpeechConvertError {
                    didLogSpeechConvertError = true
                    shouldLog = true
                }
                stateLock.unlock()
                if shouldLog {
                    fputs("[SpeechEngine] AnalyzerInputConverter error: \(error)\n", stderr)
                }
            }
        }

        // Branch B: Convert 1-ch Float32 to 16kHz mono int16 PCM and emit 5120-byte (160ms) chunks
        guard let pcmConv = pcmConv else { return }
        let ratio = targetPCMFormat.sampleRate / monoBuf.format.sampleRate
        let capacity = AVAudioFrameCount(max(64, Int(ceil(Double(monoBuf.frameLength) * ratio)) + 16))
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
            return monoBuf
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
