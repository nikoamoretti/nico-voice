import Foundation
import CoreGraphics

/// Push-to-talk on a modifier key (default Right Option). A listen-only CGEventTap on `flagsChanged`:
/// the key is never swallowed, and no keystroke content is observed.
final class PTTHotkey: @unchecked Sendable {
    static let named: [String: Int] = ["right_option": 61, "left_option": 58, "right_command": 54, "right_control": 62,
                                       "right_shift": 60, "fn": 63]
    var onChange: (@Sendable (Bool) -> Void)?
    private let keycode = Locked<Int>(61)
    private let down = Locked<Bool>(false)
    private var tap: CFMachPort?

    var isInstalled: Bool { tap != nil }
    func setKey(name: String) -> Bool {
        guard let c = Self.named[name] else { return false }
        keycode.with { $0 = c }; return true
    }
    var keyName: String { Self.named.first { $0.value == keycode.value }?.key ?? "custom" }

    /// Pure edge detection, exposed for the self-test. Returns the new pressed state when it changed.
    func edge(keycode code: Int, flags: CGEventFlags) -> Bool? {
        guard code == keycode.value else { return nil }
        let mask: CGEventFlags
        switch code {
        case 61, 58: mask = .maskAlternate
        case 54, 55: mask = .maskCommand
        case 62, 59: mask = .maskControl
        case 60, 56: mask = .maskShift
        case 63: mask = .maskSecondaryFn
        default: return nil
        }
        let now = flags.contains(mask)
        let changed = down.with { d -> Bool in let c = d != now; d = now; return c }
        return changed ? now : nil
    }

    @discardableResult
    func install() -> Bool {
        if tap != nil { return true }
        let me = Unmanaged.passUnretained(self).toOpaque()
        guard let t = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .tailAppendEventTap, options: .listenOnly,
                                        eventsOfInterest: CGEventMask(1 << CGEventType.flagsChanged.rawValue),
                                        callback: pttCallback, userInfo: me) else { return false }
        tap = t
        CFRunLoopAddSource(CFRunLoopGetMain(), CFMachPortCreateRunLoopSource(kCFAllocatorDefault, t, 0), .commonModes)
        CGEvent.tapEnable(tap: t, enable: true)
        return true
    }

    fileprivate func handle(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let t = tap { CGEvent.tapEnable(tap: t, enable: true) }
            return
        }
        guard type == .flagsChanged else { return }
        if let pressed = edge(keycode: Int(event.getIntegerValueField(.keyboardEventKeycode)), flags: event.flags) {
            onChange?(pressed)
        }
    }
}

private let pttCallback: CGEventTapCallBack = { _, type, event, refcon in
    if let refcon { Unmanaged<PTTHotkey>.fromOpaque(refcon).takeUnretainedValue().handle(type: type, event: event) }
    return Unmanaged.passUnretained(event)
}
