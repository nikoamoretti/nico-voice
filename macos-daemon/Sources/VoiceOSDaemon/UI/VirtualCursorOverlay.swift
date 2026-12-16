import AppKit
import QuartzCore

/// Click-through overlay that paints a virtual cursor, click ripples and highlight boxes where the agent is acting, so the
/// user's real pointer is never hijacked. One borderless panel per display: with "Displays have separate Spaces" (the macOS
/// default) a single window spanning several displays is only drawn on one of them.
///
/// Every public method takes top-left-origin global CG points: (0, 0) is the top-left of the primary display
/// (`NSScreen.screens.first`), the space ScreenCapture, AXTreeBridge and HIDActuator use. The panels belong to this process,
/// so ScreenCapture (`processID == getpid()`) leaves them out of every frame the model sees.
@MainActor
final class VirtualCursorOverlay {
    private struct Surface {
        let panel: NSPanel
        let root: CALayer
        let frame: CGRect          // AppKit global frame of the display
        let scale: CGFloat
    }

    private struct Highlight {
        let id: Int
        let layers: [CALayer]
        let work: DispatchWorkItem
    }

    static let maxHighlights = 6
    static let durationRange: ClosedRange<TimeInterval> = 0.5...10.0

    private var surfaces: [Surface] = []
    private var screenFrames: [CGRect] = []
    private let cursor = CAShapeLayer()
    private(set) var position = CGPoint.zero
    private var cursorVisible = false
    private var hideWork: DispatchWorkItem?
    private var highlights: [Highlight] = []
    private var nextHighlight = 0
    private var ripples: [CALayer] = []
    private var screenObserver: NSObjectProtocol?

    init() {
        let path = CGMutablePath()
        path.move(to: .zero)
        path.addLine(to: CGPoint(x: 0, y: -18))
        path.addLine(to: CGPoint(x: 5, y: -14))
        path.addLine(to: CGPoint(x: 9, y: -22))
        path.addLine(to: CGPoint(x: 12, y: -20))
        path.addLine(to: CGPoint(x: 8, y: -13))
        path.addLine(to: CGPoint(x: 14, y: -13))
        path.closeSubpath()
        cursor.path = path
        cursor.fillColor = NSColor.systemBlue.cgColor
        cursor.strokeColor = NSColor.white.cgColor
        cursor.lineWidth = 1.5
        cursor.shadowOpacity = 0.4
        cursor.shadowRadius = 3
        cursor.opacity = 0
        syncScreens()
        screenObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
        ) { [weak self] _ in MainActor.assumeIsolated { self?.syncScreens() } }
    }

    // MARK: - coordinates (pure, unit-tested in SelfTest)

    /// A top-left global CG point -> the bottom-left local coordinates of a layer filling a panel at `panelFrame` (AppKit global).
    nonisolated static func cgPointToLayerPoint(_ p: CGPoint, primaryHeight: CGFloat, panelFrame: CGRect) -> CGPoint {
        CGPoint(x: p.x - panelFrame.minX, y: (primaryHeight - p.y) - panelFrame.minY)
    }

    /// A top-left global CG rect -> the same rect in a panel's layer coordinates (its origin is the rect's bottom-left).
    nonisolated static func cgRectToLayerRect(_ r: CGRect, primaryHeight: CGFloat, panelFrame: CGRect) -> CGRect {
        let n = r.standardized
        let bottomLeft = cgPointToLayerPoint(CGPoint(x: n.minX, y: n.maxY), primaryHeight: primaryHeight, panelFrame: panelFrame)
        return CGRect(origin: bottomLeft, size: n.size)
    }

    /// An AppKit global rect (a screen frame) -> top-left global CG.
    nonisolated static func appKitRectToCG(_ r: CGRect, primaryHeight: CGFloat) -> CGRect {
        CGRect(x: r.minX, y: primaryHeight - r.maxY, width: r.width, height: r.height)
    }

    /// The box two corners describe. A point (or nearly one) becomes a 28x28 ring around it; a line keeps its length and gets
    /// at least 8 pt of thickness, so a rounded box can still be drawn.
    nonisolated static func highlightRect(x1: Double, y1: Double, x2: Double, y2: Double) -> CGRect {
        var r = CGRect(x: min(x1, x2), y: min(y1, y2), width: abs(x2 - x1), height: abs(y2 - y1))
        if r.width < 4 && r.height < 4 {
            return CGRect(x: r.midX - 14, y: r.midY - 14, width: 28, height: 28)
        }
        if r.width < 8 { r = r.insetBy(dx: (r.width - 8) / 2, dy: 0) }
        if r.height < 8 { r = r.insetBy(dx: 0, dy: (r.height - 8) / 2) }
        return r
    }

    /// Where a label of `size` goes for a box `box`, both top-left CG: just above its top-left corner, inside the box's top
    /// when there is no room above, and always kept 4 pt inside `display`.
    nonisolated static func labelOrigin(box: CGRect, size: CGSize, display: CGRect) -> CGPoint {
        let gap: CGFloat = 6, margin: CGFloat = 4
        var y = box.minY - size.height - gap
        if y < display.minY + margin { y = box.minY + gap }
        let x = min(max(box.minX, display.minX + margin), display.maxX - size.width - margin)
        y = min(max(y, display.minY + margin), display.maxY - size.height - margin)
        return CGPoint(x: x, y: y)
    }

    nonisolated static func color(named name: String?) -> NSColor {
        switch (name ?? "").lowercased() {
        case "amber", "orange": return NSColor(srgbRed: 1.00, green: 0.70, blue: 0.18, alpha: 1)
        case "green": return NSColor(srgbRed: 0.24, green: 0.86, blue: 0.47, alpha: 1)
        case "red": return NSColor(srgbRed: 1.00, green: 0.33, blue: 0.33, alpha: 1)
        case "purple": return NSColor(srgbRed: 0.70, green: 0.48, blue: 1.00, alpha: 1)
        default: return NSColor(srgbRed: 0.16, green: 0.84, blue: 0.86, alpha: 1)      // teal / cyan
        }
    }

    // MARK: - displays

    private var primaryHeight: CGFloat { NSScreen.screens.first?.frame.height ?? 900 }

    /// One panel per display, rebuilt only when the arrangement changed. Whatever was drawn is dropped with the old panels.
    private func syncScreens() {
        let screens = NSScreen.screens
        let frames = screens.map(\.frame)
        guard frames != screenFrames || surfaces.isEmpty else { return }
        clear()
        cursor.removeFromSuperlayer()
        for s in surfaces { s.panel.orderOut(nil) }
        screenFrames = frames
        let list = screens.isEmpty ? [(NSRect(x: 0, y: 0, width: 1440, height: 900), CGFloat(2))]
                                   : screens.map { ($0.frame, $0.backingScaleFactor) }
        surfaces = list.map { frame, scale in
            let panel = NSPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
            panel.isFloatingPanel = true
            panel.level = .screenSaver
            panel.isOpaque = false
            panel.backgroundColor = .clear
            panel.hasShadow = false
            panel.ignoresMouseEvents = true
            panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
            panel.setFrame(frame, display: false)
            let v = NSView(frame: NSRect(origin: .zero, size: frame.size))
            v.wantsLayer = true
            panel.contentView = v
            let root = v.layer ?? CALayer()
            return Surface(panel: panel, root: root, frame: frame, scale: scale)
        }
    }

    /// The display under a CG point; the nearest one when it is between displays.
    private func surface(at p: CGPoint) -> Surface? {
        let ph = primaryHeight
        let hit = surfaces.first { Self.appKitRectToCG($0.frame, primaryHeight: ph).contains(p) }
        return hit ?? surfaces.min { a, b in
            dist(p, Self.appKitRectToCG(a.frame, primaryHeight: ph)) < dist(p, Self.appKitRectToCG(b.frame, primaryHeight: ph))
        }
    }

    private func dist(_ p: CGPoint, _ r: CGRect) -> CGFloat {
        let dx = max(r.minX - p.x, 0, p.x - r.maxX), dy = max(r.minY - p.y, 0, p.y - r.maxY)
        return dx * dx + dy * dy
    }

    private func showPanels() {
        for s in surfaces where !s.panel.isVisible { s.panel.orderFrontRegardless() }
    }

    private func hidePanelsIfIdle() {
        guard !cursorVisible, highlights.isEmpty, ripples.isEmpty else { return }
        for s in surfaces { s.panel.orderOut(nil) }
    }

    // MARK: - cursor

    func move(toX x: Double, y: Double, duration: TimeInterval = 0.18) {
        syncScreens()
        let p = CGPoint(x: x, y: y)
        guard let s = surface(at: p) else { return }
        let target = Self.cgPointToLayerPoint(p, primaryHeight: primaryHeight, panelFrame: s.frame)
        CATransaction.begin()
        if cursor.superlayer !== s.root {                 // onto another display: appear there, no slide across the gap
            CATransaction.setDisableActions(true)
            cursor.removeFromSuperlayer()
            cursor.contentsScale = s.scale
            s.root.addSublayer(cursor)
        } else {
            CATransaction.setAnimationDuration(duration)
            CATransaction.setAnimationTimingFunction(CAMediaTimingFunction(name: .easeOut))
        }
        cursor.zPosition = 10
        cursor.position = target
        cursor.opacity = 1
        CATransaction.commit()
        position = p
        cursorVisible = true
        showPanels()
        hideWork?.cancel()
        let w = DispatchWorkItem { [weak self] in MainActor.assumeIsolated { self?.hide() } }
        hideWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.6, execute: w)
    }

    func hide() {
        hideWork?.cancel(); hideWork = nil
        cursor.opacity = 0
        cursorVisible = false
        hidePanelsIfIdle()
    }

    // MARK: - click ripple

    /// An expanding ring where a click landed: radius 6 -> 28 pt, opacity 0.85 -> 0 over 0.35 s.
    func ripple(atX x: Double, y: Double) {
        syncScreens()
        let p = CGPoint(x: x, y: y)
        guard let s = surface(at: p) else { return }
        let c = Self.cgPointToLayerPoint(p, primaryHeight: primaryHeight, panelFrame: s.frame)
        func circle(_ r: CGFloat) -> CGPath { CGPath(ellipseIn: CGRect(x: c.x - r, y: c.y - r, width: r * 2, height: r * 2), transform: nil) }
        let ring = CAShapeLayer()
        ring.contentsScale = s.scale
        ring.path = circle(28)
        ring.fillColor = NSColor(srgbRed: 0.16, green: 0.72, blue: 0.95, alpha: 0.18).cgColor
        ring.strokeColor = NSColor(srgbRed: 0.16, green: 0.80, blue: 0.95, alpha: 1).cgColor
        ring.lineWidth = 2.5
        ring.opacity = 0
        ring.zPosition = 5
        s.root.addSublayer(ring)
        ripples.append(ring)
        showPanels()

        let grow = CABasicAnimation(keyPath: "path")
        grow.fromValue = circle(6); grow.toValue = circle(28)
        let fade = CABasicAnimation(keyPath: "opacity")
        fade.fromValue = 0.85; fade.toValue = 0.0
        let group = CAAnimationGroup()
        group.animations = [grow, fade]
        group.duration = 0.35
        group.timingFunction = CAMediaTimingFunction(name: .easeOut)
        CATransaction.begin()
        CATransaction.setCompletionBlock { [weak self, weak ring] in
            MainActor.assumeIsolated {
                guard let self, let ring else { return }
                ring.removeFromSuperlayer()
                self.ripples.removeAll { $0 === ring }
                self.hidePanelsIfIdle()
            }
        }
        ring.add(group, forKey: "ripple")
        CATransaction.commit()
    }

    // MARK: - highlights

    /// A glowing rounded box (and an optional pill label) around a top-left CG rect, faded out after `duration`.
    /// Returns the rect that was drawn.
    @discardableResult
    func highlight(x1: Double, y1: Double, x2: Double, y2: Double, label: String?, color: String?, duration: TimeInterval) -> CGRect {
        syncScreens()
        let box = Self.highlightRect(x1: x1, y1: y1, x2: x2, y2: y2)
        let tint = Self.color(named: color)
        let ph = primaryHeight
        let life = min(max(duration.isFinite ? duration : 3.0, Self.durationRange.lowerBound), Self.durationRange.upperBound)
        var layers: [CALayer] = []

        CATransaction.begin()
        CATransaction.setDisableActions(true)
        for s in surfaces where Self.appKitRectToCG(s.frame, primaryHeight: ph).intersects(box) {
            let r = Self.cgRectToLayerRect(box, primaryHeight: ph, panelFrame: s.frame)
            let shape = CAShapeLayer()
            shape.contentsScale = s.scale
            shape.frame = r
            shape.path = CGPath(roundedRect: CGRect(origin: .zero, size: r.size), cornerWidth: 8, cornerHeight: 8, transform: nil)
            shape.fillColor = tint.withAlphaComponent(0.12).cgColor
            shape.strokeColor = tint.cgColor
            shape.lineWidth = 2.5
            shape.shadowColor = tint.cgColor
            shape.shadowOpacity = 0.9
            shape.shadowRadius = 8
            shape.shadowOffset = .zero
            shape.opacity = 0
            s.root.addSublayer(shape)
            layers.append(shape)
        }
        let text = label?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !text.isEmpty, let s = surface(at: CGPoint(x: box.minX, y: box.minY)) {
            let font = NSFont.systemFont(ofSize: 12, weight: .semibold)
            let attr = NSAttributedString(string: text, attributes: [.font: font, .foregroundColor: NSColor.white])
            let display = Self.appKitRectToCG(s.frame, primaryHeight: ph)
            let textW = min(ceil(attr.size().width), display.width - 32)
            let size = CGSize(width: textW + 16, height: 22)
            let origin = Self.labelOrigin(box: box, size: size, display: display)
            let pill = CALayer()
            pill.contentsScale = s.scale
            pill.frame = Self.cgRectToLayerRect(CGRect(origin: origin, size: size), primaryHeight: ph, panelFrame: s.frame)
            pill.backgroundColor = tint.blended(withFraction: 0.35, of: .black)?.withAlphaComponent(0.92).cgColor ?? tint.cgColor
            pill.cornerRadius = size.height / 2
            pill.borderColor = tint.cgColor
            pill.borderWidth = 1
            pill.shadowOpacity = 0.35
            pill.shadowRadius = 4
            pill.shadowOffset = CGSize(width: 0, height: -1)
            let t = CATextLayer()
            t.contentsScale = s.scale
            t.string = attr
            t.truncationMode = .end
            t.alignmentMode = .center
            t.frame = CGRect(x: 8, y: (size.height - 16) / 2, width: textW, height: 16)
            pill.addSublayer(t)
            pill.opacity = 0
            pill.zPosition = 2
            s.root.addSublayer(pill)
            layers.append(pill)
        }
        CATransaction.commit()
        guard !layers.isEmpty else { return box }

        CATransaction.begin()
        CATransaction.setAnimationDuration(0.15)
        for l in layers { l.opacity = 1 }
        CATransaction.commit()

        let id = nextHighlight; nextHighlight += 1
        let work = DispatchWorkItem { [weak self] in MainActor.assumeIsolated { self?.dismiss(id, fade: true) } }
        highlights.append(Highlight(id: id, layers: layers, work: work))
        while highlights.count > Self.maxHighlights { dismiss(highlights[0].id, fade: false) }
        showPanels()
        DispatchQueue.main.asyncAfter(deadline: .now() + life, execute: work)
        return box
    }

    private func dismiss(_ id: Int, fade: Bool) {
        guard let i = highlights.firstIndex(where: { $0.id == id }) else { return }
        let h = highlights.remove(at: i)
        h.work.cancel()
        guard fade else {
            for l in h.layers { l.removeFromSuperlayer() }
            hidePanelsIfIdle()
            return
        }
        CATransaction.begin()
        CATransaction.setAnimationDuration(0.25)
        CATransaction.setCompletionBlock { [weak self] in
            MainActor.assumeIsolated {
                for l in h.layers { l.removeFromSuperlayer() }
                self?.hidePanelsIfIdle()
            }
        }
        for l in h.layers { l.opacity = 0 }
        CATransaction.commit()
    }

    var highlightCount: Int { highlights.count }

    /// Everything off the screen at once: highlights, ripples and the cursor. After a stop or a hand on the mouse.
    func clear() {
        for h in highlights { h.work.cancel(); for l in h.layers { l.removeFromSuperlayer() } }
        highlights.removeAll()
        for r in ripples { r.removeAllAnimations(); r.removeFromSuperlayer() }
        ripples.removeAll()
        hide()
    }
}
