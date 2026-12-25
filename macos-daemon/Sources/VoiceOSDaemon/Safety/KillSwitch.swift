import Foundation
import CoreGraphics
import Darwin

/// Shared abort/pause state. Read by every actuation path; written only by host code (never an LLM).
final class AbortGate: @unchecked Sendable {
    private let s = Locked<(paused: Bool, generation: Int)>((false, 0))
    var paused: Bool { s.value.paused }
    var generation: Int { s.value.generation }
    @discardableResult
    func trip() -> Int { s.with { $0.paused = true; $0.generation += 1; return $0.generation } }
    func resume() { s.with { $0.paused = false } }
    /// Drop whatever is queued or running without pausing: a mouse takeover ends this action, not the session.
    func bump() { s.with { $0.generation += 1 } }
}

/// Tracks processes the daemon started plus the descendants of every orchestrator that is connected, so the kill switch can
/// SIGTERM then SIGKILL them without involving any model.
final class ChildRegistry: @unchecked Sendable {
    private let procs = Locked<[Process]>([])
    private let orchestrators = Locked<[ObjectIdentifier: pid_t]>([:])      // one per connection, only while it is open

    func add(_ p: Process) {
        procs.with { list in
            list.removeAll { !$0.isRunning }
            list.append(p)
        }
    }

    /// Not for a client that has already left: `forget` has been and will not come again, and pids are given out anew.
    func setOrchestrator(_ pid: pid_t, of client: AnyObject, isOpen: () -> Bool) {
        orchestrators.with { if isOpen() { $0[ObjectIdentifier(client)] = pid } }
    }

    func forget(_ client: AnyObject) { orchestrators.with { _ = $0.removeValue(forKey: ObjectIdentifier(client)) } }

    static func children(of pid: pid_t) -> [pid_t] {
        var buf = [pid_t](repeating: 0, count: 1024)
        let bytes = proc_listchildpids(pid, &buf, Int32(buf.count * MemoryLayout<pid_t>.size))
        guard bytes > 0 else { return [] }
        // Some OS builds return a byte count, others a pid count. Pids are never 0 here, so trim on that.
        let n = min(buf.count, Int(bytes) > buf.count ? Int(bytes) / MemoryLayout<pid_t>.size : Int(bytes))
        return buf.prefix(n).filter { $0 > 0 }
    }

    static func descendants(of pid: pid_t, depth: Int = 0) -> [pid_t] {
        guard depth < 8 else { return [] }
        var out: [pid_t] = []
        for c in children(of: pid) { out.append(c); out += descendants(of: c, depth: depth + 1) }
        return out
    }

    /// SIGTERM everything, then SIGKILL survivors after `grace` seconds. Returns the pids signalled.
    @discardableResult
    func killAll(grace: TimeInterval = 0.4) -> [pid_t] {
        var pids = procs.with { list -> [pid_t] in
            let r = list.filter(\.isRunning).map(\.processIdentifier)
            list.removeAll()
            return r
        }
        for orch in orchestrators.value.values where orch > 0 { pids += Self.descendants(of: orch) }
        let me = getpid()
        pids = Array(Set(pids)).filter { $0 != me && $0 > 1 }
        for p in pids { kill(p, SIGTERM) }
        let victims = pids
        DispatchQueue.global().asyncAfter(deadline: .now() + grace) {
            for p in victims where kill(p, 0) == 0 { kill(p, SIGKILL) }
        }
        return pids
    }
}

/// Out-of-band hardware kill switch: double-tap Escape (inside the configured window, default 300 ms)
/// or Control-Option-Command-K. Also the physical-Return channel for Tier-2 confirmations, the Control-Option-Space
/// session toggle, and the mouse takeover. Events the daemon synthesizes itself are ignored throughout.
final class KillSwitch: @unchecked Sendable {
    var onTrigger: (@Sendable (String) -> Void)?
    var onConfirmReturn: (@Sendable () -> Void)?
    /// The person moved or clicked the real mouse while the agent was operating the desktop.
    var onUserTakeover: (@Sendable (String) -> Void)?
    /// Control-Option-Space. Returns true when it was used, so the key is not also passed to the focused app.
    var onToggleChord: (@Sendable (_ keycode: Int, _ flags: CGEventFlags, _ autorepeat: Bool) -> Bool)?
    let takeover: Takeover
    var mouseTakeoverArmed: Bool { takeover.moving || (takeover.armed && !confirmArmed) }
    private var mouseTap: CFMachPort?
    private let armed = Locked<Bool>(false)
    private var tap: CFMachPort?
    private var lastEscape: TimeInterval = 0
    private let windowSeconds: Double

    init(windowMs: Int, takeover: Takeover = Takeover()) {
        windowSeconds = Double(windowMs) / 1000.0
        self.takeover = takeover
    }

    /// A confirmation needs a key from the keyboard: not one this daemon typed, nor one another program posted.
    static func isPhysical(sourcePid: Int64, tagged: Bool) -> Bool { sourcePid == 0 && !tagged }

    var isInstalled: Bool { tap != nil }
    var confirmArmed: Bool { armed.value }
    func armConfirm(_ on: Bool) { armed.with { $0 = on } }

    /// Pure decision logic, exposed for the self-test.
    func registerEscape(at t: TimeInterval) -> Bool {
        defer { lastEscape = t }
        return lastEscape > 0 && (t - lastEscape) <= windowSeconds
    }

    @discardableResult
    func install() -> Bool {
        if tap != nil { return true }
        let mask = CGEventMask(1 << CGEventType.keyDown.rawValue)
        let me = Unmanaged.passUnretained(self).toOpaque()
        guard let t = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap, options: .defaultTap,
                                        eventsOfInterest: mask, callback: killSwitchCallback, userInfo: me) else {
            return false  // Accessibility / Input Monitoring not granted yet
        }
        tap = t
        let src = CFMachPortCreateRunLoopSource(kCFAllocatorDefault, t, 0)
        TapThread.shared.add(src)
        CGEvent.tapEnable(tap: t, enable: true)
        installMouseTap()
        return true
    }

    /// Listen-only and separate from the key tap: the pointer must never wait on this process.
    private func installMouseTap() {
        if mouseTap != nil { return }
        let types: [CGEventType] = [.mouseMoved, .leftMouseDown, .leftMouseDragged]
        let mask = types.reduce(CGEventMask(0)) { $0 | CGEventMask(1 << $1.rawValue) }
        guard let t = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .tailAppendEventTap, options: .listenOnly,
                                        eventsOfInterest: mask, callback: mouseCallback,
                                        userInfo: Unmanaged.passUnretained(self).toOpaque()) else {
            log("mouse takeover tap not installed")
            return
        }
        mouseTap = t
        TapThread.shared.add(CFMachPortCreateRunLoopSource(kCFAllocatorDefault, t, 0))
        CGEvent.tapEnable(tap: t, enable: true)
    }

    fileprivate func handleMouse(type: CGEventType, event: CGEvent) {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let t = mouseTap { CGEvent.tapEnable(tap: t, enable: true) }
            return
        }
        if let why = takeover.mouse(at: event.location, click: type == .leftMouseDown, synthetic: ActionExecutor.isSynthetic(event),
                                    suppressed: confirmArmed) {
            onUserTakeover?(why)
        }
    }

    fileprivate func handle(type: CGEventType, event: CGEvent) -> Unmanaged<CGEvent>? {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let t = tap { CGEvent.tapEnable(tap: t, enable: true) }
            return Unmanaged.passUnretained(event)
        }
        guard type == .keyDown, !ActionExecutor.isSynthetic(event) else { return Unmanaged.passUnretained(event) }
        let code = event.getIntegerValueField(.keyboardEventKeycode)
        let repeatFlag = event.getIntegerValueField(.keyboardEventAutorepeat)
        let flags = event.flags
        if code == 53, repeatFlag == 0 {  // Escape
            if registerEscape(at: ProcessInfo.processInfo.systemUptime) {
                lastEscape = 0
                onTrigger?("double-escape")
            }
        } else if code == 40, flags.contains([.maskControl, .maskAlternate, .maskCommand]) {  // ⌃⌥⌘K
            onTrigger?("ctrl-opt-cmd-k")
        } else if onToggleChord?(Int(code), flags, repeatFlag != 0) == true {
            return nil
        } else if code == 36 || code == 76, armed.value, repeatFlag == 0,   // Return / keypad Enter
                  Self.isPhysical(sourcePid: event.getIntegerValueField(.eventSourceUnixProcessID), tagged: false) {
            armed.with { $0 = false }
            onConfirmReturn?()
            return nil  // swallow: the confirmation Return must not reach the focused app
        }
        return Unmanaged.passUnretained(event)
    }
}

private let killSwitchCallback: CGEventTapCallBack = { _, type, event, refcon in
    guard let refcon else { return Unmanaged.passUnretained(event) }
    let ks = Unmanaged<KillSwitch>.fromOpaque(refcon).takeUnretainedValue()
    return ks.handle(type: type, event: event)
}

private let mouseCallback: CGEventTapCallBack = { _, type, event, refcon in
    if let refcon { Unmanaged<KillSwitch>.fromOpaque(refcon).takeUnretainedValue().handleMouse(type: type, event: event) }
    return Unmanaged.passUnretained(event)
}
