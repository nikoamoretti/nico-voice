import Foundation
import AppKit
import ApplicationServices
import OSAKit

/// Runs JXA through a cache of compiled OSAScripts (the "persistent runner"). Main-thread only.
@MainActor
final class JXARunner {
    private var cache: [String: OSAScript] = [:]

    func run(_ source: String) throws -> String {
        let script: OSAScript
        if let c = cache[source] { script = c } else {
            guard let lang = OSALanguage(forName: "JavaScript") else { throw RPCError.failed("JavaScript OSA language unavailable") }
            script = OSAScript(source: source, language: lang)
            if cache.count > 64 { cache.removeAll() }
            cache[source] = script
        }
        var err: NSDictionary?
        let out = script.executeAndReturnError(&err)
        if let err {
            let msg = (err[OSAScriptErrorMessageKey] as? String) ?? "\(err)"
            throw RPCError.failed("jxa error: \(msg)")
        }
        return out?.stringValue ?? ""
    }
}

/// One-shot waiter for an AX notification (`observe`).
private final class AXWaiter: @unchecked Sendable {
    let done = Locked<Bool>(false)
    var cont: CheckedContinuation<String?, Never>?
    func finish(_ name: String?) {
        let first = done.with { d -> Bool in let was = d; d = true; return !was }
        if first { cont?.resume(returning: name) }
    }
}

/// The actuation ladder.
///  Rung 1: `jxa.run` (and the orchestrator's CLI/API/LSP drivers, which never reach this process).
///  Rung 2: DMI primitives on AX elements: `access`, `set_state`, `press`, `observe`.
///  Rung 4: foreground fallback (activate + CGEvent keyboard/mouse), last resort.
/// Every mutation goes through one serial queue that the kill switch can invalidate in O(1).
final class ActionExecutor: @unchecked Sendable {
    let ax: AXTreeBridge
    let perms: Permissions
    let gate: AbortGate
    let children: ChildRegistry
    let takeover: Takeover
    private let queue = DispatchQueue(label: "voiceos.actuation", qos: .userInitiated)
    private let pendingCount = Locked<Int>(0)
    var onCursor: (@Sendable (Double, Double) -> Void)?
    /// A click ripple on the overlay where a press or click really landed (after the events were posted).
    var onRipple: (@Sendable (Double, Double) -> Void)?
    private let jxa: JXARunner
    private let host: ScriptHost

    @MainActor init(ax: AXTreeBridge, perms: Permissions, gate: AbortGate, children: ChildRegistry, takeover: Takeover = Takeover()) {
        self.ax = ax; self.perms = perms; self.gate = gate; self.children = children; self.takeover = takeover
        self.jxa = JXARunner()
        let host = ScriptHost(spawned: { children.add($0) })
        self.host = host
        NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: nil) { _ in host.retire() }
    }

    var pending: Int { pendingCount.value }
    private let scripts = Locked<[Process]>([])
    /// A script already typing or clicking in its own process does not look at the gate: end it.
    func cancelScripts(hostToo: Bool = false) { scripts.with { list in for p in list where p.isRunning { p.terminate() }; list.removeAll() }; host.cancel(idleToo: hostToo) }

    /// Serialise work; anything still queued when the kill switch trips or the person takes the mouse is discarded unrun.
    /// `reading` work moves nothing, so a takeover does not refuse it.
    func submit<T: Sendable>(reading: Bool = false, _ work: @escaping @Sendable () throws -> T) async throws -> T {
        if gate.paused { throw RPCError.paused() }
        if !reading { try takeover.check() }
        let gen = gate.generation
        pendingCount.with { $0 += 1 }
        return try await withCheckedThrowingContinuation { (c: CheckedContinuation<T, Error>) in
            queue.async { [self] in
                defer { pendingCount.with { $0 -= 1 } }
                if gate.paused { c.resume(throwing: RPCError.paused()); return }
                if gate.generation != gen { c.resume(throwing: RPCError.takenOver()); return }
                if !reading { takeover.begin() }
                defer { if !reading { takeover.end() } }
                do { c.resume(returning: try work()) } catch { c.resume(throwing: error) }
            }
        }
    }

    // MARK: Rung 1: JXA

    private static let jxaForbidden = ["doShellScript", "do shell script", "ObjC.", "NSTask", "$.NS", "Library.", "eval(", "Function("]
    private static let appRegex = try! NSRegularExpression(pattern: #"Application\(\s*['"]([^'"]+)['"]\s*\)|tell application "([^"]+)""#)

    func vetJXA(_ source: String) throws {
        if gate.paused { throw RPCError.paused() }
        try takeover.check()
        for bad in Self.jxaForbidden where source.contains(bad) {
            throw RPCError.denied("jxa contains forbidden construct '\(bad)'; use the policy-gated CLI driver instead")
        }
        if let hit = perms.mentionsDeniedPath(source) { throw RPCError.denied("jxa references denied path \(hit)") }
        let ns = source as NSString
        for m in Self.appRegex.matches(in: source, range: NSRange(location: 0, length: ns.length)) {
            let r = m.range(at: 1).location != NSNotFound ? m.range(at: 1) : m.range(at: 2)
            let name = ns.substring(with: r)
            if name != "System Events" && !perms.isAppAllowed(name) { throw RPCError.denied(refusal(name)) }
        }
        if let name = perms.deniedAppMentioned(source) { throw RPCError.denied(refusal(name)) }
        // System Events typing or clicking is native input by another door: same refusals (password fields, denied apps).
        if source.contains("System Events"), ["keystroke", "keyCode", "key code", "click", "AXPress", "perform("].contains(where: source.contains) {
            try checkTyping()
        }
    }

    private func refusal(_ name: String) -> String {
        perms.isAppDenied(name) ? "app '\(name)' is in denied_apps" : "app '\(name)' is not in allowed_apps"
    }

    /// `warm`: one of the orchestrator's own fixed scripts, which may run in the kept-running host. Never set for a model's.
    func runJXA(_ source: String, isolated: Bool, timeoutMs: Int, warm: Bool = false) async throws -> JObj {
        let gen = gate.generation
        try vetJXA(source)
        let t0 = nowMs()
        let out: String
        takeover.begin()
        defer { takeover.end() }
        if isolated {
            do {
                let gate = self.gate
                if warm, let v = try await host.run(source, timeoutMs: timeoutMs, stillWanted: { gate.generation == gen }) {
                    out = v.trimmingCharacters(in: .whitespacesAndNewlines)
                } else {
                    if warm && gate.generation != gen { throw RPCError.takenOver() }
                    out = try await runOsascript(source, timeoutMs: timeoutMs)
                }
            } catch {
                if gate.generation != gen { throw gate.paused ? RPCError.paused() : RPCError.takenOver() }
                throw error
            }
        } else {
            out = try await MainActor.run {
                if self.gate.paused { throw RPCError.paused() }
                if self.gate.generation != gen { throw RPCError.takenOver() }
                return try self.jxa.run(source)
            }
        }
        return JObj(["ok": true, "rung": 1, "output": String(out.prefix(isolated ? 400_000 : 20_000)), "ms": nowMs() - t0, "isolated": isolated])
    }

    private func runOsascript(_ source: String, timeoutMs: Int) async throws -> String {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        p.arguments = ["-l", "JavaScript", "-e", source]
        let out = Pipe(), err = Pipe()
        p.standardOutput = out; p.standardError = err
        // Not `waitUntilExit`: on a background thread it can miss the end and never return, and the call was never answered.
        let ended = DispatchSemaphore(value: 0)
        p.terminationHandler = { _ in ended.signal() }
        try p.run()
        children.add(p)
        scripts.with { $0.removeAll { !$0.isRunning }; $0.append(p) }
        let kill = DispatchWorkItem { if p.isRunning { p.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + .milliseconds(timeoutMs), execute: kill)
        let (o, e): (Data, Data) = await withCheckedContinuation { c in
            DispatchQueue.global().async {
                let o = out.fileHandleForReading.readDataToEndOfFile()
                let e = err.fileHandleForReading.readDataToEndOfFile()
                ended.wait(); c.resume(returning: (o, e))
            }
        }
        kill.cancel()
        if p.terminationStatus != 0 {
            throw RPCError.failed("osascript exit \(p.terminationStatus): \(String(decoding: e, as: UTF8.self).prefix(400))")
        }
        return String(decoding: o, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    // MARK: Rung 2: DMI

    private func checkApp(pid: pid_t) throws {
        guard let app = NSRunningApplication(processIdentifier: pid), let name = app.localizedName else {
            throw RPCError.failed("process \(pid) is gone")
        }
        guard perms.isAppAllowed(app) else { throw RPCError.denied(refusal(name)) }
    }

    func axPerform(_ p: JObj) async throws -> JObj {
        guard let op = p.string("op") else { throw RPCError.invalid("op required") }
        if op == "foreground" { return try await foreground(p) }
        guard AXTreeBridge.isTrusted() else {
            throw RPCError.denied("Accessibility permission not granted to voiceos-daemon")
        }
        guard let id = p.string("element"), let ref = ax.resolve(id) else {
            throw RPCError.failed("stale_element: unknown or expired element id; re-read world.get_snapshot")
        }
        try checkApp(pid: ref.pid)
        // Numbers are handed out again whenever the screen changes: act only if this is still the control that was approved.
        if let expected = p.string("expect_label"), !expected.isEmpty, AXTreeBridge.label(ref.el) != expected {
            throw RPCError.failed("stale_element: the screen changed; re-read world.get_snapshot")
        }
        let bridge = ax
        switch op {
        case "access":
            return try await submit(reading: true) { JObj(["ok": true, "rung": 2, "element": bridge.describe(ref)]) }
        case "press":
            let action = p.string("action") ?? "AXPress"
            let frame = AXTreeBridge.frame(ref.el)
            let cursor = onCursor, ripple = onRipple
            return try await submit {
                AXTreeBridge.patient(ref.el)
                let rc = AXUIElementPerformAction(ref.el, action as CFString)
                guard rc == .success else { throw RPCError.failed("AXUIElementPerformAction \(action) failed: \(rc.rawValue)") }
                if frame.count == 4 {
                    cursor?(frame[0] + frame[2] / 2, frame[1] + frame[3] / 2)
                    ripple?(frame[0] + frame[2] / 2, frame[1] + frame[3] / 2)
                }
                return JObj(["ok": true, "rung": 2, "action": action])
            }
        case "set_state":
            guard let attr = p.string("attribute"), let value = p[ "value"] else { throw RPCError.invalid("attribute and value required") }
            let map = ["value": "AXValue", "focused": "AXFocused", "selected": "AXSelected"]
            guard let axAttr = map[attr] else { throw RPCError.invalid("attribute must be value|focused|selected") }
            let cf: CFTypeRef
            if let s = value as? String { cf = s as CFString }
            else if let n = value as? NSNumber { cf = n }
            else { throw RPCError.invalid("value must be string, number or bool") }
            let box = UncheckedBox(cf)
            return try await submit {
                AXTreeBridge.patient(ref.el)
                let rc = AXUIElementSetAttributeValue(ref.el, axAttr as CFString, box.v)
                guard rc == .success else { throw RPCError.failed("set \(axAttr) failed: \(rc.rawValue)") }
                return JObj(["ok": true, "rung": 2, "attribute": axAttr])
            }
        case "observe":
            let names = (p["notifications"] as? [String]) ?? ["AXValueChanged", "AXFocusedUIElementChanged", "AXTitleChanged"]
            let timeout = Double(p.int("timeout_ms") ?? 1000) / 1000
            let t0 = nowMs()
            let hit = await Self.waitForNotification(ref: ref, names: names, timeout: timeout)
            return JObj(["ok": hit != nil, "rung": 2, "notification": hit ?? NSNull(), "ms": nowMs() - t0])
        default:
            throw RPCError.invalid("unknown ax op \(op)")
        }
    }

    @MainActor
    private static func waitForNotification(ref: AXRef, names: [String], timeout: TimeInterval) async -> String? {
        let waiter = AXWaiter()
        let cb: AXObserverCallback = { _, _, note, refcon in
            guard let refcon else { return }
            Unmanaged<AXWaiter>.fromOpaque(refcon).takeUnretainedValue().finish(note as String)
        }
        var obs: AXObserver?
        guard AXObserverCreate(ref.pid, cb, &obs) == .success, let obs else { return nil }
        let ctx = Unmanaged.passRetained(waiter).toOpaque()
        for n in names { AXObserverAddNotification(obs, ref.el, n as CFString, ctx) }
        let src = AXObserverGetRunLoopSource(obs)
        CFRunLoopAddSource(CFRunLoopGetMain(), src, .commonModes)
        defer {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), src, .commonModes)
            Unmanaged<AXWaiter>.fromOpaque(ctx).release()
        }
        return await withCheckedContinuation { (c: CheckedContinuation<String?, Never>) in
            waiter.cont = c
            DispatchQueue.main.asyncAfter(deadline: .now() + timeout) { waiter.finish(nil) }
        }
    }

    // MARK: Rung 4 foreground fallback

    private func foreground(_ p: JObj) async throws -> JObj {
        let sub = p.string("action") ?? "activate"
        if sub == "post_to_pid" {
            // Private SkyLight background posting stays off unless config/permissions.yaml enables it.
            guard perms.privateSkylight else {
                throw RPCError.denied("enable_private_skylight is false in config/permissions.yaml")
            }
            throw RPCError.failed("SkyLight posting is gated on and intentionally not wired; use Rung 1/2")
        }
        let appName = p.string("app")
        if let appName, !perms.isAppAllowed(appName) { throw RPCError.denied(refusal(appName)) }
        if sub == "key" { try checkTyping() }                // the same refusals as hid.type and hid.hotkey
        if sub == "click", let x = p.double("x"), let y = p.double("y") { try checkTarget(CGPoint(x: x, y: y)) }
        let cursor = onCursor, ripple = onRipple
        return try await submit { [self] in
            switch sub {
            case "activate":
                guard let appName,
                      let app = NSWorkspace.shared.runningApplications.first(where: { $0.localizedName == appName }) else {
                    throw RPCError.failed("app not running")
                }
                app.activate()
                return JObj(["ok": true, "rung": 4, "action": "activate"])
            case "key":
                guard let code = p.int("keycode").flatMap({ CGKeyCode(exactly: $0) }) else { throw RPCError.invalid("keycode 0...65535 required") }
                var flags = CGEventFlags()
                for m in (p["modifiers"] as? [String]) ?? [] {
                    switch m { case "cmd": flags.insert(.maskCommand); case "shift": flags.insert(.maskShift)
                    case "alt": flags.insert(.maskAlternate); case "ctrl": flags.insert(.maskControl); default: break }
                }
                for down in [true, false] {
                    let e = CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down)
                    e?.flags = flags
                    emit(e)
                }
                return JObj(["ok": true, "rung": 4, "action": "key"])
            case "click":
                guard let x = p.double("x"), let y = p.double("y") else { throw RPCError.invalid("x,y required") }
                cursor?(x, y)
                let pt = CGPoint(x: x, y: y)
                for t in [CGEventType.leftMouseDown, .leftMouseUp] {
                    post(t, pt)
                }
                ripple?(x, y)
                return JObj(["ok": true, "rung": 4, "action": "click"])
            default:
                throw RPCError.invalid("unknown foreground action \(sub)")
            }
        }
    }
}

struct UncheckedBox<T>: @unchecked Sendable { let v: T; init(_ v: T) { self.v = v } }
