import Foundation
import CoreGraphics

/// Two quick presses of the same modifier, with nothing else in between. A key, a click or another modifier means it was
/// being used to type or click (accents, @, #), and a long second press is someone holding it to talk.
struct DoubleTap {
    let windowMs: Double        // first press to second press
    let maxHoldMs: Double       // longer than this is a hold, not a tap
    private var downAt: Double?
    private var firstAt: Double?
    init(windowMs: Double, maxHoldMs: Double) { self.windowMs = windowMs; self.maxHoldMs = maxHoldMs }

    /// Feed the watched key's press and release. True on the release that completes a double tap.
    mutating func key(down: Bool, at ms: Double, alone: Bool) -> Bool {
        if down {
            guard alone else { interrupt(); return false }
            if let f = firstAt, ms - f > windowMs { firstAt = nil }
            downAt = ms
            return false
        }
        guard let d = downAt else { return false }
        downAt = nil
        guard ms - d <= maxHoldMs else { firstAt = nil; return false }
        if firstAt != nil { firstAt = nil; return true }
        firstAt = d
        return false
    }

    mutating func interrupt() { downAt = nil; firstAt = nil }
}

/// The talk key (default Right Option). A listen-only CGEventTap: nothing is swallowed and no keystroke content is read.
/// Double-tapping it toggles the live session (as does Control-Option-Space, through the kill switch's tap, which can
/// keep that chord from also switching the input source); holding it talks.
final class PTTHotkey: @unchecked Sendable {
    static let named: [String: Int] = ["right_option": 61, "left_option": 58, "right_command": 54, "right_control": 62,
                                       "right_shift": 60, "fn": 63]
    /// Fires only for a deliberate hold: the key must stay down for `holdMs` with no other key or modifier joining it.
    /// A quick tap, or Right Option used as a typing modifier (accents, @, #), never starts a session or makes a sound.
    var onChange: (@Sendable (Bool) -> Void)?
    /// Start or stop the live conversation.
    var onToggle: (@Sendable () -> Void)?
    enum ToggleMode: String, Sendable { case doubleTap = "double_tap", chord, both, off }
    private let settings = Locked<(toggle: ToggleMode, key: Int, hold: Bool)>((.both, 61, true))
    private let tapDown = Locked<Bool>(false)
    private let taps = Locked<DoubleTap?>(nil)
    var toggle: ToggleMode { settings.value.toggle }
    var holdToTalk: Bool { settings.value.hold }
    var toggleKeyName: String { Self.name(of: settings.value.key) }
    let holdMs: Int = Int(ProcessInfo.processInfo.environment["VOICEOS_PTT_HOLD_MS"] ?? "") ?? 300
    private let pending = Locked<DispatchWorkItem?>(nil)
    private let active = Locked<Bool>(false)
    private let keycode = Locked<Int>(61)
    private let down = Locked<Bool>(false)
    private var tap: CFMachPort?

    var isInstalled: Bool { tap != nil }
    func setKey(name: String) -> Bool {
        guard let c = Self.named[name] else { return false }
        keycode.with { $0 = c }; return true
    }
    var keyName: String { Self.name(of: keycode.value) }
    private static func name(of code: Int) -> String { named.first { $0.value == code }?.key ?? "custom" }

    /// All or nothing: an unknown value changes nothing.
    @discardableResult
    func configure(toggle: String?, toggleKey: String?, holdToTalk: Bool?) -> Bool {
        var mode: ToggleMode?, code: Int?
        if let toggle { guard let m = ToggleMode(rawValue: toggle) else { return false }; mode = m }
        if let toggleKey { guard let c = Self.named[toggleKey] else { return false }; code = c }
        settings.with { s in
            if let mode { s.toggle = mode }
            if let code { s.key = code }
            if let holdToTalk { s.hold = holdToTalk }
        }
        taps.with { $0?.interrupt() }
        if holdToTalk == false { cancelPending() }
        return true
    }

    static func isToggleChord(keycode: Int, flags: CGEventFlags, autorepeat: Bool) -> Bool {
        keycode == 49 && !autorepeat && flags.contains([.maskControl, .maskAlternate])
            && flags.isDisjoint(with: [.maskCommand, .maskShift])
    }

    /// Called by the kill switch's tap. True when the key was used.
    func chord(keycode: Int, flags: CGEventFlags, autorepeat: Bool) -> Bool {
        let mode = toggle
        guard mode == .chord || mode == .both, Self.isToggleChord(keycode: keycode, flags: flags, autorepeat: autorepeat) else { return false }
        onToggle?()
        return true
    }

    private static func mask(for code: Int) -> CGEventFlags? {
        switch code {
        case 61, 58: return .maskAlternate
        case 54, 55: return .maskCommand
        case 62, 59: return .maskControl
        case 60, 56: return .maskShift
        case 63: return .maskSecondaryFn
        default: return nil
        }
    }

    /// Track the toggle key's presses for the double tap.
    private func watchTaps(keycode code: Int, flags: CGEventFlags) {
        let s = settings.value
        guard s.toggle == .doubleTap || s.toggle == .both, let mask = Self.mask(for: s.key) else { return }
        guard code == s.key else { taps.with { $0?.interrupt() }; return }
        let down = flags.contains(mask)
        guard tapDown.with({ d -> Bool in let changed = d != down; d = down; return changed }) else { return }
        let others: CGEventFlags = [.maskAlternate, .maskCommand, .maskControl, .maskShift, .maskSecondaryFn]
        let alone = flags.intersection(others.subtracting(mask)).isEmpty
        let now = ProcessInfo.processInfo.systemUptime * 1000
        let hit = taps.with { t -> Bool in
            if t == nil { t = DoubleTap(windowMs: 350, maxHoldMs: Double(holdMs)) }
            return t!.key(down: down, at: now, alone: alone)
        }
        if hit { onToggle?() }
    }

    /// Pure edge detection, exposed for the self-test. Returns the new pressed state when it changed.
    func edge(keycode code: Int, flags: CGEventFlags) -> Bool? {
        guard code == keycode.value else { return nil }
        guard let mask = Self.mask(for: code) else { return nil }
        let now = flags.contains(mask)
        let changed = down.with { d -> Bool in let c = d != now; d = now; return c }
        return changed ? now : nil
    }

    @discardableResult
    func install() -> Bool {
        if tap != nil { return true }
        let me = Unmanaged.passUnretained(self).toOpaque()
        guard let t = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .tailAppendEventTap, options: .listenOnly,
                                        // keyDown and clicks only say the key is being used as a modifier; their content is never read.
                                        eventsOfInterest: [CGEventType.flagsChanged, .keyDown, .leftMouseDown, .rightMouseDown]
                                            .reduce(CGEventMask(0)) { $0 | CGEventMask(1 << $1.rawValue) },
                                        callback: pttCallback, userInfo: me) else { return false }
        tap = t
        TapThread.shared.add(CFMachPortCreateRunLoopSource(kCFAllocatorDefault, t, 0))
        CGEvent.tapEnable(tap: t, enable: true)
        return true
    }

    fileprivate func handle(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let t = tap { CGEvent.tapEnable(tap: t, enable: true) }
            return
        }
        if ActionExecutor.isSynthetic(event) { return }                      // what the agent types is not the person
        let code = Int(event.getIntegerValueField(.keyboardEventKeycode))
        if type != .flagsChanged { cancelPending(); taps.with { $0?.interrupt() }; return }   // chord or click: modifier use
        watchTaps(keycode: code, flags: event.flags)
        guard let pressed = edge(keycode: code, flags: event.flags) else {
            if code != keycode.value { cancelPending() }                      // another modifier joined
            return
        }
        if pressed {
            guard holdToTalk else { return }
            let item = DispatchWorkItem { [weak self] in
                guard let self, self.down.value else { return }
                self.active.with { $0 = true }
                self.onChange?(true)
            }
            pending.with { $0?.cancel(); $0 = item }
            DispatchQueue.main.asyncAfter(deadline: .now() + .milliseconds(holdMs), execute: item)
        } else {
            cancelPending()
            if active.with({ a -> Bool in let was = a; a = false; return was }) { onChange?(false) }
        }
    }

    private func cancelPending() { pending.with { $0?.cancel(); $0 = nil } }
}

private let pttCallback: CGEventTapCallBack = { _, type, event, refcon in
    if let refcon { Unmanaged<PTTHotkey>.fromOpaque(refcon).takeUnretainedValue().handle(type: type, event: event) }
    return Unmanaged.passUnretained(event)
}
