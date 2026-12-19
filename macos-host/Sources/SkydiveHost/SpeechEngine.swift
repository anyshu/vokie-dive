import AppKit
import AVFoundation
import AudioToolbox
import CoreAudio
import Foundation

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

struct VokieSpeechAvailabilityInfo: Sendable {
    let available: Bool
    let opusAvailable: Bool
    let localeID: String
    let assetStatus: String
    let authSource: String
    let model: String
    let quicEndpoint: String
    let wssEndpoint: String
    let transportPolicy: String
}

final class SpeechEngine: @unchecked Sendable {
    private static let selectedMicDefaultsKey = "skydive.selectedMicUID"
    static let voiceEngineDefaultsKey = "skydive.voiceEngineMode"
    private static weak var activeInstance: SpeechEngine?

    var onTranscript: ((String, Bool) -> Void)? {
        didSet {
            vokieAsr.onTranscript = onTranscript
            localDuplexAsr.onTranscript = onTranscript
        }
    }
    var onAudioPacket160ms: ((Data) -> Void)?
    var onStatusChange: ((String) -> Void)? {
        didSet {
            vokieAsr.onStatusChange = onStatusChange
            localDuplexAsr.onStatusChange = onStatusChange
        }
    }
    var onLocalVAD: ((Double, Bool) -> Void)? {
        didSet {
            localDuplexAsr.onVADLevel = onLocalVAD
        }
    }
    var onInstantCommandExecuted: ((String, String, Int) -> Void)? {
        didSet {
            localDuplexAsr.onInstantCommand = onInstantCommandExecuted
        }
    }
    var suppressLocalInstantCommands: () -> Bool = { false } {
        didSet {
            localDuplexAsr.suppressInstantCommands = suppressLocalInstantCommands
        }
    }
    var onVoiceEngineModeChanged: ((VoiceEngineMode) -> Void)?
    var onDevicesChanged: (([AudioInputDeviceInfo], String) -> Void)?
    var onOutputDevicesChanged: (([AudioOutputDeviceInfo]) -> Void)?

    private let connectRemoteAsr: Bool
    private let vokieAsr = VokieContinuousAsrManager()
    private let localDuplexAsr = LocalFullDuplexAsrManager()

    private let audioEngineLock = NSRecursiveLock()
    private var engine: AVAudioEngine? = nil
    private var hasActiveInputTap: Bool = false
    private var pcmConverter: AVAudioConverter?
    private var monoFloatFormat: AVAudioFormat?
    private var activeInputFormat: AVAudioFormat?
    private var activeSampleRate: Double?
    private var activeChannelCount: AVAudioChannelCount?
    private var audioRunningSinceUptime: TimeInterval?
    private var audioRestartCount: Int = 0
    private var reconfigureTask: Task<Void, Never>?
    private let targetPCMFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16,
        sampleRate: 16000,
        channels: 1,
        interleaved: true
    )!

    private let stateLock = NSLock()
    private var pcmAccumulator = Data()
    private var isMuted = false
    private var isRunning = false
    private var manuallyStopped = false
    private var pausedBySystemSleepOrLock = false
    private(set) var isAECEnabled = false
    private var selectedDeviceUID: String = UserDefaults.standard.string(forKey: SpeechEngine.selectedMicDefaultsKey) ?? ""
    private var voiceEngineMode: VoiceEngineMode = {
        if let saved = VoiceEngineMode.parse(UserDefaults.standard.string(forKey: SpeechEngine.voiceEngineDefaultsKey)) {
            return saved
        }
        if let env = VoiceEngineMode.parse(ProcessInfo.processInfo.environment["SKYDIVE_VOICE_ENGINE"]) {
            return env
        }
        return .vokie
    }()
    private var configObserver: NSObjectProtocol?
    private var sleepObserver: NSObjectProtocol?
    private var wakeObserver: NSObjectProtocol?
    private var screenLockObserver: NSObjectProtocol?
    private var screenUnlockObserver: NSObjectProtocol?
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

    init(connectRemoteAsr: Bool = true) {
        self.connectRemoteAsr = connectRemoteAsr
        if connectRemoteAsr {
            Self.activeInstance = self
        }
    }

    deinit {
        vokieAsr.stop()
        localDuplexAsr.stop()
        uninstallAudioHardwareListeners()
        uninstallSystemSleepAndLockObservers()
    }

    var currentVoiceEngineMode: VoiceEngineMode {
        stateLock.lock()
        defer { stateLock.unlock() }
        return voiceEngineMode
    }

    func selectVoiceEngineMode(_ mode: VoiceEngineMode) {
        let (changed, wasRunning): (Bool, Bool) = {
            stateLock.lock()
            defer { stateLock.unlock() }
            if voiceEngineMode == mode {
                return (false, isRunning)
            }
            voiceEngineMode = mode
            UserDefaults.standard.set(mode.rawValue, forKey: Self.voiceEngineDefaultsKey)
            return (true, isRunning)
        }()
        guard changed else { return }
        onVoiceEngineModeChanged?(mode)
        guard wasRunning else {
            onStatusChange?("语音引擎已切换为 \(mode.shortLabel)")
            return
        }
        Task { [weak self] in
            guard let self else { return }
            self.vokieAsr.stop()
            self.localDuplexAsr.stop()
            if mode == .localDuplex {
                let speechOK = await LocalFullDuplexAsrManager.requestSpeechAuthorization()
                if !speechOK {
                    self.onStatusChange?("未授予系统语音识别权限（请在系统设置→隐私与安全性→语音识别中开启）")
                }
            }
            self.cleanupCurrentAudioEngine()
            do {
                let activeDeviceName = try self.mountAndStartAudioHardware(reason: "voice_mode_switch")
                self.setEngineRunning(true)
                self.startActiveAsrBackend(deviceName: activeDeviceName)
            } catch {
                fputs("[SpeechEngine] Voice mode switch failed: \(error)\n", stderr)
                self.onStatusChange?("切换语音引擎失败: \(error.localizedDescription)")
            }
        }
    }

    private func startActiveAsrBackend(deviceName: String) {
        let mode = currentVoiceEngineMode
        if mode == .localDuplex {
            vokieAsr.stop()
            let fmt: AVAudioFormat? = audioEngineLock.withLock { activeInputFormat }
            if let fmt {
                localDuplexAsr.start(inputFormat: fmt, deviceName: deviceName)
            } else {
                onStatusChange?("本机全双工语音初始化失败：缺少音频格式")
            }
        } else {
            localDuplexAsr.stop()
            if connectRemoteAsr {
                onStatusChange?("正在连接 Vokie ASR (\(deviceName))...")
                vokieAsr.start(deviceName: deviceName)
            }
        }
    }

    static let maxAudioRestarts = 6
    static let audioRestartResetStableSeconds: TimeInterval = 3.0

    static func shouldIgnoreBenignAudioConfigChange(
        engineRunning: Bool,
        currentSampleRate: Double,
        currentChannelCount: AVAudioChannelCount,
        activeSampleRate: Double?,
        activeChannelCount: AVAudioChannelCount?
    ) -> Bool {
        guard engineRunning,
              currentSampleRate > 0,
              currentChannelCount > 0,
              let activeSampleRate,
              let activeChannelCount,
              activeSampleRate > 0,
              activeChannelCount > 0 else {
            return false
        }
        return currentSampleRate == activeSampleRate && currentChannelCount == activeChannelCount
    }

    private func installSystemSleepAndLockObservers() {
        guard sleepObserver == nil else { return }
        let wsCenter = NSWorkspace.shared.notificationCenter
        sleepObserver = wsCenter.addObserver(
            forName: NSWorkspace.willSleepNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.handleSystemSuspend(reason: "sleep")
        }
        wakeObserver = wsCenter.addObserver(
            forName: NSWorkspace.didWakeNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.handleSystemResume(reason: "wake")
        }
        let distCenter = DistributedNotificationCenter.default()
        screenLockObserver = distCenter.addObserver(
            forName: Notification.Name("com.apple.screenIsLocked"),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.handleSystemSuspend(reason: "screen_lock")
        }
        screenUnlockObserver = distCenter.addObserver(
            forName: Notification.Name("com.apple.screenIsUnlocked"),
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.handleSystemResume(reason: "screen_unlock")
        }
    }

    private func uninstallSystemSleepAndLockObservers() {
        let wsCenter = NSWorkspace.shared.notificationCenter
        if let obs = sleepObserver { wsCenter.removeObserver(obs); sleepObserver = nil }
        if let obs = wakeObserver { wsCenter.removeObserver(obs); wakeObserver = nil }
        let distCenter = DistributedNotificationCenter.default()
        if let obs = screenLockObserver { distCenter.removeObserver(obs); screenLockObserver = nil }
        if let obs = screenUnlockObserver { distCenter.removeObserver(obs); screenUnlockObserver = nil }
    }

    private func handleSystemSuspend(reason: String) {
        let shouldPause: Bool = {
            stateLock.lock()
            defer { stateLock.unlock() }
            guard isRunning && !manuallyStopped else { return false }
            pausedBySystemSleepOrLock = true
            return true
        }()
        guard shouldPause else { return }
        fputs("[SpeechEngine] Suspending mic capture on \(reason)\n", stderr)
        vokieAsr.stop()
        localDuplexAsr.stop()
        cleanupCurrentAudioEngine()
    }

    private func handleSystemResume(reason: String) {
        let shouldResume: Bool = {
            stateLock.lock()
            defer { stateLock.unlock() }
            guard pausedBySystemSleepOrLock && !manuallyStopped else { return false }
            pausedBySystemSleepOrLock = false
            return isRunning
        }()
        guard shouldResume else { return }
        fputs("[SpeechEngine] Resuming mic capture on \(reason)\n", stderr)
        Task { [weak self] in
            try? await Task.sleep(nanoseconds: 500_000_000)
            guard let self, self.isEngineRunning, !self.isManuallyStopped else { return }
            do {
                let devName = try self.mountAndStartAudioHardware(reason: reason)
                self.startActiveAsrBackend(deviceName: devName)
            } catch {
                fputs("[SpeechEngine] Resume after \(reason) failed: \(error)\n", stderr)
            }
        }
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
        if #available(macOS 27.0, *) {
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
        } else {
            guard let au = inputNode.audioUnit else { return kAudioUnitErr_InvalidElement }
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
            activeInputFormat = nil
            activeSampleRate = nil
            activeChannelCount = nil
            audioRunningSinceUptime = nil
            return
        }
        engine = nil
        activeInputFormat = nil
        activeSampleRate = nil
        activeChannelCount = nil
        audioRunningSinceUptime = nil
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
        activeInputFormat = hwFormat
        activeSampleRate = hwFormat.sampleRate
        activeChannelCount = hwFormat.channelCount

        Self.safeRemoveInputTap(on: targetEngine)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { [weak self] buffer, _ in
            self?.processAudioBuffer(buffer)
        }
        return hwFormat
    }

    private func finalizeMountedEngine(_ newEng: AVAudioEngine) {
        audioEngineLock.lock()
        self.engine = newEng
        self.hasActiveInputTap = true
        self.audioRunningSinceUptime = ProcessInfo.processInfo.systemUptime
        let mountedRate = self.activeSampleRate
        let mountedChannels = self.activeChannelCount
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
            let currentFmt = newEng.inputNode.outputFormat(forBus: 0)
            if newSig == prevSig && Self.shouldIgnoreBenignAudioConfigChange(
                engineRunning: newEng.isRunning,
                currentSampleRate: currentFmt.sampleRate,
                currentChannelCount: currentFmt.channelCount,
                activeSampleRate: mountedRate,
                activeChannelCount: mountedChannels
            ) {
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

        // Local Full-Duplex mode disables VPIO voice processing (pure AUHAL) to prevent macOS audio reconnect loops.
        let useVPIO = selUID.isEmpty && currentVoiceEngineMode == .vokie
        if useVPIO {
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
                    try? vpioEng.inputNode.setVoiceProcessingEnabled(false)
                    vpioEng.reset()
                    return true
                }
            } catch {
                vpioEng.inputNode.removeTap(onBus: 0)
                vpioEng.stop()
                try? vpioEng.inputNode.setVoiceProcessingEnabled(false)
                vpioEng.reset()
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

    static func checkAvailability() async -> VokieSpeechAvailabilityInfo {
        let opusOK = VokieOpusFrameEncoder.isAvailable()
        let resolved = VokieAsrConfigResolver.resolve()
        return VokieSpeechAvailabilityInfo(
            available: opusOK,
            opusAvailable: opusOK,
            localeID: resolved.language ?? "auto",
            assetStatus: "vokie-cloud (\(resolved.authSourceDescription))",
            authSource: resolved.authSourceDescription,
            model: resolved.model,
            quicEndpoint: resolved.quicURL,
            wssEndpoint: resolved.wssURL,
            transportPolicy: resolved.transportPolicy.rawValue
        )
    }

    func setMuted(_ muted: Bool) {
        stateLock.lock()
        isMuted = muted
        stateLock.unlock()
    }

    func commitUtterance() {
        if currentVoiceEngineMode == .localDuplex {
            localDuplexAsr.commitUtterance()
        } else {
            vokieAsr.commitUtterance()
        }
    }

    func prepareFinalize(quietMarginSec: Double = 0.16) {
        if currentVoiceEngineMode == .localDuplex {
            localDuplexAsr.prepareFinalize(quietDuration: quietMarginSec)
        } else {
            _ = quietMarginSec
            vokieAsr.prepareFinalize()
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

    /// Verifies 2 cycles of live `AVAudioEngine` -> 16 kHz mono Int16 -> 20 ms AudioToolbox Opus pipeline rebuild.
    static func verifyMicSwitchPipelineRebuild() async -> Bool {
        guard AVCaptureDevice.authorizationStatus(for: .audio) == .authorized else {
            return true
        }
        guard let targetFmt = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: 16000,
            channels: 1,
            interleaved: true
        ) else {
            return false
        }

        let defaultID = defaultInputDeviceID()
        for cycle in 1...2 {
            guard let opusEnc = VokieOpusFrameEncoder.makeIfAvailable() else {
                return false
            }
            let eng = AVAudioEngine()
            _ = setInputDevice(defaultID, on: eng.inputNode)
            let hwFormat = eng.inputNode.outputFormat(forBus: 0)
            guard hwFormat.sampleRate > 0 && hwFormat.channelCount > 0,
                  let monoFmt = AVAudioFormat(
                      commonFormat: .pcmFormatFloat32,
                      sampleRate: hwFormat.sampleRate,
                      channels: 1,
                      interleaved: false
                  ),
                  let pcmConv = AVAudioConverter(from: monoFmt, to: targetFmt) else {
                return false
            }

            final class OpusPacketTracker: @unchecked Sendable {
                private let lock = NSLock()
                private var frames = 0
                private var failed = false
                func record(count: Int) { lock.lock(); frames += count; lock.unlock() }
                func markFailed() { lock.lock(); failed = true; lock.unlock() }
                func snapshot() -> (Int, Bool) { lock.lock(); defer { lock.unlock() }; return (frames, failed) }
            }
            let tracker = OpusPacketTracker()

            eng.inputNode.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { buffer, _ in
                guard let monoBuf = extractMonoFloatBuffer(buffer, monoFormat: monoFmt) else { return }
                let ratio = targetFmt.sampleRate / monoBuf.format.sampleRate
                let cap = AVAudioFrameCount(max(64, Int(ceil(Double(monoBuf.frameLength) * ratio)) + 16))
                guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFmt, frameCapacity: cap) else { return }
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
                guard status != .error, err == nil, outBuf.frameLength > 0,
                      let int16Ptr = outBuf.int16ChannelData?[0] else {
                    return
                }
                let pcmData = Data(bytes: int16Ptr, count: Int(outBuf.frameLength) * 2)
                do {
                    let opusFrames = try opusEnc.encode(pcm: pcmData)
                    tracker.record(count: opusFrames.count)
                } catch {
                    tracker.markFailed()
                }
            }
            eng.prepare()
            do {
                try eng.start()
            } catch {
                eng.inputNode.removeTap(onBus: 0)
                eng.stop()
                fputs("[SpeechEngine] verifyMicSwitchPipelineRebuild cycle \(cycle) start error: \(error)\n", stderr)
                return false
            }

            for _ in 0..<10 {
                try? await Task.sleep(nanoseconds: 50_000_000)
                let (cnt, failed) = tracker.snapshot()
                if failed || cnt > 0 {
                    break
                }
            }
            eng.inputNode.removeTap(onBus: 0)
            eng.stop()
            eng.reset()

            let (_, didFail) = tracker.snapshot()
            let flushed = (try? opusEnc.finish()) ?? []
            if didFail || flushed.isEmpty {
                fputs("[SpeechEngine] verifyMicSwitchPipelineRebuild cycle \(cycle) failed=\(didFail) flushed=\(flushed.count)\n", stderr)
                return false
            }
        }
        return true
    }

    /// Offline self-test of Vokie QUIC+Opus / WSS VOPU codecs, nack backfill ring, URL derivation, and UtteranceSlicer.
    static func verifyVokieAsrStack() -> Bool {
        // 1. AudioToolbox 16 kHz mono 20 ms Opus encoding
        guard let encoder = VokieOpusFrameEncoder.makeIfAvailable() else {
            fputs("[SpeechEngine] verifyVokieAsrStack: VokieOpusFrameEncoder unavailable\n", stderr)
            return false
        }
        var syntheticPcm = Data(capacity: 640 * 5)
        for i in 0..<(320 * 5) {
            let sample = Int16(clamping: Int(8000.0 * sin(2.0 * Double.pi * 440.0 * Double(i) / 16000.0)))
            var le = sample.littleEndian
            withUnsafeBytes(of: &le) { syntheticPcm.append(contentsOf: $0) }
        }
        guard let opusFrames = try? encoder.encode(pcm: syntheticPcm),
              opusFrames.count == 5,
              let tailFrames = try? encoder.finish(),
              !tailFrames.isEmpty else {
            fputs("[SpeechEngine] verifyVokieAsrStack: Opus frame count mismatch\n", stderr)
            return false
        }

        // 2. QUIC 12-byte datagram + Control Stream framing + Backfill framing + RingBuffer replay
        var ring = VokieQuicOpusRingBuffer(capacity: 8)
        for (idx, payload) in opusFrames.enumerated() {
            guard (try? VokieOpusTocParser.samples16k(in: payload)) == 320 else {
                return false
            }
            let dgram = VokieQuicOpusFrame(
                flags: 0,
                frameSamples: 320,
                seq: UInt32(idx),
                sampleOffset: UInt32(idx * 320),
                opus: payload
            )
            let wire = dgram.encoded()
            guard let decoded = try? VokieQuicOpusFrame.decode(wire),
                  decoded == dgram,
                  !decoded.isBackfill else {
                return false
            }
            ring.store(dgram)
        }
        let nackReplay = ring.frames(for: [1, 3])
        guard nackReplay.count == 2,
              let bfWire = try? VokieQuicBackfillFraming.encode(nackReplay[0]),
              let bfDecoded = try? VokieQuicBackfillFraming.decode(bfWire),
              bfDecoded.isBackfill,
              bfDecoded.seq == 1,
              bfDecoded.opus == opusFrames[1] else {
            fputs("[SpeechEngine] verifyVokieAsrStack: QUIC backfill codec failed\n", stderr)
            return false
        }

        guard let startJson = try? VokieRealtimeOutboundEncoder.start(
            model: "vokie-streaming-asr",
            language: "zh",
            hotwords: "Antigravity、网易云音乐",
            finalizationMode: .streamOnly,
            audioFormat: .opus,
            isQuic: true
        ), let authJson = try? VokieRealtimeOutboundEncoder.auth(token: "test-token"),
           let framed1 = try? VokieQuicControlFraming.frame(authJson),
           let framed2 = try? VokieQuicControlFraming.frame(startJson) else {
            return false
        }
        var combinedStream = Data()
        combinedStream.append(framed1)
        combinedStream.append(framed2)
        var parser = VokieQuicControlStreamParser()
        let splitIdx = 7
        guard let partA = try? parser.append(Data(combinedStream.prefix(splitIdx))),
              partA.isEmpty,
              let partB = try? parser.append(Data(combinedStream.dropFirst(splitIdx))),
              partB.count == 2,
              partB[0] == authJson,
              partB[1] == startJson else {
            fputs("[SpeechEngine] verifyVokieAsrStack: QUIC control parser failed\n", stderr)
            return false
        }

        // 3. WSS VOPU (opus-frames-v1) packetizer + timeline round-trip
        let packetizer = VokieOpusPacketizer(framesPerPacket: 2, startSample: 0)
        guard let vopuPkts = try? packetizer.append(opusFrames),
              vopuPkts.count == 2,
              let vopuTail = try? packetizer.flush(),
              vopuTail.count == 1,
              let decodedVopu = try? VokieVopuPacketCodec.decode(vopuPkts[0]),
              decodedVopu.frames.count == 2,
              decodedVopu.sampleCount == 640,
              decodedVopu.startSample == 0,
              decodedVopu.endSample == 640 else {
            fputs("[SpeechEngine] verifyVokieAsrStack: VOPU codec failed\n", stderr)
            return false
        }

        // 4. UtteranceSlicer: multi-clause, early Jev commit suppression, and same-fid continuation stripping
        var slicer = VokieUtteranceSlicer()
        guard slicer.applyPartial(id: 1, text: "打开网易")?.text == "打开网易",
              slicer.applyFinal(VokieRealtimeFinalSegment(fid: 1, kind: nil, text: "打开网易云音乐，", startTime: 0, endTime: 1))?.text == "打开网易云音乐，",
              slicer.applyPartial(id: 2, text: "播放刘德华")?.text == "打开网易云音乐，播放刘德华" else {
            return false
        }
        // Early Jev commit while segment 2 is still partial!
        slicer.commitUtterance()
        // Late punctuation update / final for segment 2 must be suppressed:
        guard slicer.applyPartial(id: 2, text: "播放刘德华。") == nil,
              slicer.applyFinal(VokieRealtimeFinalSegment(fid: 2, kind: nil, text: "播放刘德华。", startTime: 1, endTime: 2)) == nil else {
            fputs("[SpeechEngine] verifyVokieAsrStack: early commit duplicate suppression failed\n", stderr)
            return false
        }
        // Early commit followed immediately by continuation inside same server fid=3:
        _ = slicer.applyPartial(id: 3, text: "往下滑")
        slicer.commitUtterance()
        guard slicer.applyPartial(id: 3, text: "往下滑，点第一个")?.text == "点第一个",
              slicer.applyFinal(VokieRealtimeFinalSegment(fid: 3, kind: nil, text: "往下滑，点第一个。", startTime: 2, endTime: 4))?.text == "点第一个。" else {
            fputs("[SpeechEngine] verifyVokieAsrStack: same-fid continuation strip failed\n", stderr)
            return false
        }
        slicer.commitUtterance()

        // 5. Endpoint derivation check
        let derivedQuic = VokieAsrConfigResolver.deriveQuicURL(
            fromWebSocketURL: "wss://asr.example.com/v1/realtime/transcriptions"
        )
        guard derivedQuic == "https://asr.example.com/v1/realtime/transcriptions/quic" else {
            return false
        }

        return true
    }

    private func beginStartStateUpdate() -> Bool {
        stateLock.lock()
        manuallyStopped = false
        _autoReconfigureCount = 0
        pcmAccumulator.removeAll(keepingCapacity: true)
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
        pcmAccumulator.removeAll(keepingCapacity: true)
        stateLock.unlock()
        return wasRunning
    }

    static func verifyTrueStopAndResume() async -> Bool {
        let engine = SpeechEngine(connectRemoteAsr: false)
        engine.stop(manual: true)
        guard engine.isManuallyStopped == true && engine.isEngineRunning == false else {
            return false
        }
        engine.selectInputDevice(uid: "")
        guard engine.isEngineRunning == false else {
            return false
        }
        if AVCaptureDevice.authorizationStatus(for: .audio) == .authorized {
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
        return true
    }

    func start() async throws {
        let alreadyRunning = beginStartStateUpdate()
        guard !alreadyRunning else { return }

        if currentVoiceEngineMode == .localDuplex {
            _ = await LocalFullDuplexAsrManager.requestSpeechAuthorization()
        }
        audioRestartCount = 0
        let activeDeviceName = try mountAndStartAudioHardware(reason: "start")
        installAudioHardwareListeners()
        installSystemSleepAndLockObservers()
        setEngineRunning(true)

        startActiveAsrBackend(deviceName: activeDeviceName)
        onDevicesChanged?(Self.listInputDevices(), currentSelectedDeviceUID)
        onOutputDevicesChanged?(Self.listOutputDevices())
        onVoiceEngineModeChanged?(currentVoiceEngineMode)
    }

    private func scheduleAudioReconfigure() {
        let nowUptime = ProcessInfo.processInfo.systemUptime
        stateLock.lock()
        let running = isRunning
        if let since = audioRunningSinceUptime, (nowUptime - since) >= Self.audioRestartResetStableSeconds {
            audioRestartCount = 0
        }
        configRestartWorkItem?.cancel()
        configRestartWorkItem = nil
        reconfigureTask?.cancel()
        guard running else {
            reconfigureTask = nil
            stateLock.unlock()
            return
        }
        audioRestartCount += 1
        let restarts = audioRestartCount
        if restarts > Self.maxAudioRestarts {
            reconfigureTask = nil
            stateLock.unlock()
            fputs("[SpeechEngine] Audio restart cap reached (\(Self.maxAudioRestarts)); pausing auto-reconfigure\n", stderr)
            onStatusChange?("音频设备频繁变动，已暂停自动重连（可点击重新开始）")
            return
        }
        let task = Task<Void, Never> { [weak self] in
            try? await Task.sleep(nanoseconds: 250_000_000)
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
            let activeDeviceName = try mountAndStartAudioHardware(reason: "reconfigure")
            setEngineRunning(true)
            if currentVoiceEngineMode == .localDuplex {
                startActiveAsrBackend(deviceName: activeDeviceName)
            } else if connectRemoteAsr {
                vokieAsr.updateDeviceName(activeDeviceName)
            } else {
                onStatusChange?("音频设备已切换至 \(activeDeviceName)")
            }
        } catch is CancellationError {
            return
        } catch {
            fputs("[SpeechEngine] Reconfigure restart failed: \(error)\n", stderr)
            onStatusChange?("音频恢复失败: \(error.localizedDescription)")
        }
    }

    func stop(manual: Bool = true) {
        let wasRunning = beginStopStateUpdate(manual: manual)
        stateLock.lock()
        pausedBySystemSleepOrLock = false
        stateLock.unlock()
        uninstallAudioHardwareListeners()
        uninstallSystemSleepAndLockObservers()
        vokieAsr.stop()
        localDuplexAsr.stop()
        guard wasRunning else { return }
        cleanupCurrentAudioEngine()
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
        pcmConv: AVAudioConverter?
    ) {
        stateLock.lock()
        defer { stateLock.unlock() }
        return (isMuted, manuallyStopped, monoFloatFormat, pcmConverter)
    }

    private func processAudioBuffer(_ buffer: AVAudioPCMBuffer) {
        let snap = snapshotAudioProcessingState()
        if snap.muted || snap.manuallyStopped {
            return
        }

        if currentVoiceEngineMode == .localDuplex {
            localDuplexAsr.appendAudioBuffer(buffer)
            return
        }

        guard let monoFmt = snap.monoFmt,
              let monoBuf = Self.extractMonoFloatBuffer(buffer, monoFormat: monoFmt),
              let pcmConv = snap.pcmConv else {
            return
        }

        // Convert 1-ch Float32 hardware buffer to 16 kHz mono Int16 PCM once for both branches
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
        let rawBytes = Data(bytes: int16Ptr, count: frameCount * 2)

        // Branch A: Immediately stream 16 kHz PCM into Vokie QUIC+Opus (20 ms datagrams / VOPU packets)
        if connectRemoteAsr {
            vokieAsr.send(pcm16: rawBytes)
            // Compute lightweight <10ms CoreAudio RMS speech-onset for SoftHold even in default .vokie mode
            var sumSq: Double = 0
            let sampleStep = max(1, frameCount / 160)
            var count = 0
            var idx = 0
            while idx < frameCount {
                let s = Double(int16Ptr[idx]) / 32768.0
                sumSq += s * s
                count += 1
                idx += sampleStep
            }
            if count > 0 {
                let rms = sqrt(sumSq / Double(count))
                let prob = min(1.0, max(0.0, rms * 14.0))
                let inSpeechNow = rms >= 0.025
                onLocalVAD?(prob, inSpeechNow)
            }
        }

        // Branch B: Emit 5120-byte (160 ms) 16 kHz Int16 PCM chunks to Jev VAD / Turn / Speaker worker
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
