import AppKit
import QuartzCore

/// Click-through full-screen overlay that paints a virtual cursor where the agent is acting,
/// so the user's real pointer is never hijacked.
@MainActor
final class VirtualCursorOverlay {
    private let panel: NSPanel
    private let cursor = CAShapeLayer()
    private(set) var position = CGPoint.zero
    private var hideWork: DispatchWorkItem?

    init() {
        let frame = NSScreen.main?.frame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        panel = NSPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.isFloatingPanel = true
        panel.level = .screenSaver
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        let v = NSView(frame: NSRect(origin: .zero, size: frame.size))
        v.wantsLayer = true
        panel.contentView = v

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
        v.layer?.addSublayer(cursor)
    }

    /// `x`,`y` are top-left-origin screen points (the same space AX frames use).
    func move(toX x: Double, y: Double, duration: TimeInterval = 0.18) {
        let screenH = NSScreen.main?.frame.height ?? 900
        let target = CGPoint(x: x, y: screenH - y)  // flip to AppKit bottom-left origin
        CATransaction.begin()
        CATransaction.setAnimationDuration(duration)
        CATransaction.setAnimationTimingFunction(CAMediaTimingFunction(name: .easeOut))
        cursor.position = target
        cursor.opacity = 1
        CATransaction.commit()
        position = CGPoint(x: x, y: y)
        panel.orderFrontRegardless()
        hideWork?.cancel()
        let w = DispatchWorkItem { [weak self] in MainActor.assumeIsolated { self?.hide() } }
        hideWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.6, execute: w)
    }

    func hide() {
        cursor.opacity = 0
        panel.orderOut(nil)
    }
}
