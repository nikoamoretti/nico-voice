import AppKit

enum HUDStyle: String, Sendable { case info, running, done, error, confirm, kill }

/// Borderless, non-activating, click-through translucent status panel. Never takes focus.
@MainActor
final class HUDPanel {
    private let panel: NSPanel
    private let titleLabel = NSTextField(labelWithString: "")
    private let detailLabel = NSTextField(labelWithString: "")
    private let tint = NSView()
    private let badgeLabel = NSTextField(labelWithString: "")
    private(set) var badge = ""
    private let widest: NSLayoutConstraint
    private var hideWork: DispatchWorkItem?
    private(set) var style: HUDStyle = .info
    private(set) var title = ""
    private(set) var detail = ""
    private(set) var visible = false

    /// Badges that describe a conversation in progress: they stay up until replaced, in a small pill when there is no text.
    static let liveBadges: Set<String> = ["LIVE", "SPEAKING", "ACTING", "TEXT"]

    static func badgeColor(_ badge: String) -> NSColor {
        switch badge {
        case "LIVE": return .systemPurple
        case "SPEAKING": return .systemBlue
        case "TEXT": return .systemIndigo
        case "ACTING": return .systemTeal
        case "CONFIRM": return .systemOrange
        case "STOPPED": return .systemRed
        default: return .systemGray
        }
    }

    static func width(badge: String, detail: String, style: HUDStyle) -> CGFloat {
        if style == .kill { return 640 }
        return liveBadges.contains(badge) && badge != "SPEAKING" && detail.isEmpty ? 260 : 440
    }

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
        widest = fx.widthAnchor.constraint(lessThanOrEqualToConstant: 440)
        tint.frame = fx.bounds
        tint.autoresizingMask = [.width, .height]
        tint.wantsLayer = true
        fx.addSubview(tint)

        titleLabel.font = .systemFont(ofSize: 15, weight: .semibold)
        titleLabel.textColor = .labelColor
        titleLabel.lineBreakMode = .byTruncatingTail
        detailLabel.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
        detailLabel.textColor = .secondaryLabelColor
        detailLabel.maximumNumberOfLines = 8
        detailLabel.lineBreakMode = .byWordWrapping
        detailLabel.cell?.truncatesLastVisibleLine = true
        detailLabel.preferredMaxLayoutWidth = 408
        badgeLabel.font = .systemFont(ofSize: 10, weight: .heavy)
        badgeLabel.textColor = .white
        badgeLabel.alignment = .center
        badgeLabel.wantsLayer = true
        badgeLabel.layer?.cornerRadius = 7
        badgeLabel.layer?.masksToBounds = true
        badgeLabel.isHidden = true
        for l in [titleLabel, detailLabel, badgeLabel] {
            l.translatesAutoresizingMaskIntoConstraints = false
            fx.addSubview(l)
        }
        NSLayoutConstraint.activate([
            widest,
            titleLabel.leadingAnchor.constraint(equalTo: fx.leadingAnchor, constant: 16),
            titleLabel.trailingAnchor.constraint(equalTo: fx.trailingAnchor, constant: -84),
            badgeLabel.trailingAnchor.constraint(equalTo: fx.trailingAnchor, constant: -12),
            badgeLabel.topAnchor.constraint(equalTo: fx.topAnchor, constant: 13),
            badgeLabel.widthAnchor.constraint(equalToConstant: 64),
            badgeLabel.heightAnchor.constraint(equalToConstant: 16),
            titleLabel.topAnchor.constraint(equalTo: fx.topAnchor, constant: 12),
            detailLabel.leadingAnchor.constraint(equalTo: titleLabel.leadingAnchor),
            detailLabel.trailingAnchor.constraint(equalTo: fx.trailingAnchor, constant: -16),
            detailLabel.topAnchor.constraint(equalTo: titleLabel.bottomAnchor, constant: 4),
        ])
        panel.contentView = fx
    }

    func update(title: String, detail: String = "", style: HUDStyle = .info, autoHideAfter: TimeInterval? = nil, badge: String = "") {
        let vf = (NSScreen.main ?? NSScreen.screens.first)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        lay(title: title, detail: detail, style: style, badge: badge, in: vf)
        panel.orderFrontRegardless()  // does not activate the app or steal focus
        visible = true

        hideWork?.cancel()
        let delay = autoHideAfter ?? (style == .confirm || style == .kill || Self.liveBadges.contains(badge) ? nil : 2.5)
        if let delay {
            let w = DispatchWorkItem { [weak self] in MainActor.assumeIsolated { self?.hide() } }
            hideWork = w
            DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: w)
        }
    }

    /// The texts, the colours and the frame, for a display with this much room. Shows nothing: the self-test measures it.
    func lay(title: String, detail: String, style: HUDStyle, badge: String, in vf: NSRect) {
        self.title = title; self.detail = detail; self.style = style; self.badge = badge
        badgeLabel.isHidden = badge.isEmpty
        badgeLabel.stringValue = badge
        badgeLabel.layer?.backgroundColor = Self.badgeColor(badge).cgColor
        let caption = badge == "SPEAKING"             // what is being said grows at its end: that is the part to show
        titleLabel.lineBreakMode = caption ? .byTruncatingHead : .byTruncatingTail
        titleLabel.stringValue = caption ? title.split(whereSeparator: \.isNewline).joined(separator: " ") : title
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

        let wrapped = detail.split(separator: "\n", omittingEmptySubsequences: false).reduce(0) { $0 + max(1, Int((Double($1.count) / 56).rounded(.up))) }
        let lines = max(1, min(8, wrapped))
        let h: CGFloat = detail.isEmpty ? 48 : 46 + CGFloat(lines) * 15
        var asked = Self.width(badge: badge, detail: detail, style: style)
        if asked < 440, titleLabel.intrinsicContentSize.width > asked - 100 { asked = 440 }     // the compact pill has 160 points for words
        let w = min(vf.width, asked)
        let x = vf.midX - w / 2
        // Left to itself the panel grows with its title, 3,000 points for a long reply. Only a question and the stop banner may, up to
        // the edge of the screen: what they say is worth more than their shape.
        widest.constant = style == .confirm || style == .kill ? vf.maxX - x : w
        panel.setFrame(NSRect(x: x, y: vf.maxY - h - 14, width: w, height: h), display: true)
    }

    /// What Auto Layout made of it, for the self-test.
    var laidOut: (panel: NSRect, title: NSRect, badge: NSRect, wholeTitle: Bool, cutsStart: Bool) {
        panel.layoutIfNeeded()
        return (panel.frame, titleLabel.frame, badgeLabel.frame, titleLabel.frame.width >= titleLabel.intrinsicContentSize.width - 0.5,
                titleLabel.lineBreakMode == .byTruncatingHead)
    }

    func hide() {
        hideWork?.cancel()
        panel.orderOut(nil)
        visible = false
    }
}
