import Foundation
import AppKit
import Carbon.HIToolbox

/// Native CGEvent input for the visual tier. Coordinates are logical screen points (top-left origin), already mapped
/// by the orchestrator from the model's 0..1000 space. Every call: serial abortable queue, allowed-app check on the
/// window under the point (or the frontmost app for keys), a refusal for anything belonging to a denied app (including
/// panels floating above the normal windows), and no typing while a secure text field has focus.
extension ActionExecutor {
    static let keycodes: [String: Int] = {
        var m: [String: Int] = ["a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12,
            "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "=": 24, "9": 25,
            "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37, "j": 38, "'": 39,
            "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44, "n": 45, "m": 46, ".": 47, "`": 50]
        for (k, v) in ["return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "backspace": 51, "escape": 53, "esc": 53,
                       "left": 123, "right": 124, "down": 125, "up": 126, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
                       "forwarddelete": 117, "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100,
                       "f9": 101, "f10": 109, "f11": 103, "f12": 111] { m[k] = v }
        return m
    }()

    /// "cmd+shift+t" -> (keycode, flags). Pure, exercised by the self-test.
    static func parseHotkey(_ spec: String) -> (code: Int, flags: CGEventFlags)? {
        var flags = CGEventFlags(), key: String?
        for part in spec.lowercased().split(whereSeparator: { $0 == "+" || $0 == " " }) {
            switch part {
            case "cmd", "command", "meta": flags.insert(.maskCommand)
            case "shift": flags.insert(.maskShift)
            case "alt", "option", "opt": flags.insert(.maskAlternate)
            case "ctrl", "control": flags.insert(.maskControl)
            case "fn": flags.insert(.maskSecondaryFn)
            default: key = String(part)
            }
        }
        guard let key, let code = keycodes[key] else { return nil }
        return (code, flags)
    }

    /// Stamped on every event this daemon synthesizes ("VOS1"), so the event taps can tell its hand from the person's.
    static let syntheticEventTag: Int64 = 0x564F5331
    static func tag(_ e: CGEvent) { e.setIntegerValueField(.eventSourceUserData, value: syntheticEventTag) }
    static func isSynthetic(_ e: CGEvent) -> Bool { e.getIntegerValueField(.eventSourceUserData) == syntheticEventTag }

    /// The one way an event leaves this process.
    func emit(_ e: CGEvent?) {
        guard let e else { return }
        Self.tag(e)
        e.post(tap: .cghidEventTap)
    }

    private func deniedOwner(_ pid: pid_t, _ name: String) -> Bool {
        perms.isAppDenied(name) || NSRunningApplication(processIdentifier: pid).map { perms.isAppDenied($0) } ?? false
    }

    /// Who draws the windows in which macOS asks the person something: a permission, a password, whether to open a download. They
    /// lie over any app without being in front. A test click meant for a button under one answered it (24 Dec 2026).
    static let askers: Set<String> = ["UserNotificationCenter", "SecurityAgent", "coreautha", "LocalAuthenticationRemoteService",
                                      "universalAccessAuthWarn", "CoreServicesUIAgent"]

    /// Such a window on the screen: at this point, or anywhere, since it takes the keyboard and Return presses its first button.
    static func asker(in windows: [[String: Any]], at pt: CGPoint? = nil) -> String? {
        for w in windows {
            guard let name = w[kCGWindowOwnerName as String] as? String, askers.contains(name),
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            let r = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            if r.width > 1, r.height > 1, pt.map(r.contains) ?? true { return name }
        }
        return nil
    }

    static let askedByMacOS = "macOS is asking the user something in a window of its own. Only they may answer it: say so, and wait"

    private static func windows() -> [[String: Any]] {
        CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
    }

    /// Owner of the topmost normal window under a point, skipping this process's own HUD/cursor panels. Refuses when
    /// a denied app has anything there, at any level above that window: password popups float over normal windows.
    private func ownerOfWindow(at pt: CGPoint) throws -> (pid: pid_t, name: String)? {
        let opts = CGWindowListOption(arrayLiteral: .optionOnScreenOnly, .excludeDesktopElements)
        guard let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] else { return nil }
        if Self.asker(in: list, at: pt) != nil { throw RPCError.denied(Self.askedByMacOS) }
        for w in list {
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat],
                  CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0).contains(pt),
                  let pid = w[kCGWindowOwnerPID as String] as? Int32, pid != getpid() else { continue }
            let name = w[kCGWindowOwnerName as String] as? String ?? ""
            if deniedOwner(pid, name) { throw RPCError.denied("app '\(name)' under the pointer is in denied_apps") }
            if (w[kCGWindowLayer as String] as? Int) == 0 { return (pid, name) }
        }
        return nil
    }

    func checkTarget(_ pt: CGPoint) throws {
        let front = NSWorkspace.shared.frontmostApplication
        guard let owner = try ownerOfWindow(at: pt) ?? front.map({ (pid: $0.processIdentifier, name: $0.localizedName ?? "") })
        else { throw RPCError.failed("no window at point") }
        let ok = NSRunningApplication(processIdentifier: owner.pid).map { perms.isAppAllowed($0) } ?? perms.isAppAllowed(owner.name)
        guard ok else { throw RPCError.denied("app '\(owner.name)' under the pointer is not allowed") }
    }

    static func frontWindowCenter() -> CGPoint? {
        guard let pid = NSWorkspace.shared.frontmostApplication?.processIdentifier,
              let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else { return nil }
        for w in list where (w[kCGWindowLayer as String] as? Int) == 0 && (w[kCGWindowOwnerPID as String] as? Int32) == pid {
            if let b = w[kCGWindowBounds as String] as? [String: CGFloat], let ww = b["Width"], let h = b["Height"], ww > 120, h > 120 {
                return CGPoint(x: (b["X"] ?? 0) + ww / 2, y: (b["Y"] ?? 0) + h / 2)
            }
        }
        return nil
    }

    /// The app that would receive a keystroke. A floating panel can have the keyboard without being frontmost.
    private func keyboardOwner() -> NSRunningApplication? {
        var focused: CFTypeRef?
        var pid: pid_t = 0
        let system = AXUIElementCreateSystemWide()
        AXUIElementSetMessagingTimeout(system, 0.25)
        guard AXUIElementCopyAttributeValue(system, "AXFocusedUIElement" as CFString, &focused) == .success, let el = focused,
              CFGetTypeID(el) == AXUIElementGetTypeID(), AXUIElementGetPid(el as! AXUIElement, &pid) == .success else { return nil }
        return NSRunningApplication(processIdentifier: pid)
    }

    func checkTyping() throws {
        if IsSecureEventInputEnabled() { throw RPCError.denied("secure text input is active (password field); refusing to type") }
        if Self.asker(in: Self.windows()) != nil { throw RPCError.denied(Self.askedByMacOS) }
        let front = NSWorkspace.shared.frontmostApplication
        guard let front, perms.isAppAllowed(front) else {
            throw RPCError.denied("frontmost app '\(front?.localizedName ?? "?")' is not allowed")
        }
        if let owner = keyboardOwner(), perms.isAppDenied(owner) {
            throw RPCError.denied("app '\(owner.localizedName ?? "?")' has the keyboard and is in denied_apps")
        }
    }

    func post(_ type: CGEventType, _ pt: CGPoint, button: CGMouseButton = .left, clicks: Int64 = 1) {
        guard let e = CGEvent(mouseEventSource: nil, mouseType: type, mouseCursorPosition: pt, mouseButton: button) else { return }
        e.setIntegerValueField(.mouseEventClickState, value: clicks)
        takeover.syntheticInput()
        emit(e)
    }

    /// Long actions look between steps: a kill switch or a hand on the mouse stops them part-way.
    private func stillOurs(_ generation: Int) -> Bool { !gate.paused && gate.generation == generation }

    /// Eight wheel events that add up to exactly what was asked for, also when that is less than eight pixels.
    static func wheelSteps(dy: Int32, dx: Int32, parts: Int32 = 8) -> [(Int32, Int32)] {
        (0..<parts).map { i in (dy * (i + 1) / parts - dy * i / parts, dx * (i + 1) / parts - dx * i / parts) }
    }

    func hid(_ method: String, _ p: JObj) async throws -> JObj {
        let cursor = onCursor, ripple = onRipple
        switch method {
        case "hid.click":
            guard let x = p.double("x"), let y = p.double("y") else { throw RPCError.invalid("x,y required") }
            let pt = CGPoint(x: x, y: y)
            try checkTarget(pt)
            let right = (p.string("button") ?? "left") == "right"
            let n = Int64(max(1, min(3, p.int("clicks") ?? 1)))
            let gen = gate.generation
            return try await submit { [self] in
                cursor?(x, y)
                let (d, u): (CGEventType, CGEventType) = right ? (.rightMouseDown, .rightMouseUp) : (.leftMouseDown, .leftMouseUp)
                post(.mouseMoved, pt)
                usleep(25_000)                                        // let macOS/Chrome settle hover & target window before click
                for i in 1...n {
                    if !stillOurs(gen) { throw RPCError.takenOver() }
                    post(d, pt, button: right ? .right : .left, clicks: i)
                    ripple?(x, y)
                    usleep(35_000)                                    // realistic press hold so web links & Electron buttons register
                    post(u, pt, button: right ? .right : .left, clicks: i)
                    if i < n { usleep(50_000) }
                }
                return JObj(["ok": true, "rung": 4, "action": "click", "x": x, "y": y, "clicks": Int(n)])
            }
        case "hid.drag":
            guard let x1 = p.double("x1"), let y1 = p.double("y1"), let x2 = p.double("x2"), let y2 = p.double("y2") else {
                throw RPCError.invalid("x1,y1,x2,y2 required")
            }
            let a = CGPoint(x: x1, y: y1), b = CGPoint(x: x2, y: y2)
            try checkTarget(a); try checkTarget(b)
            let gen = gate.generation
            return try await submit { [self] in
                cursor?(x1, y1)
                post(.mouseMoved, a); post(.leftMouseDown, a)
                ripple?(x1, y1)
                let steps = 14
                for i in 1...steps {
                    if !stillOurs(gen) {                              // let go of the button wherever the pointer now is
                        post(.leftMouseUp, CGEvent(source: nil)?.location ?? a)
                        throw RPCError.takenOver()
                    }
                    let t = Double(i) / Double(steps)
                    post(.leftMouseDragged, CGPoint(x: x1 + (x2 - x1) * t, y: y1 + (y2 - y1) * t))
                    usleep(8_000)
                }
                cursor?(x2, y2)
                post(.leftMouseUp, b)
                ripple?(x2, y2)
                return JObj(["ok": true, "rung": 4, "action": "drag"])
            }
        case "hid.scroll":
            // No point given ("scroll down"): the middle of the front window. Scrolling only moves a viewport, so any app is fine.
            guard let pt = p.double("x").flatMap({ x in p.double("y").map { CGPoint(x: x, y: $0) } }) ?? Self.frontWindowCenter() else {
                throw RPCError.failed("no window to scroll")
            }
            _ = try ownerOfWindow(at: pt)                      // nothing of a denied app is even scrolled
            let dy = Int32(max(-2000, min(2000, p.int("dy") ?? 0))), dx = Int32(max(-2000, min(2000, p.int("dx") ?? 0)))
            let gen = gate.generation
            return try await submit { [self] in
                let back = CGEvent(source: nil)?.location
                post(.mouseMoved, pt)
                usleep(25_000)                                        // let macOS route wheel events to the window under pt
                for (stepY, stepX) in Self.wheelSteps(dy: dy, dx: dx) {   // several small wheel events: apps ignore or clamp one huge one
                    if !stillOurs(gen) { throw RPCError.takenOver() }     // and leave the pointer in the person's hand
                    takeover.syntheticInput()
                    emit(CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 2, wheel1: stepY, wheel2: stepX, wheel3: 0))
                    usleep(10_000)
                }
                if let back { post(.mouseMoved, back) }               // leave the pointer where the user had it
                return JObj(["ok": true, "rung": 4, "action": "scroll"])
            }
        case "hid.type":
            guard let text = p.string("text") else { throw RPCError.invalid("text required") }
            if text.count > 4000 { throw RPCError.invalid("text too long") }
            try checkTyping()
            let enter = p.bool("press_enter") ?? false
            let gen = gate.generation
            return try await submit { [self] in
                let units = Array(text.utf16)
                var i = 0
                while i < units.count {
                    if !stillOurs(gen) { throw RPCError.takenOver() }
                    let slice = Array(units[i..<min(i + 16, units.count)]); i += 16
                    for down in [true, false] {
                        let e = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: down)
                        e?.keyboardSetUnicodeString(stringLength: slice.count, unicodeString: slice)
                        emit(e)
                    }
                    usleep(4_000)
                }
                if enter {
                    if !stillOurs(gen) { throw RPCError.takenOver() }     // never send what was only half meant
                    for down in [true, false] { emit(CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: down)) }
                }
                return JObj(["ok": true, "rung": 4, "action": "type", "chars": text.count])
            }
        case "hid.hotkey":
            guard let spec = p.string("keys"), let hk = Self.parseHotkey(spec) else { throw RPCError.invalid("unrecognised keys '\(p.string("keys") ?? "")'") }
            try checkTyping()
            return try await submit { [self] in
                for down in [true, false] {
                    let e = CGEvent(keyboardEventSource: nil, virtualKey: CGKeyCode(hk.code), keyDown: down)
                    e?.flags = hk.flags
                    emit(e)
                }
                return JObj(["ok": true, "rung": 4, "action": "hotkey", "keys": spec])
            }
        default:
            throw RPCError(code: -32601, message: "method not found: \(method)")
        }
    }
}
