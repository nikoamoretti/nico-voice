import AppKit
import Foundation

/// Top-bar status state, derived from daemon ground truth so the icon never lies about the microphone.
enum MenuBarState: String, Sendable, CaseIterable {
    case disconnected   // daemon up, orchestrator not connected yet
    case standby        // Skydive ready, microphone closed
    case listening      // Skydive live: microphone open, listening
    case speaking       // Skydive live: Gemini speaking
    case acting         // Skydive live: executing a desktop action
    case confirm        // waiting for spoken "confirm" or physical Return
    case stopped        // emergency kill switch active

    var isLive: Bool {
        switch self {
        case .listening, .speaking, .acting, .confirm: return true
        case .disconnected, .standby, .stopped: return false
        }
    }

    var summary: String {
        switch self {
        case .disconnected: return "VoiceOS — Starting…"
        case .standby:      return "Skydive — Ready (mic off)"
        case .listening:    return "Skydive — Live (Listening)"
        case .speaking:     return "Skydive — Live (Speaking)"
        case .acting:       return "Skydive — Live (Acting)"
        case .confirm:      return "Skydive — Confirm Required"
        case .stopped:      return "Skydive — Stopped (Kill Switch)"
        }
    }

    static func derive(paused: Bool, confirmArmed: Bool, liveActive: Bool, hudBadge: String, connected: Bool) -> MenuBarState {
        if paused { return .stopped }
        if confirmArmed { return .confirm }
        if liveActive {
            switch hudBadge {
            case "SPEAKING": return .speaking
            case "ACTING":   return .acting
            default:         return .listening
            }
        }
        return connected ? .standby : .disconnected
    }

    static func symbolImage(for state: MenuBarState) -> NSImage? {
        let base = NSImage.SymbolConfiguration(pointSize: 15, weight: .semibold)
        switch state {
        case .disconnected:
            let img = NSImage(systemSymbolName: "waveform.slash", accessibilityDescription: state.summary)?
                .withSymbolConfiguration(base)
            img?.isTemplate = true
            return img
        case .standby:
            let img = NSImage(systemSymbolName: "waveform", accessibilityDescription: state.summary)?
                .withSymbolConfiguration(base)
            img?.isTemplate = true
            return img
        case .listening:
            let cfg = base.applying(NSImage.SymbolConfiguration(paletteColors: [.white, .systemRed]))
            let img = NSImage(systemSymbolName: "waveform.circle.fill", accessibilityDescription: state.summary)?
                .withSymbolConfiguration(cfg)
            img?.isTemplate = false
            return img
        case .speaking:
            let cfg = base.applying(NSImage.SymbolConfiguration(paletteColors: [.white, .systemPurple]))
            let img = NSImage(systemSymbolName: "waveform.circle.fill", accessibilityDescription: state.summary)?
                .withSymbolConfiguration(cfg)
            img?.isTemplate = false
            return img
        case .acting:
            let cfg = base.applying(NSImage.SymbolConfiguration(paletteColors: [.white, .systemTeal]))
            let img = NSImage(systemSymbolName: "waveform.circle.fill", accessibilityDescription: state.summary)?
                .withSymbolConfiguration(cfg)
            img?.isTemplate = false
            return img
        case .confirm:
            let cfg = base.applying(NSImage.SymbolConfiguration(paletteColors: [.white, .systemOrange]))
            let img = NSImage(systemSymbolName: "exclamationmark.circle.fill", accessibilityDescription: state.summary)?
                .withSymbolConfiguration(cfg)
            img?.isTemplate = false
            return img
        case .stopped:
            let cfg = base.applying(NSImage.SymbolConfiguration(paletteColors: [.white, .systemRed]))
            let img = NSImage(systemSymbolName: "octagon.fill", accessibilityDescription: state.summary)?
                .withSymbolConfiguration(cfg)
            img?.isTemplate = false
            return img
        }
    }
}

/// macOS menu bar icon + dropdown for VoiceOS / Skydive. Installed only for real user sessions (never in tests/evals).
@MainActor
final class MenuBarItem: NSObject {
    private var item: NSStatusItem?
    private let menu = NSMenu()
    private let headerItem = NSMenuItem(title: "VoiceOS — Starting…", action: nil, keyEquivalent: "")
    private let toggleItem = NSMenuItem(title: "Start Skydive", action: #selector(handleToggle), keyEquivalent: "")
    private let voiceModeItem = NSMenuItem(title: "Reply: Voice + Text", action: #selector(handleVoiceMode), keyEquivalent: "")
    private let textModeItem = NSMenuItem(title: "Reply: Text Only (Silent)", action: #selector(handleTextMode), keyEquivalent: "")
    private let abortItem = NSMenuItem(title: "Emergency Stop (Double-Esc)", action: #selector(handleAbort), keyEquivalent: "")
    private let resumeItem = NSMenuItem(title: "Resume", action: #selector(handleResume), keyEquivalent: "")
    private let logItem = NSMenuItem(title: "Open Activity Log", action: #selector(handleOpenLog), keyEquivalent: "")
    private let quitItem = NSMenuItem(title: "Quit VoiceOS", action: #selector(handleQuit), keyEquivalent: "")

    private(set) var state: MenuBarState = .disconnected
    private(set) var voiceReplies: Bool = true
    var onToggle: (() -> Void)?
    var onReplyMode: ((Bool) -> Void)?
    var onAbort: (() -> Void)?
    var onResume: (() -> Void)?
    var onQuit: (() -> Void)?

    /// Skip the top-bar icon during temp-socket evals/tests or when explicitly disabled.
    static func shouldShow(socketPath: String, env: [String: String] = ProcessInfo.processInfo.environment) -> Bool {
        if env["VOICEOS_NO_MENUBAR"] == "1" { return false }
        if ["/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/"].contains(where: socketPath.hasPrefix) { return false }
        return true
    }

    func install(hotkeyHint: String = "Double-tap Right ⌥ or ⌃⌥Space") {
        guard item == nil else { return }
        let s = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        headerItem.isEnabled = false
        for m in [toggleItem, voiceModeItem, textModeItem, abortItem, resumeItem, logItem, quitItem] { m.target = self }
        menu.autoenablesItems = false
        menu.addItem(headerItem)
        menu.addItem(.separator())
        menu.addItem(toggleItem)
        menu.addItem(.separator())
        menu.addItem(voiceModeItem)
        menu.addItem(textModeItem)
        menu.addItem(.separator())
        menu.addItem(abortItem)
        menu.addItem(resumeItem)
        menu.addItem(.separator())
        let hint = NSMenuItem(title: "Hotkey: \(hotkeyHint)", action: nil, keyEquivalent: "")
        hint.isEnabled = false
        menu.addItem(hint)
        menu.addItem(logItem)
        menu.addItem(.separator())
        menu.addItem(quitItem)
        s.menu = menu
        item = s
        setVoiceReplies(voiceReplies)
        update(state)
    }

    /// Asked after every HUD update, several times a second while a reply is spoken: the image is made for a new state only.
    func update(_ newState: MenuBarState) {
        if newState == state, item?.button?.image != nil { return }
        state = newState
        headerItem.title = newState.summary
        switch newState {
        case .disconnected:
            toggleItem.title = "Waiting for Skydive…"
            toggleItem.isEnabled = false
            abortItem.isHidden = true
            resumeItem.isHidden = true
        case .standby:
            toggleItem.title = "Start Skydive"
            toggleItem.isEnabled = true
            abortItem.isHidden = true
            resumeItem.isHidden = true
        case .listening, .speaking, .acting, .confirm:
            toggleItem.title = "Stop Skydive"
            toggleItem.isEnabled = true
            abortItem.isHidden = false
            resumeItem.isHidden = true
        case .stopped:
            toggleItem.title = "Start Skydive"
            toggleItem.isEnabled = true
            abortItem.isHidden = true
            resumeItem.isHidden = false
        }
        guard let button = item?.button else { return }
        button.image = MenuBarState.symbolImage(for: newState)
        button.toolTip = newState.summary
        button.setAccessibilityTitle(newState.summary)
    }

    func setVoiceReplies(_ enabled: Bool) {
        voiceReplies = enabled
        voiceModeItem.state = enabled ? .on : .off
        textModeItem.state = enabled ? .off : .on
    }

    @objc private func handleToggle() { onToggle?() }
    @objc private func handleVoiceMode() { onReplyMode?(true) }
    @objc private func handleTextMode() { onReplyMode?(false) }
    @objc private func handleAbort() { onAbort?() }
    @objc private func handleResume() { onResume?() }
    @objc private func handleQuit() { onQuit?() }

    @objc private func handleOpenLog() {
        let logPath = expandTilde("~/.voice-os/activity.log")
        if !FileManager.default.fileExists(atPath: logPath) {
            FileManager.default.createFile(atPath: logPath, contents: nil, attributes: [.posixPermissions: 0o600])
        }
        NSWorkspace.shared.open(URL(fileURLWithPath: logPath))
    }
}
