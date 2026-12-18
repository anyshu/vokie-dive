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

struct AudioOutputDeviceInfo: Codable, Equatable, Sendable {
    let id: UInt32
    let uid: String
    let name: String
    let channels: Int
    let isDefault: Bool
}

final class SpeechEngine: @unchecked Sendable {
    private static let selectedMicDefaultsKey = "skydive.selectedMicUID"
    private static weak var activeInstance: SpeechEngine?

    var onTranscript: ((String, Bool) -> Void)?
    var onAudioPacket160ms: ((Data) -> Void)?
    var onStatusChange: ((String) -> Void)?
    var onDevicesChanged: (([AudioInputDeviceInfo], String) -> Void)?
    var onOutputDevicesChanged: (([AudioOutputDeviceInfo]) -> Void)?

    private let audioEngineLock = NSRecursiveLock()
    private var engine: AVAudioEngine? = nil
    private var hasActiveInputTap: Bool = false
    private var analyzer: SpeechAnalyzer?
    private var transcriber: SpeechTranscriber?
    private var inputContinuation: AsyncStream<AnalyzerInput>.Continuation?
    private var speechConverter: AnalyzerInputConverter?
    private var pcmConverter: AVAudioConverter?
    private var monoFloatFormat: AVAudioFormat?
    private var didLogSpeechConvertError = false
    private var analyzerTask: Task<Void, Never>?
    private var resultsTask: Task<Void, Never>?
    private var reconfigureTask: Task<Void, Never>?
    private var resolvedLocale: Locale = Locale(identifier: "zh-CN")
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
    private var latestAudioEndTime: CMTime = .zero
    private var lastSpeculativeFinalizeTime: CMTime = .zero
    private var pcmAccumulator = Data()
    private var isMuted = false
    private var isRunning = false
    private var manuallyStopped = false
    private(set) var isAECEnabled = false
    private var selectedDeviceUID: String = UserDefaults.standard.string(forKey: SpeechEngine.selectedMicDefaultsKey) ?? ""
    private var configObserver: NSObjectProtocol?
    private var configRestartWorkItem: DispatchWorkItem?
    private let hwListenerQueue = DispatchQueue(label: "skydive.audio.hwlistener", qos: .userInitiated)
    private var devicesListenerBlock: AudioObjectPropertyListenerBlock?
    private var defaultInputListenerBlock: AudioObjectPropertyListenerBlock?
    private var defaultOutputListenerBlock: AudioObjectPropertyListenerBlock?
    private var lastInputDevicesSignature: String = ""
    private var isMountingHardware: Bool = false
    private var suppressConfigChangeUntil: CFAbsoluteTime = 0
    private var _autoReconfigureCount: Int = 0

    var autoReconfigureCount: Int {
        stateLock.lock()
        defer { stateLock.unlock() }
        return _autoReconfigureCount
    }

    init() {
        Self.activeInstance = self
    }

    deinit {
        uninstallAudioHardwareListeners()
    }

    var isManuallyStopped: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return manuallyStopped
    }

    var currentSelectedDeviceUID: String {
        stateLock.lock()
        defer { stateLock.unlock() }
        return selectedDeviceUID
    }

    private static func defaultDeviceID(selector: AudioObjectPropertySelector) -> AudioDeviceID {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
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

    static func defaultInputDeviceID() -> AudioDeviceID {
        return defaultDeviceID(selector: kAudioHardwarePropertyDefaultInputDevice)
    }

    static func defaultOutputDeviceID() -> AudioDeviceID {
        return defaultDeviceID(selector: kAudioHardwarePropertyDefaultOutputDevice)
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

    private static func audioDeviceChannelCount(_ deviceID: AudioDeviceID, scope: AudioObjectPropertyScope) -> Int {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: scope,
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

    private static func enumerateAudioDevices(
        scope: AudioObjectPropertyScope,
        defaultID: AudioDeviceID,
        fallbackPrefix: String
    ) -> [(id: UInt32, uid: String, name: String, channels: Int, isDefault: Bool)] {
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

        var collected: [(item: (id: UInt32, uid: String, name: String, channels: Int, isDefault: Bool), isVirtual: Bool)] = []
        for devID in deviceIDs {
            let channels = audioDeviceChannelCount(devID, scope: scope)
            guard channels > 0 else { continue }
            guard let uid = audioDeviceStringProperty(devID, selector: kAudioDevicePropertyDeviceUID),
                  !uid.isEmpty,
                  !uid.hasPrefix("VPAUAggregateAudioDevice") else {
                continue
            }
            let name = audioDeviceStringProperty(devID, selector: kAudioObjectPropertyName) ?? "\(fallbackPrefix) \(devID)"
            if name.contains("CADefaultDeviceAggregate") {
                continue
            }
            let isVirtual = audioDeviceIsVirtual(devID)
            let item = (
                id: devID,
                uid: uid,
                name: name,
                channels: channels,
                isDefault: devID == defaultID
            )
            collected.append((item: item, isVirtual: isVirtual))
        }

        collected.sort { a, b in
            if a.item.isDefault != b.item.isDefault {
                return a.item.isDefault
            }
            if a.isVirtual != b.isVirtual {
                return !a.isVirtual
            }
            return a.item.name.localizedCaseInsensitiveCompare(b.item.name) == .orderedAscending
        }
        return collected.map(\.item)
    }

    static func listInputDevices() -> [AudioInputDeviceInfo] {
        return enumerateAudioDevices(
            scope: kAudioDevicePropertyScopeInput,
            defaultID: defaultInputDeviceID(),
            fallbackPrefix: "Audio Input"
        ).map {
            AudioInputDeviceInfo(id: $0.id, uid: $0.uid, name: $0.name, channels: $0.channels, isDefault: $0.isDefault)
        }
    }

    static func inputDevicesSignature(_ devices: [AudioInputDeviceInfo]) -> String {
        return devices
            .filter { !$0.uid.hasPrefix("VPAUAggregateAudioDevice") && !$0.name.contains("CADefaultDeviceAggregate") }
            .map { "\($0.uid):\($0.channels):\($0.isDefault)" }
            .joined(separator: "|")
    }

    static func listOutputDevices() -> [AudioOutputDeviceInfo] {
        return enumerateAudioDevices(
            scope: kAudioDevicePropertyScopeOutput,
            defaultID: defaultOutputDeviceID(),
            fallbackPrefix: "Audio Output"
        ).map {
            AudioOutputDeviceInfo(id: $0.id, uid: $0.uid, name: $0.name, channels: $0.channels, isDefault: $0.isDefault)
        }
    }

    @discardableResult
    static func setSystemOutputDevice(uid: String) -> Bool {
        let devices = listOutputDevices()
        guard let target = devices.first(where: { $0.uid == uid }) else {
            return false
        }
        var devID = AudioDeviceID(target.id)
        let size = UInt32(MemoryLayout<AudioDeviceID>.size)

        var outAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let status1 = AudioObjectSetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &outAddr,
            0,
            nil,
            size,
            &devID
        )

        var sysAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultSystemOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        _ = AudioObjectSetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &sysAddr,
            0,
            nil,
            size,
            &devID
        )

        guard status1 == noErr else {
            fputs("[SpeechEngine] Failed to set system output device (\(target.name)): \(status1)\n", stderr)
            return false
        }
        activeInstance?.onOutputDevicesChanged?(listOutputDevices())
        return true
    }

    func selectInputDevice(uid: String) {
        let devices = Self.listInputDevices()
        let resolvedUID = (uid.isEmpty || devices.contains(where: { $0.uid == uid })) ? uid : ""
        stateLock.lock()
        selectedDeviceUID = resolvedUID
        let running = isRunning
        let stoppedManually = manuallyStopped
        reconfigureTask?.cancel()
        if running {
            let task = Task<Void, Never> { [weak self] in
                await self?.reconfigureAudioInputAsync()
            }
            reconfigureTask = task
        } else {
            reconfigureTask = nil
        }
        stateLock.unlock()

        UserDefaults.standard.set(resolvedUID, forKey: Self.selectedMicDefaultsKey)
        onDevicesChanged?(devices, resolvedUID)
        if !running && !stoppedManually && hasMicrophonePermission() {
            Task {
                try? await self.start()
            }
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
            self?.handleAudioHardwareChange(kind: .devices)
        }
        if AudioObjectAddPropertyListenerBlock(systemObj, &devicesAddr, hwListenerQueue, devBlock) == noErr {
            devicesListenerBlock = devBlock
        }

        var defaultInAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultInputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let defInBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.handleAudioHardwareChange(kind: .defaultInput)
        }
        if AudioObjectAddPropertyListenerBlock(systemObj, &defaultInAddr, hwListenerQueue, defInBlock) == noErr {
            defaultInputListenerBlock = defInBlock
        }

        var defaultOutAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let defOutBlock: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.handleAudioHardwareChange(kind: .defaultOutput)
        }
        if AudioObjectAddPropertyListenerBlock(systemObj, &defaultOutAddr, hwListenerQueue, defOutBlock) == noErr {
            defaultOutputListenerBlock = defOutBlock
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
        if let defInBlock = defaultInputListenerBlock {
            var defaultInAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(systemObj, &defaultInAddr, hwListenerQueue, defInBlock)
            defaultInputListenerBlock = nil
        }
        if let defOutBlock = defaultOutputListenerBlock {
            var defaultOutAddr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultOutputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            AudioObjectRemovePropertyListenerBlock(systemObj, &defaultOutAddr, hwListenerQueue, defOutBlock)
            defaultOutputListenerBlock = nil
        }
    }

    private enum AudioHardwareChangeKind {
        case devices
        case defaultInput
        case defaultOutput
    }

    private func handleAudioHardwareChange(kind: AudioHardwareChangeKind) {
        switch kind {
        case .devices:
            let inDevs = Self.listInputDevices()
            let outDevs = Self.listOutputDevices()
            let newSig = Self.inputDevicesSignature(inDevs)
            let now = CFAbsoluteTimeGetCurrent()
            stateLock.lock()
            let selUID = selectedDeviceUID
            let running = isRunning
            let mounting = isMountingHardware
            let suppressUntil = suppressConfigChangeUntil
            let prevSig = lastInputDevicesSignature
            let shouldReconfigure = running && !mounting && now >= suppressUntil && newSig != prevSig
            if shouldReconfigure {
                lastInputDevicesSignature = newSig
            }
            stateLock.unlock()
            onDevicesChanged?(inDevs, selUID)
            onOutputDevicesChanged?(outDevs)
            if shouldReconfigure {
                scheduleAudioReconfigure()
            }

        case .defaultInput:
            let inDevs = Self.listInputDevices()
            let newSig = Self.inputDevicesSignature(inDevs)
            let now = CFAbsoluteTimeGetCurrent()
            stateLock.lock()
            let selUID = selectedDeviceUID
            let running = isRunning
            let mounting = isMountingHardware
            let suppressUntil = suppressConfigChangeUntil
            let prevSig = lastInputDevicesSignature
            let shouldReconfigure = running && selUID.isEmpty && !mounting && now >= suppressUntil && newSig != prevSig
            if shouldReconfigure {
                lastInputDevicesSignature = newSig
            }
            stateLock.unlock()
            onDevicesChanged?(inDevs, selUID)
            if shouldReconfigure {
                scheduleAudioReconfigure()
            }

        case .defaultOutput:
            onOutputDevicesChanged?(Self.listOutputDevices())
        }
    }

    private static func setInputDevice(_ deviceID: AudioDeviceID, on inputNode: AVAudioInputNode) -> OSStatus {
        guard deviceID != AudioDeviceID(kAudioObjectUnknown), deviceID != 0 else {
            return noErr
        }
        var dev = deviceID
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

    private static func safeRemoveInputTap(on targetEngine: AVAudioEngine) {
        let node = targetEngine.inputNode
        if node.engine != nil {
            node.removeTap(onBus: 0)
        }
    }

    private func cleanupCurrentAudioEngine() {
        audioEngineLock.lock()
        defer { audioEngineLock.unlock() }
        if let obs = configObserver {
            NotificationCenter.default.removeObserver(obs)
            configObserver = nil
        }
        guard let activeEngine = engine else {
            hasActiveInputTap = false
            isAECEnabled = false
            return
        }
        engine = nil
        if hasActiveInputTap {
            Self.safeRemoveInputTap(on: activeEngine)
            hasActiveInputTap = false
        }
        activeEngine.stop()
        if isAECEnabled {
            if activeEngine.inputNode.engine != nil {
                try? activeEngine.inputNode.setVoiceProcessingEnabled(false)
            }
            isAECEnabled = false
        }
        activeEngine.reset()
    }

    private func buildAndTapInput(on targetEngine: AVAudioEngine) throws -> AVAudioFormat {
        let inputNode = targetEngine.inputNode
        guard inputNode.engine != nil else {
            throw NSError(domain: "SpeechEngine", code: 5, userInfo: [NSLocalizedDescriptionKey: "Audio input node detached during device transition"])
        }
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

        Self.safeRemoveInputTap(on: targetEngine)
        inputNode.installTap(onBus: 0, bufferSize: 2048, format: hwFormat) { [weak self] buffer, when in
            self?.processAudioBuffer(buffer, at: when)
        }
        return hwFormat
    }

    private func finalizeMountedEngine(_ newEng: AVAudioEngine) {
        audioEngineLock.lock()
        self.engine = newEng
        self.hasActiveInputTap = true
        audioEngineLock.unlock()
        configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange,
            object: newEng,
            queue: nil
        ) { [weak self, weak newEng] _ in
            guard let self, let newEng else { return }
            let now = CFAbsoluteTimeGetCurrent()
            let inDevs = Self.listInputDevices()
            let newSig = Self.inputDevicesSignature(inDevs)
            self.stateLock.lock()
            let running = self.isRunning
            let mounting = self.isMountingHardware
            let suppressUntil = self.suppressConfigChangeUntil
            let prevSig = self.lastInputDevicesSignature
            self.stateLock.unlock()

            guard running else { return }
            if (mounting || now < suppressUntil) && newEng.isRunning {
                return
            }
            if !newEng.isRunning || newSig != prevSig {
                if newSig != prevSig {
                    self.stateLock.lock()
                    self.lastInputDevicesSignature = newSig
                    self.stateLock.unlock()
                }
                self.scheduleAudioReconfigure()
            }
        }
    }

    private func mountAndStartAudioHardware(reason: String) throws -> String {
        audioEngineLock.lock()
        defer { audioEngineLock.unlock() }
        stateLock.lock()
        isMountingHardware = true
        suppressConfigChangeUntil = CFAbsoluteTimeGetCurrent() + 0.85
        stateLock.unlock()
        defer {
            let sig = Self.inputDevicesSignature(Self.listInputDevices())
            stateLock.lock()
            isMountingHardware = false
            lastInputDevicesSignature = sig
            stateLock.unlock()
        }

        cleanupCurrentAudioEngine()

        let selUID = currentSelectedDeviceUID
        let devices = Self.listInputDevices()
        let defaultID = Self.defaultInputDeviceID()
        let matched: AudioInputDeviceInfo?
        if !selUID.isEmpty, let found = devices.first(where: { $0.uid == selUID }) {
            matched = found
        } else {
            matched = devices.first(where: { $0.id == defaultID }) ?? devices.first
        }
        let resolvedID: AudioDeviceID = matched?.id ?? defaultID
        let resolvedName = matched?.name ?? "系统默认"

        if selUID.isEmpty {
            // Mode A: System default — try VPIO without overriding CurrentDevice
            let vpioEng = AVAudioEngine()
            configureVoiceProcessingIfSupported(on: vpioEng.inputNode)
            if isAECEnabled {
                do {
                    _ = try buildAndTapInput(on: vpioEng)
                    vpioEng.prepare()
                    try vpioEng.start()
                    finalizeMountedEngine(vpioEng)
                    return resolvedName
                } catch {
                    fputs("[SpeechEngine] VPIO start failed (\(reason)): \(error.localizedDescription); falling back to pure AUHAL input\n", stderr)
                    Self.safeRemoveInputTap(on: vpioEng)
                    vpioEng.stop()
                    if isAECEnabled {
                        if vpioEng.inputNode.engine != nil {
                            try? vpioEng.inputNode.setVoiceProcessingEnabled(false)
                        }
                        isAECEnabled = false
                    }
                    vpioEng.reset()
                }
            }

            // Fallback (or SKYDIVE_AEC=0): pure AUHAL input without VPIO / *outputNode
            let auhalEng = AVAudioEngine()
            isAECEnabled = false
            let fallbackStatus = Self.setInputDevice(defaultID, on: auhalEng.inputNode)
            if fallbackStatus != noErr {
                fputs("[SpeechEngine] Pure AUHAL default bind (\(resolvedName)) status=\(fallbackStatus)\n", stderr)
            }
            _ = try buildAndTapInput(on: auhalEng)
            auhalEng.prepare()
            try auhalEng.start()
            finalizeMountedEngine(auhalEng)
            return resolvedName
        }

        // Mode B: Explicit mic selected — pure AUHAL input without VPIO to prevent -10875 *outputNode conflict
        let auhalEng = AVAudioEngine()
        isAECEnabled = false
        let bindStatus = Self.setInputDevice(resolvedID, on: auhalEng.inputNode)
        if bindStatus != noErr {
            fputs("[SpeechEngine] AudioUnitSetProperty(CurrentDevice=\(resolvedName)) status=\(bindStatus)\n", stderr)
        }
        _ = try buildAndTapInput(on: auhalEng)
        auhalEng.prepare()
        try auhalEng.start()
        finalizeMountedEngine(auhalEng)
        return resolvedName
    }

    static func verifyAudioEngineBoot() -> Bool {
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            return true
        }
        let selUID = UserDefaults.standard.string(forKey: selectedMicDefaultsKey) ?? ""
        let devices = listInputDevices()
        let defaultID = defaultInputDeviceID()
        let matched: AudioInputDeviceInfo?
        if !selUID.isEmpty, let found = devices.first(where: { $0.uid == selUID }) {
            matched = found
        } else {
            matched = devices.first(where: { $0.id == defaultID }) ?? devices.first
        }
        let targetID = matched?.id ?? defaultID

        if selUID.isEmpty && ProcessInfo.processInfo.environment["SKYDIVE_AEC"] != "0" {
            let vpioEng = AVAudioEngine()
            do {
                try vpioEng.inputNode.setVoiceProcessingEnabled(true)
                let fmt = vpioEng.inputNode.outputFormat(forBus: 0)
                if fmt.sampleRate > 0 && fmt.channelCount > 0 {
                    vpioEng.inputNode.installTap(onBus: 0, bufferSize: 1024, format: fmt) { _, _ in }
                    vpioEng.prepare()
                    try vpioEng.start()
                    vpioEng.inputNode.removeTap(onBus: 0)
                    vpioEng.stop()
                    return true
                }
            } catch {
                vpioEng.inputNode.removeTap(onBus: 0)
                vpioEng.stop()
            }
        }

        let auhalEng = AVAudioEngine()
        let bindStatus = setInputDevice(targetID, on: auhalEng.inputNode)
        if bindStatus != noErr {
            fputs("[SpeechEngine] verifyAudioEngineBoot AUHAL bind status=\(bindStatus)\n", stderr)
        }
        let fmt = auhalEng.inputNode.outputFormat(forBus: 0)
        guard fmt.sampleRate > 0 && fmt.channelCount > 0 else {
            return false
        }
        auhalEng.inputNode.installTap(onBus: 0, bufferSize: 1024, format: fmt) { _, _ in }
        auhalEng.prepare()
        do {
            try auhalEng.start()
            auhalEng.inputNode.removeTap(onBus: 0)
            auhalEng.stop()
            return true
        } catch {
            auhalEng.inputNode.removeTap(onBus: 0)
            auhalEng.stop()
            fputs("[SpeechEngine] verifyAudioEngineBoot failed: \(error)\n", stderr)
            return false
        }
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

    func prepareFinalize(quietMarginSec: Double = 0.16) {
        let target: (SpeechAnalyzer, CMTime)? = {
            stateLock.lock()
            defer { stateLock.unlock() }
            guard let analyzer else { return nil }
            let margin = CMTime(seconds: max(0.0, quietMarginSec), preferredTimescale: 16000)
            let voicedTime = CMTimeMaximum(.zero, CMTimeSubtract(latestAudioEndTime, margin))
            guard CMTimeCompare(voicedTime, lastSpeculativeFinalizeTime) > 0 else { return nil }
            lastSpeculativeFinalizeTime = voicedTime
            return (analyzer, voicedTime)
        }()
        guard let (targetAnalyzer, voicedTime) = target else { return }
        Task {
            _ = try? await targetAnalyzer.finalize(through: voicedTime)
        }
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

    private var isEngineRunning: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return isRunning
    }

    private func setEngineRunning(_ running: Bool) {
        stateLock.lock()
        isRunning = running
        stateLock.unlock()
    }

    private func takeAndClearPipelineForTeardown() -> (
        continuation: AsyncStream<AnalyzerInput>.Continuation?,
        analyzerTask: Task<Void, Never>?,
        resultsTask: Task<Void, Never>?,
        analyzer: SpeechAnalyzer?
    ) {
        stateLock.lock()
        let cont = inputContinuation
        let aTask = analyzerTask
        let rTask = resultsTask
        let oldAnalyzer = analyzer
        inputContinuation = nil
        analyzerTask = nil
        resultsTask = nil
        speechConverter = nil
        analyzer = nil
        transcriber = nil
        latestAudioEndTime = .zero
        lastSpeculativeFinalizeTime = .zero
        stateLock.unlock()
        return (cont, aTask, rTask, oldAnalyzer)
    }

    private func resetPipelineTimelineAndStore(
        transcriber: SpeechTranscriber,
        converter: AnalyzerInputConverter,
        analyzer: SpeechAnalyzer,
        continuation: AsyncStream<AnalyzerInput>.Continuation
    ) {
        stateLock.lock()
        cutoffEndSec = 0.0
        latestSeenEndSec = 0.0
        latestAudioEndTime = .zero
        lastSpeculativeFinalizeTime = .zero
        segments.removeAll()
        pcmAccumulator.removeAll(keepingCapacity: true)
        didLogSpeechConvertError = false
        self.transcriber = transcriber
        self.speechConverter = converter
        self.analyzer = analyzer
        self.inputContinuation = continuation
        stateLock.unlock()
    }

    private func attachPipelineTasks(analyzerTask: Task<Void, Never>, resultsTask: Task<Void, Never>) {
        stateLock.lock()
        self.analyzerTask = analyzerTask
        self.resultsTask = resultsTask
        stateLock.unlock()
    }

    private func rebuildSpeechAnalyzerPipeline(locale: Locale) async throws {
        let old = takeAndClearPipelineForTeardown()
        old.continuation?.finish()
        old.analyzerTask?.cancel()
        old.resultsTask?.cancel()
        if let oldAnalyzer = old.analyzer {
            Task {
                await oldAnalyzer.cancelAndFinishNow()
            }
        }

        let newTranscriber = SpeechTranscriber(locale: locale, preset: .progressiveTranscription)
        let newConverter = try await AnalyzerInputConverter.converter(compatibleWith: [newTranscriber])
        let (stream, newContinuation) = AsyncStream<AnalyzerInput>.makeStream()
        let newAnalyzer = SpeechAnalyzer(
            modules: [newTranscriber],
            options: SpeechAnalyzer.Options(priority: .userInitiated, modelRetention: .lingering)
        )
        let contextTerms = SpeechContextCatalog.contextualStrings()
        if !contextTerms.isEmpty {
            let analysisContext = AnalysisContext()
            analysisContext.contextualStrings[.general] = contextTerms
            try? await newAnalyzer.setContext(analysisContext)
        }

        resetPipelineTimelineAndStore(
            transcriber: newTranscriber,
            converter: newConverter,
            analyzer: newAnalyzer,
            continuation: newContinuation
        )

        let newAnalyzerTask = Task.detached { [weak self] in
            do {
                try await newAnalyzer.start(inputSequence: stream)
            } catch is CancellationError {
                return
            } catch {
                fputs("[SpeechEngine] SpeechAnalyzer start error: \(error)\n", stderr)
                self?.onStatusChange?("ASR 错误: \(error.localizedDescription)")
            }
        }

        let newResultsTask = Task.detached { [weak self] in
            do {
                for try await result in newTranscriber.results {
                    if Task.isCancelled { break }
                    self?.handleTranscriberResult(result)
                }
            } catch is CancellationError {
                return
            } catch {
                let nsErr = error as NSError
                fputs("[SpeechEngine] transcriber.results error: \(error)\n", stderr)
                if nsErr.domain == "SFSpeechErrorDomain" && nsErr.code == 17,
                   self?.isEngineRunning == true {
                    self?.scheduleAudioReconfigure()
                }
            }
        }

        attachPipelineTasks(analyzerTask: newAnalyzerTask, resultsTask: newResultsTask)
    }

    static func verifyMicSwitchPipelineRebuild() async -> Bool {
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            return true
        }
        let desired = Locale(identifier: "zh-CN")
        let locale = await SpeechTranscriber.supportedLocale(equivalentTo: desired) ?? desired
        let status = await AssetInventory.status(forModules: [SpeechTranscriber(locale: locale, preset: .progressiveTranscription)])
        guard status == .installed else {
            return true
        }

        let defaultID = defaultInputDeviceID()
        for cycle in 1...2 {
            let eng = AVAudioEngine()
            _ = setInputDevice(defaultID, on: eng.inputNode)
            let hwFormat = eng.inputNode.outputFormat(forBus: 0)
            guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0,
                  let monoFmt = AVAudioFormat(
                      commonFormat: .pcmFormatFloat32,
                      sampleRate: hwFormat.sampleRate,
                      channels: 1,
                      interleaved: false
                  ) else {
                return false
            }

            let transcriber = SpeechTranscriber(locale: locale, preset: .progressiveTranscription)
            guard let converter = try? await AnalyzerInputConverter.converter(compatibleWith: [transcriber]) else {
                return false
            }
            let (stream, continuation) = AsyncStream<AnalyzerInput>.makeStream()
            let analyzer = SpeechAnalyzer(modules: [transcriber])
            final class Code17Tracker: @unchecked Sendable {
                private let lock = NSLock()
                private var hit = false
                func markHit() { lock.lock(); hit = true; lock.unlock() }
                func didHit() -> Bool { lock.lock(); defer { lock.unlock() }; return hit }
            }
            let tracker = Code17Tracker()

            let aTask = Task.detached {
                try? await analyzer.start(inputSequence: stream)
            }
            let rTask = Task.detached {
                do {
                    for try await _ in transcriber.results {
                        if Task.isCancelled { break }
                    }
                } catch is CancellationError {
                    return
                } catch {
                    let nsErr = error as NSError
                    if nsErr.domain == "SFSpeechErrorDomain" && nsErr.code == 17 {
                        tracker.markHit()
                    }
                }
            }

            eng.inputNode.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { buffer, when in
                guard let monoBuf = extractMonoFloatBuffer(buffer, monoFormat: monoFmt),
                      let inputs = try? converter.convert(monoBuf, at: when) else {
                    return
                }
                for item in inputs {
                    continuation.yield(item)
                }
            }
            eng.prepare()
            do {
                try eng.start()
            } catch {
                eng.inputNode.removeTap(onBus: 0)
                eng.stop()
                continuation.finish()
                aTask.cancel()
                rTask.cancel()
                fputs("[SpeechEngine] verifyMicSwitchPipelineRebuild cycle \(cycle) start error: \(error)\n", stderr)
                return false
            }

            try? await Task.sleep(nanoseconds: 250_000_000)
            eng.inputNode.removeTap(onBus: 0)
            eng.stop()
            continuation.finish()
            aTask.cancel()
            rTask.cancel()

            if tracker.didHit() {
                return false
            }
        }
        return true
    }

    private func beginStartStateUpdate() -> Bool {
        stateLock.lock()
        manuallyStopped = false
        _autoReconfigureCount = 0
        let alreadyRunning = isRunning
        stateLock.unlock()
        return alreadyRunning
    }

    private func incrementAutoReconfigureCount() {
        stateLock.lock()
        _autoReconfigureCount += 1
        stateLock.unlock()
    }

    private func beginStopStateUpdate(manual: Bool) -> Bool {
        stateLock.lock()
        if manual {
            manuallyStopped = true
        }
        let wasRunning = isRunning
        isRunning = false
        configRestartWorkItem?.cancel()
        configRestartWorkItem = nil
        reconfigureTask?.cancel()
        reconfigureTask = nil
        segments.removeAll()
        pcmAccumulator.removeAll(keepingCapacity: true)
        stateLock.unlock()
        return wasRunning
    }

    static func verifyTrueStopAndResume() async -> Bool {
        let engine = SpeechEngine()
        engine.stop(manual: true)
        guard engine.isManuallyStopped == true && engine.isEngineRunning == false else {
            return false
        }
        engine.selectInputDevice(uid: "")
        guard engine.isEngineRunning == false else {
            return false
        }
        if AVCaptureDevice.authorizationStatus(for: .audio) == .authorized {
            let desired = Locale(identifier: "zh-CN")
            let locale = await SpeechTranscriber.supportedLocale(equivalentTo: desired) ?? desired
            let assetStatus = await AssetInventory.status(forModules: [SpeechTranscriber(locale: locale, preset: .progressiveTranscription)])
            if assetStatus == .installed {
                final class PacketCounter: @unchecked Sendable {
                    private let lock = NSLock()
                    private var count = 0
                    func inc() { lock.lock(); count += 1; lock.unlock() }
                    func value() -> Int { lock.lock(); defer { lock.unlock() }; return count }
                }
                let counter = PacketCounter()
                engine.onAudioPacket160ms = { _ in
                    counter.inc()
                }
                do {
                    // Phase 1: start -> wait 0.55s -> verify pktPhase1 > 0 -> stop
                    try await engine.start()
                    guard engine.isEngineRunning == true && !engine.isManuallyStopped else {
                        engine.stop(manual: true)
                        return false
                    }
                    try? await Task.sleep(nanoseconds: 550_000_000)
                    let pktPhase1 = counter.value()
                    guard pktPhase1 > 0 else {
                        fputs("[SpeechEngine] verifyTrueStopAndResume phase1 failed: pktPhase1=\(pktPhase1)\n", stderr)
                        engine.stop(manual: true)
                        return false
                    }

                    engine.stop(manual: true)
                    guard !engine.isEngineRunning && engine.isManuallyStopped else {
                        return false
                    }
                    let countAtStop = counter.value()
                    try? await Task.sleep(nanoseconds: 250_000_000)
                    let countAfterStop = counter.value()
                    guard countAfterStop == countAtStop else {
                        fputs("[SpeechEngine] verifyTrueStopAndResume leaked packets while stopped: \(countAtStop) -> \(countAfterStop)\n", stderr)
                        return false
                    }

                    // Phase 2: resume start -> wait 0.95s -> verify pktPhase2 > 0 and autoReconfigureCount == 0 -> stop
                    try await engine.start()
                    guard engine.isEngineRunning == true && !engine.isManuallyStopped else {
                        engine.stop(manual: true)
                        return false
                    }
                    try? await Task.sleep(nanoseconds: 950_000_000)
                    let pktPhase2 = counter.value() - countAfterStop
                    let reconfCount = engine.autoReconfigureCount
                    engine.stop(manual: true)
                    guard !engine.isEngineRunning && engine.isManuallyStopped else {
                        return false
                    }
                    guard pktPhase2 > 0 && reconfCount == 0 else {
                        fputs("[SpeechEngine] verifyTrueStopAndResume phase2 failed: pktPhase2=\(pktPhase2), autoReconfigureCount=\(reconfCount)\n", stderr)
                        return false
                    }
                } catch {
                    fputs("[SpeechEngine] verifyTrueStopAndResume failed: \(error)\n", stderr)
                    engine.stop(manual: true)
                    return false
                }
            }
        }
        return true
    }

    func start() async throws {
        let alreadyRunning = beginStartStateUpdate()
        guard !alreadyRunning else { return }
        guard SpeechTranscriber.isAvailable else {
            throw NSError(domain: "SpeechEngine", code: 1, userInfo: [NSLocalizedDescriptionKey: "SpeechTranscriber unavailable"])
        }

        let desired = Locale(identifier: "zh-CN")
        let locale = await SpeechTranscriber.supportedLocale(equivalentTo: desired) ?? desired
        self.resolvedLocale = locale
        let probeTranscriber = SpeechTranscriber(locale: locale, preset: .progressiveTranscription)

        let status = await AssetInventory.status(forModules: [probeTranscriber])
        if status == .supported || status == .downloading {
            onStatusChange?("正在准备本地语音模型(\(locale.identifier))...")
            if let req = try await AssetInventory.assetInstallationRequest(supporting: [probeTranscriber]) {
                try await req.downloadAndInstall()
            }
        } else if status == .unsupported {
            throw NSError(domain: "SpeechEngine", code: 2, userInfo: [NSLocalizedDescriptionKey: "Locale \(locale.identifier) unsupported"])
        }

        try await rebuildSpeechAnalyzerPipeline(locale: locale)
        let activeDeviceName = try mountAndStartAudioHardware(reason: "start")
        installAudioHardwareListeners()
        setEngineRunning(true)
        onStatusChange?("本地语音已就绪 (\(activeDeviceName))")
        onDevicesChanged?(Self.listInputDevices(), currentSelectedDeviceUID)
        onOutputDevicesChanged?(Self.listOutputDevices())
    }

    private func scheduleAudioReconfigure() {
        stateLock.lock()
        let running = isRunning
        configRestartWorkItem?.cancel()
        configRestartWorkItem = nil
        reconfigureTask?.cancel()
        guard running else {
            reconfigureTask = nil
            stateLock.unlock()
            return
        }
        let task = Task<Void, Never> { [weak self] in
            try? await Task.sleep(nanoseconds: 350_000_000)
            guard !Task.isCancelled else { return }
            await self?.reconfigureAudioInputAsync()
        }
        reconfigureTask = task
        stateLock.unlock()
    }

    private func reconfigureAudioInputAsync() async {
        guard isEngineRunning else { return }
        incrementAutoReconfigureCount()
        cleanupCurrentAudioEngine()
        do {
            try await rebuildSpeechAnalyzerPipeline(locale: resolvedLocale)
            let activeDeviceName = try mountAndStartAudioHardware(reason: "reconfigure")
            setEngineRunning(true)
            onStatusChange?("音频设备已切换至 \(activeDeviceName)，语音流已自动恢复")
        } catch is CancellationError {
            return
        } catch {
            fputs("[SpeechEngine] Reconfigure restart failed: \(error)\n", stderr)
            onStatusChange?("音频恢复失败: \(error.localizedDescription)")
        }
    }

    func stop(manual: Bool = true) {
        let wasRunning = beginStopStateUpdate(manual: manual)
        uninstallAudioHardwareListeners()
        guard wasRunning else { return }
        cleanupCurrentAudioEngine()
        let old = takeAndClearPipelineForTeardown()
        old.continuation?.finish()
        old.analyzerTask?.cancel()
        old.resultsTask?.cancel()
        if let oldAnalyzer = old.analyzer {
            Task {
                await oldAnalyzer.cancelAndFinishNow()
            }
        }
    }

    private func handleTranscriberResult(_ result: SpeechTranscriber.Result) {
        let startSec = result.range.start.seconds
        let durationSec = max(0.0, result.range.duration.seconds)
        let endSec = startSec + durationSec
        let fullSegmentText = String(result.text.characters)
        let cleaned = fullSegmentText.trimmingCharacters(in: .whitespacesAndNewlines)

        stateLock.lock()
        guard isRunning else {
            stateLock.unlock()
            return
        }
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

    private func snapshotAudioProcessingState() -> (
        muted: Bool,
        manuallyStopped: Bool,
        monoFmt: AVAudioFormat?,
        pcmConv: AVAudioConverter?,
        speechConv: AnalyzerInputConverter?,
        continuation: AsyncStream<AnalyzerInput>.Continuation?
    ) {
        stateLock.lock()
        defer { stateLock.unlock() }
        return (isMuted, manuallyStopped, monoFloatFormat, pcmConverter, speechConverter, inputContinuation)
    }

    private func processAudioBuffer(_ buffer: AVAudioPCMBuffer, at when: AVAudioTime) {
        let snap = snapshotAudioProcessingState()
        if snap.muted || snap.manuallyStopped {
            return
        }

        guard let monoFmt = snap.monoFmt,
              let monoBuf = Self.extractMonoFloatBuffer(buffer, monoFormat: monoFmt) else {
            return
        }

        // Branch A: Feed native macOS SpeechAnalyzer with 1-ch Float32 buffer
        if let speechConverter = snap.speechConv, let continuation = snap.continuation {
            do {
                let inputs = try speechConverter.convert(monoBuf, at: when)
                var maxEnd: CMTime?
                var fallbackDur = CMTime.zero
                for item in inputs {
                    continuation.yield(item)
                    let dur = item.bufferDuration.isNumeric ? item.bufferDuration : .zero
                    if let start = item.bufferStartTime, start.isNumeric {
                        let end = CMTimeAdd(start, dur)
                        maxEnd = maxEnd.map { CMTimeMaximum($0, end) } ?? end
                    } else if dur > .zero {
                        fallbackDur = CMTimeAdd(fallbackDur, dur)
                    }
                }
                if maxEnd != nil || fallbackDur > .zero {
                    stateLock.lock()
                    if let end = maxEnd {
                        latestAudioEndTime = CMTimeMaximum(latestAudioEndTime, end)
                    } else {
                        latestAudioEndTime = CMTimeAdd(latestAudioEndTime, fallbackDur)
                    }
                    stateLock.unlock()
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
        guard let pcmConv = snap.pcmConv else { return }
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
        if manuallyStopped || isMuted {
            stateLock.unlock()
            return
        }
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
