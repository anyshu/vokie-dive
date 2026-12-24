import AppKit
import QuartzCore
import SwiftUI

/// FlashCUA visual overlay: independent virtual cursor + blue point/mark/arrow/note drawings.
/// Excluded from screen capture and click-through except for note close buttons.
/// Compatible with macOS 14+ (uses `.glassEffect` on macOS 26+ with `.ultraThinMaterial` fallback).
@MainActor
public final class FlashOverlay {
    public static let shared = FlashOverlay()
    public static let ink = NSColor(red: 0.16, green: 0.47, blue: 1.0, alpha: 1)
    public var glide = 0.12

    private var panel: NSPanel?
    private var area = CGRect.zero
    private var scale: CGFloat = 2
    private var shown = false
    private var busy = false
    private let host = CALayer()
    private let root = CALayer()
    private let marks = CALayer()
    private let cursor = CAShapeLayer()
    private var idle: DispatchWorkItem?
    private var drawings: [CALayer] = []
    private var notes: [NSPanel] = []
    static let lasts = 5.0

    public func cover(_ r: CGRect) {
        guard r.width > 1, let firstScreen = NSScreen.screens.first else { return }
        if panel == nil { build() }
        if r != area {
            area = r
            let top = firstScreen.frame.height
            let f = CGRect(x: r.minX, y: top - r.maxY, width: r.width, height: r.height)
            panel!.setFrame(f, display: false)
            scale = NSScreen.screens.first { $0.frame.intersects(f) }?.backingScaleFactor ?? 2
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            root.frame = CGRect(origin: .zero, size: r.size)
            marks.frame = root.bounds
            cursor.contentsScale = scale
            CATransaction.commit()
        }
        panel!.orderFrontRegardless()
    }

    private func build() {
        let p = NSPanel(contentRect: .zero, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = false
        p.ignoresMouseEvents = true
        p.level = .screenSaver
        p.hidesOnDeactivate = false
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        let v = NSView()
        v.layer = host
        v.wantsLayer = true
        host.addSublayer(root)
        p.contentView = v
        panel = p

        root.addSublayer(marks)
        root.addSublayer(cursor)
        let a = CGMutablePath()
        a.move(to: .zero)
        a.addLine(to: CGPoint(x: 6.6, y: -17.5))
        a.addLine(to: CGPoint(x: 8.9, y: -8.9))
        a.addLine(to: CGPoint(x: 17.5, y: -6.6))
        a.closeSubpath()
        cursor.path = a
        cursor.fillColor = NSColor.black.cgColor
        cursor.strokeColor = NSColor.white.cgColor
        cursor.lineWidth = 1.8
        cursor.lineJoin = .round
        cursor.shadowColor = NSColor.black.cgColor
        cursor.shadowOpacity = 0.3
        cursor.shadowRadius = 2.5
        cursor.shadowOffset = CGSize(width: 0, height: -1)
        cursor.opacity = 0
    }

    private func local(_ p: CGPoint) -> CGPoint {
        CGPoint(x: p.x - area.minX, y: area.maxY - p.y)
    }

    public func working(_ on: Bool) {
        guard panel != nil, on != busy else { return }
        busy = on
        rest()
    }

    public func act(_ name: String, _ p: [CGPoint], _ text: String) {
        guard panel != nil else { return }
        switch name {
        case "click", "double", "triple", "right", "middle", "mousedown":
            if let q = p.first {
                go(q)
                ring(q, n: ["double": 2, "triple": 3][name] ?? 1)
            }
        case "move", "mouseup", "scroll":
            if let q = p.first { go(q) }
        case "drag":
            if p.count == 2 {
                go(p[0])
                DispatchQueue.main.asyncAfter(deadline: .now() + glide) {
                    self.go(p[1], slow: true)
                }
            }
        case "point":
            if let q = p.first { go(q); point(q) }
        case "note":
            if let q = p.first { go(q); note(q, text) }
        case "mark":
            if p.count == 2 { mark(p[0], p[1]) }
        case "arrow":
            if p.count == 2 { arrow(p[0], p[1]) }
        case "clear":
            clear()
        default:
            break
        }
    }

    private func go(_ g: CGPoint, slow: Bool = false) {
        idle?.cancel()
        let first = !shown
        shown = true
        CATransaction.begin()
        CATransaction.setAnimationDuration(first ? 0 : slow ? glide * 2 : glide)
        CATransaction.setAnimationTimingFunction(.init(controlPoints: 0.25, 0.8, 0.25, 1))
        cursor.position = local(g)
        CATransaction.commit()
        if first {
            CATransaction.begin()
            CATransaction.setAnimationDuration(0.12)
            cursor.opacity = 1
            CATransaction.commit()
        }
        rest()
    }

    private func rest() {
        idle?.cancel()
        guard shown else { return }
        let w = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.shown = false
            CATransaction.begin()
            CATransaction.setAnimationDuration(0.35)
            self.cursor.opacity = 0
            CATransaction.commit()
        }
        idle = w
        DispatchQueue.main.asyncAfter(deadline: .now() + (busy ? FlashOverlay.lasts : 2), execute: w)
    }

    private func ring(_ g: CGPoint, n: Int) {
        let c = local(g)
        for k in 0..<n {
            let l = CAShapeLayer()
            l.contentsScale = scale
            l.path = CGPath(ellipseIn: CGRect(x: -13, y: -13, width: 26, height: 26), transform: nil)
            l.position = c
            l.fillColor = NSColor(white: 1, alpha: 0.12).cgColor
            l.strokeColor = NSColor(white: 1, alpha: 0.7).cgColor
            l.lineWidth = 1.2
            l.opacity = 0
            l.shadowColor = NSColor.black.cgColor
            l.shadowOpacity = 0.35
            l.shadowRadius = 1.5
            l.shadowOffset = .zero
            marks.addSublayer(l)
            let s = CABasicAnimation(keyPath: "transform.scale")
            s.fromValue = 0.6
            s.toValue = 1.15
            let o = CAKeyframeAnimation(keyPath: "opacity")
            o.values = [0, 1, 0]
            o.keyTimes = [0, 0.25, 1]
            let a = CAAnimationGroup()
            a.animations = [s, o]
            a.duration = 0.45
            a.beginTime = CACurrentMediaTime() + Double(k) * 0.1
            a.timingFunction = .init(name: .easeOut)
            a.fillMode = .backwards
            CATransaction.begin()
            CATransaction.setCompletionBlock { l.removeFromSuperlayer() }
            l.add(a, forKey: "ring")
            CATransaction.commit()
        }
    }

    private func keep(_ l: CALayer, draw: Bool = false) {
        l.contentsScale = scale
        marks.addSublayer(l)
        drawings.append(l)
        DispatchQueue.main.asyncAfter(deadline: .now() + FlashOverlay.lasts) { [weak self] in
            guard let self, self.drawings.contains(where: { $0 === l }) else { return }
            self.drawings.removeAll { $0 === l }
            CATransaction.begin()
            CATransaction.setAnimationDuration(0.5)
            CATransaction.setCompletionBlock { l.removeFromSuperlayer() }
            l.opacity = 0
            CATransaction.commit()
        }
        if let s = l as? CAShapeLayer, draw {
            let a = CABasicAnimation(keyPath: "strokeEnd")
            a.fromValue = 0
            a.toValue = 1
            a.duration = 0.3
            a.timingFunction = .init(name: .easeInEaseOut)
            s.add(a, forKey: "draw")
        } else {
            let a = CABasicAnimation(keyPath: "opacity")
            a.fromValue = 0
            a.toValue = 1
            a.duration = 0.18
            l.add(a, forKey: "in")
        }
    }

    private func halo(_ l: CALayer) {
        l.shadowColor = NSColor.white.cgColor
        l.shadowOpacity = 0.9
        l.shadowRadius = 1.5
        l.shadowOffset = .zero
    }

    private func point(_ g: CGPoint) {
        let l = CAShapeLayer()
        l.path = CGPath(ellipseIn: CGRect(x: -22, y: -22, width: 44, height: 44), transform: nil)
        l.position = local(g)
        l.fillColor = FlashOverlay.ink.withAlphaComponent(0.12).cgColor
        l.strokeColor = FlashOverlay.ink.cgColor
        l.lineWidth = 2.5
        halo(l)
        keep(l, draw: true)
    }

    private func note(_ g: CGPoint, _ text: String) {
        guard let firstScreen = NSScreen.screens.first else { return }
        var close: () -> Void = {}
        let v = NSHostingView(rootView: FlashNoteView(text: text) { close() })
        let s = v.fittingSize
        let top = firstScreen.frame.height
        var o = CGPoint(x: g.x - 6, y: top - g.y + 6 - s.height)
        if g.x - 6 + s.width > area.maxX { o.x = g.x + 6 - s.width }
        if g.y - 6 + s.height > area.maxY { o.y = top - g.y - 6 }
        let p = NSPanel(contentRect: CGRect(origin: o, size: s), styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        p.contentView = v
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = false
        p.level = .screenSaver
        p.hidesOnDeactivate = false
        p.becomesKeyOnlyIfNeeded = true
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        p.alphaValue = 0
        p.orderFrontRegardless()
        notes.append(p)
        NSAnimationContext.runAnimationGroup { $0.duration = 0.18; p.animator().alphaValue = 1 }
        close = { [weak self, weak p] in
            guard let p else { return }
            self?.notes.removeAll { $0 === p }
            NSAnimationContext.runAnimationGroup(
                { $0.duration = 0.15; p.animator().alphaValue = 0 },
                completionHandler: { p.orderOut(nil) }
            )
        }
    }

    private func mark(_ a: CGPoint, _ b: CGPoint) {
        let p = local(a)
        let q = local(b)
        let r = CGRect(x: min(p.x, q.x), y: min(p.y, q.y), width: abs(p.x - q.x), height: abs(p.y - q.y)).insetBy(dx: -10, dy: -8)
        let l = CAShapeLayer()
        l.path = CGPath(roundedRect: r, cornerWidth: min(14, r.height / 2), cornerHeight: min(14, r.height / 2), transform: nil)
        l.fillColor = FlashOverlay.ink.withAlphaComponent(0.08).cgColor
        l.strokeColor = FlashOverlay.ink.cgColor
        l.lineWidth = 2.5
        halo(l)
        keep(l, draw: true)
    }

    private func arrow(_ a: CGPoint, _ b: CGPoint) {
        let p = local(a)
        let q = local(b)
        let ang = atan2(q.y - p.y, q.x - p.x)
        let h: CGFloat = 14
        let path = CGMutablePath()
        path.move(to: p)
        path.addLine(to: q)
        for s in [-1.0, 1.0] {
            path.move(to: q)
            path.addLine(to: CGPoint(x: q.x - h * cos(ang + s * 0.5), y: q.y - h * sin(ang + s * 0.5)))
        }
        let l = CAShapeLayer()
        l.path = path
        l.fillColor = nil
        l.strokeColor = FlashOverlay.ink.cgColor
        l.lineWidth = 3
        l.lineCap = .round
        l.lineJoin = .round
        halo(l)
        keep(l, draw: true)
    }

    public func clear() {
        let n = notes
        notes = []
        n.forEach { $0.orderOut(nil) }
        let gone = drawings
        drawings = []
        CATransaction.begin()
        CATransaction.setAnimationDuration(0.2)
        CATransaction.setCompletionBlock { gone.forEach { $0.removeFromSuperlayer() } }
        gone.forEach { $0.opacity = 0 }
        CATransaction.commit()
    }

    public func reset() {
        busy = false
        clear()
        idle?.cancel()
        shown = false
        cursor.opacity = 0
    }
}

private struct FlashGlassBackground<S: InsettableShape>: ViewModifier {
    let shape: S
    func body(content: Content) -> some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            content
                .background(shape.fill(.black.opacity(0.42)))
                .glassEffect(.regular.tint(.black.opacity(0.5)), in: shape)
        } else {
            content
                .background(.ultraThinMaterial, in: shape)
                .background(shape.fill(.black.opacity(0.48)))
        }
        #else
        content
            .background(.ultraThinMaterial, in: shape)
            .background(shape.fill(.black.opacity(0.48)))
        #endif
    }
}

struct FlashNoteView: View {
    let text: String
    let close: () -> Void
    private let cardShape = RoundedRectangle(cornerRadius: 14, style: .continuous)

    var body: some View {
        Text(text)
            .font(.system(size: 14, weight: .medium))
            .foregroundStyle(.white)
            .multilineTextAlignment(.leading)
            .frame(maxWidth: 300, alignment: .leading)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .modifier(FlashGlassBackground(shape: cardShape))
            .overlay(alignment: .topLeading) {
                Button(action: close) {
                    Image(systemName: "xmark")
                        .font(.system(size: 8.5, weight: .bold))
                        .foregroundStyle(.white.opacity(0.85))
                        .frame(width: 20, height: 20)
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .modifier(FlashGlassBackground(shape: Circle()))
                .offset(x: -7, y: -7)
                .help("Close")
            }
            .padding(10)
            .environment(\.colorScheme, .dark)
    }
}
