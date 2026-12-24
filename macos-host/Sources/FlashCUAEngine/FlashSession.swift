import CLiveNet
import Foundation

/// Serializes `setenv("LIVE_KEY", ...)` around C `ln_connect` / `ln_probe` calls.
enum FlashNetConnectLock {
    static let lock = NSLock()

    static func withKey<T>(_ key: String, _ body: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        setenv("LIVE_KEY", key, 1)
        return body()
    }
}

/// QUIC session to a FlashCUA server or local OpenAI bridge:
/// sends screen frames at `tickMs` intervals, streams RIL tokens down directly into `FlashHands`.
final class FlashSession {
    enum Kind {
        static let frame: UInt32 = 1
        static let audio: UInt32 = 130
        static let say: UInt32 = 131
        static let ctrl: UInt32 = 132
        static let log: UInt32 = 133
        static let tokens: UInt32 = 193
    }

    private final class Gate {
        private let l = UnsafeMutablePointer<pthread_rwlock_t>.allocate(capacity: 1)
        private var gone = false
        init() { pthread_rwlock_init(l, nil) }
        deinit { pthread_rwlock_destroy(l); l.deallocate() }
        func use<T>(_ none: T, _ f: () -> T) -> T {
            pthread_rwlock_rdlock(l)
            defer { pthread_rwlock_unlock(l) }
            return gone ? none : f()
        }
        func shut(_ f: () -> Void) {
            pthread_rwlock_wrlock(l)
            if !gone { gone = true; f() }
            pthread_rwlock_unlock(l)
        }
    }

    private let link: OpaquePointer
    private let eyes: FlashEyes
    private let hands: FlashHands
    private let tickMs: Double
    private let gate = Gate()

    private var timer: DispatchSourceTimer?
    private var n: UInt32 = 0
    private var last: UInt32 = .max
    private var acted: UInt32 = 0
    private var closed = false

    private struct Act {
        var bad = false
        var used = 0
        var reader = FlashRilReader()
        var final = false
        var rec: [String: Any] = [:]
    }

    private var acts: [UInt32: Act] = [:]
    private var order: UInt32 = 1
    private let lock = NSLock()
    private(set) var offset = 0.0
    private(set) var bestRtt = Double.infinity

    var onAction: ((UInt32, String, Bool) -> Void)?
    var onTurn: (([String: Any]) -> Void)?
    var onClosed: (() -> Void)?
    var onStuck: (() -> Void)?
    var onError: ((UInt32, String) -> Void)?

    private var sentAt: [UInt32: Double] = [:]
    private var sentT = -1e9
    private var sentActed: UInt32 = .max

    init?(relay: String, key: String, eyes: FlashEyes, hands: FlashHands, tickMs: Double = 100.0) {
        let maybeLink = FlashNetConnectLock.withKey(key) {
            relay.withCString { ln_connect($0) }
        }
        guard let l = maybeLink else { return nil }
        self.link = l
        self.eyes = eyes
        self.hands = hands
        self.tickMs = max(16.0, min(2000.0, tickMs))
    }

    private func rate() -> Double {
        let r = Double(gate.use(0) { ln_rate(link) }) * 8
        return r >= 0.99e9 ? 50e6 : r
    }

    var rtt: Double {
        gate.use(0) { Double(ln_rtt_us(link)) / 1e3 }
    }

    private func send(_ k: UInt32, _ d: Data) {
        gate.use(()) {
            _ = d.withUnsafeBytes {
                ln_send(link, k, $0.bindMemory(to: UInt8.self).baseAddress ?? UnsafePointer(bitPattern: 1)!, UInt64(d.count))
            }
        }
    }

    func ctrl(_ o: [String: Any]) {
        if let d = try? JSONSerialization.data(withJSONObject: o) {
            send(Kind.ctrl, d)
        }
    }

    func say(_ text: String, at: Double = FlashClock.ms()) {
        var t = at
        send(Kind.say, Data(bytes: &t, count: 8) + Data(text.utf8))
    }

    func start() {
        eyes.forget()
        Thread.detachNewThread {
            Thread.current.qualityOfService = .userInteractive
            self.receive()
        }
        for k in 0..<6 {
            DispatchQueue.global().asyncAfter(deadline: .now() + .milliseconds(30 * k)) { [weak self] in
                guard let self, !self.closed else { return }
                self.ctrl(["ping": FlashClock.ms()])
            }
        }
        let t = DispatchSource.makeTimerSource(
            flags: .strict,
            queue: DispatchQueue(label: "flashcua.clock", qos: .userInteractive)
        )
        t.schedule(
            deadline: .now() + .milliseconds(50),
            repeating: .microseconds(Int(tickMs * 1000)),
            leeway: .nanoseconds(0)
        )
        t.setEventHandler { [weak self] in
            self?.tick()
        }
        t.resume()
        timer = t
    }

    private func tick() {
        if closed { return }
        if gate.use(0, { ln_waiting(link) }) > 0 { return }
        let t = FlashClock.ms()
        guard let f = eyes.look(rate: rate) else { return }
        lock.lock()
        let acted = self.acted
        lock.unlock()
        if f.payload.isEmpty && acted == sentActed && t - sentT < max(45.0, tickMs - 5.0) {
            return
        }
        sentT = t
        sentActed = acted

        var d = Data(capacity: 32 + f.payload.count)
        func put<T>(_ v: T) {
            var v = v
            d.append(Data(bytes: &v, count: MemoryLayout<T>.size))
        }
        put(n)
        put(t)
        put(f.whole ? UInt32.max : last)
        put(UInt16(f.width))
        put(UInt16(f.height))
        put(acted)
        let c = eyes.pointer()
        put(c?.0 ?? UInt16.max)
        put(c?.1 ?? UInt16.max)
        d.append(f.payload)
        send(Kind.frame, d)

        lock.lock()
        sentAt[n] = t
        sentAt[n &- 600] = nil
        lock.unlock()
        last = n
        n += 1
        if n % 20 == 0 {
            ctrl(["ping": t])
        }
    }

    private func receive() {
        let cap = 1 << 20
        let buf = UnsafeMutablePointer<UInt8>.allocate(capacity: cap)
        defer { buf.deallocate() }
        var i = LnInfo()
        while !closed {
            let r = gate.use(-1) { ln_recv(link, buf, UInt64(cap), 20_000, &i) }
            if r == -1 {
                let mine = closed
                closed = true
                timer?.cancel()
                if !mine { onClosed?() }
                return
            }
            if r != 1 || closed { continue }
            let t = FlashClock.ms()
            let d = Data(bytes: buf, count: Int(i.len))
            if i.kind == Kind.tokens {
                tokens(d, t)
            } else if let o = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] {
                if let p = o["pong"] as? Double, let at = o["at"] as? Double {
                    if t - p < bestRtt {
                        bestRtt = t - p
                        offset = at - (t + p) / 2
                        ctrl(["clock": Date().timeIntervalSince1970 * 1000 - FlashClock.ms(), "offset": offset, "rtt": bestRtt])
                    }
                } else if let u = o["units"] as? [Double], u.count == 2 {
                    hands.units = (u[0], u[1])
                } else if o["resync"] != nil {
                    eyes.forget()
                } else if o["stuck"] != nil {
                    onStuck?()
                } else if let turn = o["turn"] as? [String: Any] {
                    onTurn?(turn)
                }
            }
        }
    }

    private func tokens(_ d: Data, _ t: Double) {
        guard !d.isEmpty else { return }
        func u32(_ i: Int) -> UInt32 {
            UInt32(d[i]) | UInt32(d[i + 1]) << 8 | UInt32(d[i + 2]) << 16 | UInt32(d[i + 3]) << 24
        }
        var i = 1
        let count = Int(d[0])
        for _ in 0..<count {
            guard i + 11 <= d.count else { break }
            let n = u32(i)
            let frame = u32(i + 4)
            let fin = d[i + 8] != 0
            let len = Int(d[i + 9]) | Int(d[i + 10]) << 8
            guard i + 11 + len <= d.count else { break }
            let text = String(decoding: d[i + 11..<i + 11 + len], as: UTF8.self)
            i += 11 + len
            guard n >= order else { continue }

            lock.lock()
            let had = acts[n]
            let sent = sentAt[frame] ?? 0
            lock.unlock()

            var a = had ?? {
                var act = Act()
                act.rec = ["n": n, "frame": frame, "first": t, "t": sent]
                return act
            }()

            if text.count > a.used {
                let steps = a.reader.feed(text.dropFirst(a.used))
                a.used = text.count
                for s in steps {
                    if a.bad { continue }
                    if let e = FlashHands.problem(s) {
                        a.bad = true
                        ctrl(["error": e, "act": Int(n)])
                        onError?(n, e)
                        continue
                    }
                    hands.run(s) { done in
                        self.ctrl(["did": Int(n), "got": t, "done": done])
                    }
                }
                a.rec["text"] = text
            }
            if text.count > (had?.used ?? 0) || (fin && !a.final) {
                onAction?(n, text, fin)
            }
            if fin && !a.final {
                a.final = true
                a.rec["last"] = t
            }
            lock.lock()
            acts[n] = a
            lock.unlock()
        }

        while true {
            lock.lock()
            let next = acts[order]
            lock.unlock()
            guard let a = next, a.final else { break }
            let k = order
            order += 1
            hands.run(.event("noop", [], [])) { _ in
                self.lock.lock()
                self.acted = k
                _ = self.acts.removeValue(forKey: k) ?? a
                self.lock.unlock()
            }
        }
    }

    func stop() {
        hands.drop()
        ctrl(["stop": true])
    }

    func close(inBackground: Bool = false) {
        if let timer {
            closed = true
            timer.cancel()
            self.timer = nil
            hands.drop()
        } else {
            closed = true
        }
        if inBackground {
            DispatchQueue.global().async { self.finishClose() }
        } else {
            finishClose()
        }
    }

    private func finishClose() {
        usleep(100_000)
        gate.shut { ln_close(link) }
    }
}
