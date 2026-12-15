import AppKit

enum HUDStyle: String, Sendable { case info, running, done, error, confirm, kill }

/// Borderless, non-activating, click-through translucent status panel. Never takes focus.
@MainActor
final class HUDPanel {
    private let panel: NSPanel
    private let titleLabel = NSTextField(labelWithString: "")
    private let detailLabel = NSTextField(labelWithString: "")
    private let tint = NSView()
    private var hideWork: DispatchWorkItem?
    private(set) var style: HUDStyle = .info
    private(set) var title = ""
    private(set) var detail = ""
    private(set) var visible = false

    init() {
        panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 440, height: 74),
                        styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        panel.isFloatingPanel = true
        panel.level = .statusBar
        panel.hasShadow = true
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.ignoresMouseEvents = true
        panel.hidesOnDeactivate = false
        panel.becomesKeyOnlyIfNeeded = true
        // Stays on the current Space; the HUD never forces a Space switch.
        panel.collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]

        let fx = NSVisualEffectView(frame: panel.contentRect(forFrameRect: panel.frame))
        fx.material = .hudWindow
        fx.blendingMode = .behindWindow
        fx.state = .active
        fx.wantsLayer = true
        fx.layer?.cornerRadius = 14
        fx.layer?.masksToBounds = true
        tint.frame = fx.bounds
        tint.autoresizingMask = [.width, .height]
        tint.wantsLayer = true
        fx.addSubview(tint)

        titleLabel.font = .systemFont(ofSize: 15, weight: .semibold)
        titleLabel.textColor = .labelColor
        titleLabel.lineBreakMode = .byTruncatingTail
        detailLabel.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
        detailLabel.textColor = .secondaryLabelColor
        detailLabel.maximumNumberOfLines = 6
        detailLabel.lineBreakMode = .byTruncatingTail
        for l in [titleLabel, detailLabel] {
            l.translatesAutoresizingMaskIntoConstraints = false
            fx.addSubview(l)
        }
        NSLayoutConstraint.activate([
            titleLabel.leadingAnchor.constraint(equalTo: fx.leadingAnchor, constant: 16),
            titleLabel.trailingAnchor.constraint(equalTo: fx.trailingAnchor, constant: -16),
            titleLabel.topAnchor.constraint(equalTo: fx.topAnchor, constant: 12),
            detailLabel.leadingAnchor.constraint(equalTo: titleLabel.leadingAnchor),
            detailLabel.trailingAnchor.constraint(equalTo: titleLabel.trailingAnchor),
            detailLabel.topAnchor.constraint(equalTo: titleLabel.bottomAnchor, constant: 4),
        ])
        panel.contentView = fx
    }

    func update(title: String, detail: String = "", style: HUDStyle = .info, autoHideAfter: TimeInterval? = nil) {
        self.title = title; self.detail = detail; self.style = style
        titleLabel.stringValue = title
        detailLabel.stringValue = detail
        let color: NSColor
        switch style {
        case .info: color = .clear
        case .running: color = NSColor.systemBlue.withAlphaComponent(0.18)
        case .done: color = NSColor.systemGreen.withAlphaComponent(0.2)
        case .error: color = NSColor.systemOrange.withAlphaComponent(0.25)
        case .confirm: color = NSColor.systemYellow.withAlphaComponent(0.28)
        case .kill: color = NSColor.systemRed.withAlphaComponent(0.85)
        }
        tint.layer?.backgroundColor = color.cgColor
        titleLabel.textColor = style == .kill ? .white : .labelColor
        detailLabel.textColor = style == .kill ? .white : .secondaryLabelColor

        let lines = max(1, min(6, detail.split(separator: "\n", omittingEmptySubsequences: false).count))
        let h: CGFloat = detail.isEmpty ? 48 : 46 + CGFloat(lines) * 15
        let screen = NSScreen.main ?? NSScreen.screens.first
        let vf = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let w: CGFloat = style == .kill ? min(vf.width, 640) : 440
        panel.setFrame(NSRect(x: vf.midX - w / 2, y: vf.maxY - h - 14, width: w, height: h), display: true)
        panel.orderFrontRegardless()  // does not activate the app or steal focus
        visible = true

        hideWork?.cancel()
        let delay = autoHideAfter ?? (style == .confirm || style == .kill ? nil : 2.5)
        if let delay {
            let w = DispatchWorkItem { [weak self] in MainActor.assumeIsolated { self?.hide() } }
            hideWork = w
            DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: w)
        }
    }

    func hide() {
        hideWork?.cancel()
        panel.orderOut(nil)
        visible = false
    }
}
