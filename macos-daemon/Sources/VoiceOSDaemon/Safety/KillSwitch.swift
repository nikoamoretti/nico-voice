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
}

/// Tracks processes the daemon started plus the orchestrator's descendants, so the kill switch can
/// SIGTERM then SIGKILL them without involving any model.
final class ChildRegistry: @unchecked Sendable {
    private let procs = Locked<[Process]>([])
    private let orchestratorPid = Locked<pid_t>(0)

    func add(_ p: Process) {
        procs.with { list in
            list.removeAll { !$0.isRunning }
            list.append(p)
        }
    }

    func setOrchestrator(_ pid: pid_t) { orchestratorPid.with { $0 = pid } }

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
        let orch = orchestratorPid.value
        if orch > 0 { pids += Self.descendants(of: orch) }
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
/// or Control-Option-Command-K. Also the physical-Return channel for Tier-2 confirmations.
final class KillSwitch: @unchecked Sendable {
    var onTrigger: (@Sendable (String) -> Void)?
    var onConfirmReturn: (@Sendable () -> Void)?
    private let armed = Locked<Bool>(false)
    private var tap: CFMachPort?
    private var lastEscape: TimeInterval = 0
    private let windowSeconds: Double

    init(windowMs: Int) { windowSeconds = Double(windowMs) / 1000.0 }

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
        return true
    }

    fileprivate func handle(type: CGEventType, event: CGEvent) -> Unmanaged<CGEvent>? {
        if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
            if let t = tap { CGEvent.tapEnable(tap: t, enable: true) }
            return Unmanaged.passUnretained(event)
        }
        guard type == .keyDown else { return Unmanaged.passUnretained(event) }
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
        } else if code == 36 || code == 76, armed.value, repeatFlag == 0 {  // Return / keypad Enter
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
