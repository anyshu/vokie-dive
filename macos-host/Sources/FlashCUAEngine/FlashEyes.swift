import AppKit
import CoreImage
import CLiveNet
import Foundation
import ScreenCaptureKit

/// Captures a display (excluding our own app windows) and computes 32x32 tile diffs
/// encoded as H.265 (VideoToolbox) or lossless KEY1/RTD1 tiles.
final class FlashEyes: NSObject, SCStreamOutput, SCStreamDelegate {
    private var w: Int
    private var h: Int
    static let tile = 32

    private var stream: SCStream?
    private var newest: CVPixelBuffer?
    private var shownAt = 0.0
    private let lock = NSLock()
    private let q = DispatchQueue(label: "flashcua.eyes", qos: .userInteractive)
    var exactOnly = false
    var fps = 60

    private var prev: [UInt8]
    private var have = false
    private var video: FlashVideo?
    private var alone = true
    private var again = true
    private var filmed: UInt16 = 0
    private var open = false
    private(set) var came = 0
    private(set) var area = CGRect.zero
    private var captureID = 0

    /// Optional agent pointer provider (in global points) so we report the virtual cursor position
    /// and hide the real OS pointer from the captured stream.
    nonisolated(unsafe) var agentPointer: (() -> CGPoint)?
    var onBlind: (() -> Void)?

    var width: Int { lock.withLock { w } }
    var height: Int { lock.withLock { h } }

    init(width: Int = 1280, height: Int = 736, exactOnly: Bool = false) {
        self.w = (width >= 32 && width % 32 == 0) ? width : 1280
        self.h = (height >= 32 && height % 32 == 0) ? height : 736
        self.exactOnly = exactOnly
        self.prev = [UInt8](repeating: 0, count: self.w * self.h * 4)
        super.init()
    }

    func configure(width: Int, height: Int, exactOnly: Bool) {
        let validW = (width >= 32 && width % 32 == 0) ? width : 1280
        let validH = (height >= 32 && height % 32 == 0) ? height : 736
        lock.lock()
        let sizeChanged = (validW != w || validH != h)
        self.exactOnly = exactOnly
        if sizeChanged {
            w = validW
            h = validH
            prev = [UInt8](repeating: 0, count: w * h * 4)
            have = false
            video = nil
            alone = true
            again = true
            newest = nil
        }
        lock.unlock()
    }

    func forget() {
        lock.lock()
        again = true
        lock.unlock()
    }

    private func begin() -> Int {
        lock.lock()
        defer { lock.unlock() }
        captureID += 1
        return captureID
    }

    private func install(_ source: SCStream, in frame: CGRect, for id: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard id == captureID else { return false }
        stream = source
        area = frame
        open = true
        return true
    }

    private func current(_ source: SCStream) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return stream === source
    }

    func start(window pid: pid_t? = nil) async throws {
        let id = begin()
        let (capW, capH) = lock.withLock { (w, h) }
        let frame: CGRect
        let c = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        let filter: SCContentFilter
        if let pid {
            guard let win = c.windows.filter({ $0.owningApplication?.processID == pid && $0.frame.width > 200 }).max(by: { $0.frame.width < $1.frame.width }) else {
                throw NSError(domain: "FlashEyes", code: 1, userInfo: [NSLocalizedDescriptionKey: "No window found for pid \(pid)"])
            }
            filter = SCContentFilter(desktopIndependentWindow: win)
            frame = win.frame
        } else {
            let main = CGMainDisplayID()
            guard let d = c.displays.first(where: { $0.displayID == main }) ?? c.displays.first else {
                throw NSError(domain: "FlashEyes", code: 2, userInfo: [NSLocalizedDescriptionKey: "No display available"])
            }
            filter = SCContentFilter(display: d, excludingApplications: c.applications.filter { $0.processID == getpid() }, exceptingWindows: [])
            frame = d.frame
        }
        let s = SCStreamConfiguration()
        s.width = capW
        s.height = capH
        s.scalesToFit = true
        s.preservesAspectRatio = false
        s.pixelFormat = kCVPixelFormatType_32BGRA
        s.colorSpaceName = CGColorSpace.sRGB
        s.minimumFrameInterval = CMTime(value: 1, timescale: CMTimeScale(fps))
        s.queueDepth = 4
        s.showsCursor = agentPointer == nil
        s.ignoreShadowsSingleWindow = true
        s.capturesAudio = false

        let st = SCStream(filter: filter, configuration: s, delegate: self)
        try st.addStreamOutput(self, type: .screen, sampleHandlerQueue: q)
        guard install(st, in: frame, for: id) else {
            throw CancellationError()
        }
        try await st.startCapture()
        if !current(st) {
            st.stopCapture { _ in }
            throw CancellationError()
        }
    }

    func stream(_ s: SCStream, didOutputSampleBuffer b: CMSampleBuffer, of t: SCStreamOutputType) {
        guard t == .screen,
              let a = (CMSampleBufferGetSampleAttachmentsArray(b, createIfNecessary: false) as? [[SCStreamFrameInfo: Any]])?.first,
              let st = a[.status] as? Int,
              st == SCFrameStatus.complete.rawValue,
              let p = b.imageBuffer else {
            return
        }
        let at = (a[.displayTime] as? UInt64).map { FlashClock.ms($0) } ?? FlashClock.ms()
        lock.lock()
        if open, s === stream {
            newest = p
            shownAt = at
            came += 1
        }
        lock.unlock()
    }

    func stream(_ s: SCStream, didStopWithError e: Error) {
        fputs("[FlashEyes] capture stopped: \(e.localizedDescription)\n", stderr)
        if current(s) {
            blind()
        }
    }

    func blind() {
        lock.lock()
        let was = open
        newest = nil
        again = true
        lock.unlock()
        if was { onBlind?() }
    }

    func stop() {
        lock.lock()
        captureID += 1
        let previous = stream
        stream = nil
        open = false
        newest = nil
        again = true
        have = false
        video = nil
        alone = true
        lock.unlock()
        previous?.stopCapture { _ in }
    }

    func look(rate: () -> Double = { 1e9 }) -> (payload: Data, whole: Bool, shown: Double, tiles: Int, width: Int, height: Int)? {
        lock.lock()
        let p = newest
        let at = shownAt
        let fresh = again
        let curW = w
        let curH = h
        let useExactOnly = exactOnly
        if p != nil { again = false }
        lock.unlock()

        guard let p else { return nil }
        guard CVPixelBufferGetWidth(p) == curW, CVPixelBufferGetHeight(p) == curH else {
            return nil
        }

        if fresh {
            have = false
            alone = true
        }

        CVPixelBufferLockBaseAddress(p, .readOnly)
        defer { CVPixelBufferUnlockBaseAddress(p, .readOnly) }
        guard let baseAddr = CVPixelBufferGetBaseAddress(p) else { return nil }

        let t = FlashEyes.tile
        let tw = curW / t
        let th = curH / t
        let stride = CVPixelBufferGetBytesPerRow(p)
        let src = baseAddr.assumingMemoryBound(to: UInt8.self)

        lock.lock()
        defer { lock.unlock() }
        guard w == curW, h == curH, prev.count == curW * curH * 4 else { return nil }

        var mask = [UInt8](repeating: 0, count: tw * th)
        let first = !have
        have = true

        return prev.withUnsafeMutableBufferPointer { prevBuf in
            mask.withUnsafeMutableBufferPointer { maskBuf in
                let old = prevBuf.baseAddress!
                let m = maskBuf.baseAddress!
                DispatchQueue.concurrentPerform(iterations: th) { y in
                    for r in y * t..<(y + 1) * t {
                        let a = src + r * stride
                        let b = old + r * curW * 4
                        if memcmp(a, b, curW * 4) != 0 {
                            for x in 0..<tw where m[y * tw + x] == 0 {
                                if FlashEyes.differs(a + x * t * 4, b + x * t * 4) {
                                    m[y * tw + x] = 1
                                }
                            }
                        }
                    }
                    for x in 0..<tw where first || m[y * tw + x] != 0 {
                        for r in y * t..<(y + 1) * t {
                            memcpy(old + (r * curW + x * t) * 4, src + r * stride + x * t * 4, t * 4)
                        }
                    }
                }
                let list = (0..<tw * th).filter { first || m[$0] != 0 }
                if list.isEmpty {
                    return (Data(), false, at, 0, curW, curH)
                }
                var bits = [UInt8](repeating: 0, count: (tw * th + 7) / 8)
                for i in list {
                    bits[i >> 3] |= 1 << UInt8(i & 7)
                }

                let mbit = max(1, rate() / 1e6)
                let c = Double(list.count)
                let exact = c * (0.0077 + 8 / mbit)
                let film = 13 + 0.3 * Double(list.count) / mbit
                if !useExactOnly && (first || film < exact) {
                    if video == nil {
                        video = FlashVideo(curW, curH, quality: 0.75, full: true, real: false)
                    }
                    if let x = video?.encode(p, alone: alone) {
                        let a = alone
                        alone = false
                        if a { filmed = 0 }
                        var d = Data("H265".utf8)
                        d.append(a ? 1 : 0)
                        d.append(UInt8(t))
                        d.append(UInt8(filmed & 255))
                        d.append(UInt8(filmed >> 8))
                        filmed &+= 1
                        d.append(contentsOf: bits)
                        d.append(x)
                        return (d, first, at, list.count, curW, curH)
                    }
                    video = nil
                    alone = true
                }

                if first {
                    var rgb = [UInt8](repeating: 0, count: curW * curH * 3)
                    rgb.withUnsafeMutableBufferPointer { o in
                        var k = 0
                        for i in 0..<(curW * curH) {
                            o[k] = old[i * 4 + 2]
                            o[k + 1] = old[i * 4 + 1]
                            o[k + 2] = old[i * 4]
                            k += 3
                        }
                    }
                    return (Data("KEY1".utf8) + FlashEyes.deflate(rgb), true, at, tw * th, curW, curH)
                }

                var rgb = [UInt8](repeating: 0, count: list.count * t * t * 3)
                rgb.withUnsafeMutableBufferPointer { o in
                    let ptr = o.baseAddress!
                    DispatchQueue.concurrentPerform(iterations: list.count) { n in
                        let i = list[n]
                        let y = i / tw
                        let x = i % tw
                        var k = n * t * t * 3
                        for r in 0..<t {
                            var s = old + ((y * t + r) * curW + x * t) * 4
                            for _ in 0..<t {
                                ptr[k] = s[2]
                                ptr[k + 1] = s[1]
                                ptr[k + 2] = s[0]
                                k += 3
                                s += 4
                            }
                        }
                    }
                }
                var d = Data("RTD1".utf8)
                func u16(_ v: Int) {
                    d.append(UInt8(v & 255))
                    d.append(UInt8(v >> 8))
                }
                let z = rgb.count > 2048 ? FlashEyes.deflate(rgb) : Data()
                let useZ = !z.isEmpty && z.count < rgb.count * 9 / 10
                u16(t)
                u16(useZ ? 1 : 0)
                u16(list.count & 0xFFFF)
                u16(list.count >> 16)
                d.append(contentsOf: bits)
                d.append(useZ ? z : Data(rgb))
                return (d, false, at, list.count, curW, curH)
            }
        }
    }

    @inline(__always)
    static func differs(_ a: UnsafePointer<UInt8>, _ b: UnsafePointer<UInt8>) -> Bool {
        var far: UInt64 = 0
        for k in stride(from: 0, to: 128, by: 16) {
            let x = UnsafeRawPointer(a + k).loadUnaligned(as: SIMD16<UInt8>.self)
            let y = UnsafeRawPointer(b + k).loadUnaligned(as: SIMD16<UInt8>.self)
            let d = (pointwiseMax(x, y) &- pointwiseMin(x, y)) & SIMD16(repeating: 0xFC)
            let u = unsafeBitCast(d, to: SIMD2<UInt64>.self)
            far |= u[0] | u[1]
        }
        return far != 0
    }

    func pointer() -> (UInt16, UInt16)? {
        guard let p = agentPointer?() ?? CGEvent(source: nil)?.location,
              area.width > 1,
              area.contains(p) else {
            return nil
        }
        return (
            UInt16((p.x - area.minX) / (area.width - 1) * 999),
            UInt16((p.y - area.minY) / (area.height - 1) * 999)
        )
    }

    static func deflate(_ b: [UInt8]) -> Data {
        var n = compressBound(UInt(b.count))
        var o = Data(count: Int(n))
        _ = o.withUnsafeMutableBytes {
            compress2($0.bindMemory(to: UInt8.self).baseAddress!, &n, b, UInt(b.count), 1)
        }
        return o.prefix(Int(n))
    }
}
