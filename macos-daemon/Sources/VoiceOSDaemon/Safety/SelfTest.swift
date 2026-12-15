import Foundation
import AppKit

/// `voiceos-daemon --selftest`: exercises the pure/host-side logic without needing any TCC permission.
enum SelfTest {
    /// Straight scalar XXH64 used as an oracle for the SIMD implementation.
    static func referenceXXH64(_ d: [UInt8], seed: UInt64) -> UInt64 {
        let p1: UInt64 = 0x9E3779B185EBCA87, p2: UInt64 = 0xC2B2AE3D27D4EB4F, p3: UInt64 = 0x165667B19E3779F9
        let p4: UInt64 = 0x85EBCA77C2B2AE63, p5: UInt64 = 0x27D4EB2F165667C5
        func rotl(_ x: UInt64, _ r: UInt64) -> UInt64 { (x << r) | (x >> (64 - r)) }
        func rd64(_ i: Int) -> UInt64 { (0..<8).reduce(0) { $0 | UInt64(d[i + $1]) << UInt64(8 * $1) } }
        func rd32(_ i: Int) -> UInt64 { (0..<4).reduce(0) { $0 | UInt64(d[i + $1]) << UInt64(8 * $1) } }
        func round(_ a: UInt64, _ v: UInt64) -> UInt64 { rotl(a &+ v &* p2, 31) &* p1 }
        func merge(_ a: UInt64, _ v: UInt64) -> UInt64 { (a ^ round(0, v)) &* p1 &+ p4 }
        var i = 0, h: UInt64
        if d.count >= 32 {
            var v1 = seed &+ p1 &+ p2, v2 = seed &+ p2, v3 = seed, v4 = seed &- p1
            while i + 32 <= d.count {
                v1 = round(v1, rd64(i)); v2 = round(v2, rd64(i + 8)); v3 = round(v3, rd64(i + 16)); v4 = round(v4, rd64(i + 24)); i += 32
            }
            h = rotl(v1, 1) &+ rotl(v2, 7) &+ rotl(v3, 12) &+ rotl(v4, 18)
            h = merge(h, v1); h = merge(h, v2); h = merge(h, v3); h = merge(h, v4)
        } else { h = seed &+ p5 }
        h = h &+ UInt64(d.count)
        while i + 8 <= d.count { h ^= round(0, rd64(i)); h = rotl(h, 27) &* p1 &+ p4; i += 8 }
        if i + 4 <= d.count { h ^= rd32(i) &* p1; h = rotl(h, 23) &* p2 &+ p3; i += 4 }
        while i < d.count { h ^= UInt64(d[i]) &* p5; h = rotl(h, 11) &* p1; i += 1 }
        h ^= h >> 33; h = h &* p2; h ^= h >> 29; h = h &* p3; h ^= h >> 32
        return h
    }

    @MainActor
    static func run() async -> Bool {
        var results: [(String, Bool, String)] = []
        func check(_ name: String, _ ok: Bool, _ note: String = "") { results.append((name, ok, note)) }

        // 1. xxHash64: published vectors + SIMD vs scalar oracle across lengths that hit every tail path.
        let empty = [UInt8]()
        let h0 = empty.withUnsafeBytes { XXH64.hash($0.baseAddress ?? UnsafeRawPointer(bitPattern: 1)!, 0) }
        check("xxh64 empty vector", h0 == 0xEF46DB3751D8E999, String(h0, radix: 16))
        let abc = Array("abc".utf8)
        let h1 = abc.withUnsafeBytes { XXH64.hash($0.baseAddress!, 3) }
        check("xxh64 'abc' vector", h1 == 0x44BC2CF5AD770999, String(h1, radix: 16))
        var mismatch = 0
        var rng = SystemRandomNumberGenerator()
        for n in [1, 3, 4, 7, 8, 15, 31, 32, 33, 63, 64, 100, 255, 1024, 4099] {
            let d = (0..<n).map { _ in UInt8.random(in: 0...255, using: &rng) }
            let a = d.withUnsafeBytes { XXH64.hash($0.baseAddress!, n, seed: 7) }
            if a != referenceXXH64(d, seed: 7) { mismatch += 1 }
        }
        check("xxh64 SIMD == scalar reference", mismatch == 0, "mismatches=\(mismatch)")

        // 2. macOS 15 RecognizeTextRequest on a synthetic image (no Screen Recording needed).
        let size = NSSize(width: 900, height: 200)
        let img = NSImage(size: size)
        img.lockFocus()
        NSColor.white.setFill(); NSRect(origin: .zero, size: size).fill()
        ("VOICE OS READY" as NSString).draw(at: NSPoint(x: 30, y: 60), withAttributes: [
            .font: NSFont.systemFont(ofSize: 80, weight: .bold), .foregroundColor: NSColor.black])
        img.unlockFocus()
        if let cg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) {
            do {
                let lines = try await LocalOCR.recognize(cg, crop: nil)
                let text = lines.map(\.text).joined(separator: " ").uppercased()
                check("RecognizeTextRequest reads synthetic text", text.contains("VOICE"), text)
                if let th = LocalOCR.tileHashes(cg) { check("tile hashes", th.hashes.count == th.cols * th.rows && th.hashes.count > 0, "\(th.cols)x\(th.rows)") }
            } catch { check("RecognizeTextRequest reads synthetic text", false, "\(error)") }
        } else { check("synthetic image", false, "cgImage nil") }

        // 3. Kill switch double-tap window logic (no event tap needed).
        let ks = KillSwitch(windowMs: 300)
        check("double escape within 300 ms", !ks.registerEscape(at: 10.0) && ks.registerEscape(at: 10.2))
        check("slow escapes do not trigger", !ks.registerEscape(at: 20.0) && !ks.registerEscape(at: 20.5))

        // 3b. Push-to-talk edge detection, hotkey parsing and dirty-tile counting (pure logic; no event tap, no input).
        let ptt = PTTHotkey()
        check("PTT press edge on right option", ptt.edge(keycode: 61, flags: .maskAlternate) == true)
        check("PTT repeat is not an edge", ptt.edge(keycode: 61, flags: .maskAlternate) == nil)
        check("PTT release edge", ptt.edge(keycode: 61, flags: CGEventFlags()) == false)
        check("PTT ignores other modifier keys", ptt.edge(keycode: 56, flags: .maskShift) == nil)
        check("PTT key names", ptt.setKey(name: "right_command") && ptt.keyName == "right_command" && !ptt.setKey(name: "banana"))
        let hk = ActionExecutor.parseHotkey("cmd+shift+4")
        check("hotkey parse cmd+shift+4", hk != nil && hk!.flags.contains(.maskCommand) && hk!.flags.contains(.maskShift))
        check("hotkey parse rejects unknown key", ActionExecutor.parseHotkey("cmd+nonsensekey") == nil)
        check("dirty tiles count", ScreenCapture.dirtyTiles([1, 2, 3, 4], [1, 9, 3, 8]) == 2 && ScreenCapture.dirtyTiles([1], [1]) == 0
              && ScreenCapture.dirtyTiles([1, 2], [1, 2, 3]) == 3)

        let quiet = [Float](repeating: 0.001, count: 4800), word = [Float](repeating: 0.5, count: 8000)
        check("short clips lose their leading quiet", LocalSpeechEngine.trimLead(quiet + word).count == 8640 && LocalSpeechEngine.trimLead(word).count == 8000)
        check("app launcher finds Safari by name", AppLauncher.bundleURL(for: "safari") != nil && AppLauncher.bundleURL(for: "No Such App") == nil)
        check("app launcher only opens http(s)", AppLauncher.webURL("https://github.com") != nil && AppLauncher.webURL("file:///etc/passwd") == nil
              && AppLauncher.webURL("javascript:alert(1)") == nil)

        // 4. Earcons are synthesized, bounded, and non-empty.
        let player = EarconPlayer()
        var earOK = true
        for e in Earcon.allCases {
            guard let b = player.buffer(for: e), b.frameLength > 1000 else { earOK = false; continue }
            let p = b.floatChannelData![0]
            var peak: Float = 0
            for i in 0..<Int(b.frameLength) { peak = max(peak, abs(p[i])) }
            if peak < 0.05 || peak > 0.99 { earOK = false }
        }
        check("5 procedural earcons", earOK)

        // 5. Permissions parser against the real config.
        let perms = Permissions.load(from: permissionsPath())
        check("permissions parsed", !perms.allowedApps.isEmpty && !perms.deniedPaths.isEmpty, "apps=\(perms.allowedApps.count)")
        check("~/.ssh denied", perms.isPathDenied("~/.ssh/id_ed25519") && perms.isPathDenied(NSHomeDirectory() + "/.aws/credentials"))
        check("workspace not denied", !perms.isPathDenied("~/Documents/notes.txt"))
        check("skylight flag defaults off", perms.privateSkylight == false)
        check("kill window from config", perms.killDoubleTapMs == 300, "\(perms.killDoubleTapMs)")

        // 5b. Interactive mode: any app but the password stores; strict mode: the allowlist, and the stores are still refused.
        let stores = ["Passwords", "Keychain Access", "1Password", "1Password 7 - Password Manager", "Bitwarden", "Dashlane",
                      "LastPass", "KeePassXC", "System Information", "SecurityAgent", "passwords.app", "com.apple.Passwords",
                      "com.apple.keychainaccess", "com.1password.1password", "/System/Applications/Passwords.app"]
        check("policy mode parsed", perms.interactive)
        check("interactive allows ordinary apps", ["Claude", "Arc", "Notion", "Discord", "Antigravity", "Google Chrome", "Terminal"]
              .allSatisfy { perms.isAppAllowed($0) })
        check("password stores refused (interactive)", stores.allSatisfy { !perms.isAppAllowed($0) && perms.isAppDenied($0) })
        var strict = perms
        strict.scalars["policy_mode"] = "strict"
        check("strict mode keeps the allowlist", !strict.isAppAllowed("Claude") && strict.isAppAllowed("Google Chrome")
              && stores.allSatisfy { !strict.isAppAllowed($0) })
        var unnamed = perms
        unnamed.lists["denied_apps"] = []
        check("interactive without denied_apps is strict", !unnamed.interactive && !unnamed.isAppAllowed("Claude"))
        check("denied paths ignore case", perms.isPathDenied("~/.SSH/id_ed25519") && perms.mentionsDeniedPath("cat ~/.Aws/x") != nil
              && perms.mentionsDeniedPath("$HOME/.ssh/id") != nil)
        for (what, js) in [("by bundle id", "Application('com.apple.Passwords').activate()"),
                           ("through System Events", "Application('System Events').processes['1Password'].windows()"),
                           ("by path", "Application('/System/Applications/Passwords.app').activate()")] {
            check("jxa cannot reach a password store \(what)", perms.deniedAppMentioned(js) != nil)
        }
        check("jxa for an ordinary app is not refused", perms.deniedAppMentioned("Application('Arc').windows[0].name()") == nil)
        check("jxa disguised names are refused", perms.deniedAppMentioned(#"Application('Passw\u006frds')"#) != nil
              && perms.deniedAppMentioned("se.processes[`1Password`]") != nil)
        check("a note about passwords is not the app", perms.deniedAppMentioned("notes.byName('Bitwarden renewal due')") == nil)
        check("system roots match whole paths only", !perms.isPathDenied("~/projects/src/system/x") && perms.mentionsDeniedPath("src/systems") == nil
              && perms.isPathDenied("/etc/passwd") && perms.mentionsDeniedPath("cat /etc/passwd") != nil)

        // 6. Child registry: SIGTERM -> SIGKILL reaches orchestrator descendants.
        let reg = ChildRegistry()
        let sh = Process()
        sh.executableURL = URL(fileURLWithPath: "/bin/sh")
        sh.arguments = ["-c", "sleep 60 & sleep 60 & wait"]
        do {
            try sh.run()
            try await Task.sleep(nanoseconds: 300_000_000)
            reg.setOrchestrator(sh.processIdentifier)  // children of the "orchestrator" must die, sh itself is spared
            let kids = ChildRegistry.descendants(of: sh.processIdentifier)
            let killed = reg.killAll(grace: 0.2)
            try await Task.sleep(nanoseconds: 600_000_000)
            let alive = kids.filter { kill($0, 0) == 0 }
            check("kill switch reaches descendants", kids.count >= 2 && Set(killed).isSuperset(of: Set(kids)) && alive.isEmpty,
                  "kids=\(kids.count) alive=\(alive.count)")
            sh.terminate()
        } catch { check("kill switch reaches descendants", false, "\(error)") }

        // 7. Abort gate.
        let gate = AbortGate()
        let g0 = gate.generation
        gate.trip()
        check("abort gate pauses and bumps generation", gate.paused && gate.generation == g0 + 1)
        gate.resume()
        check("abort gate resumes", !gate.paused)

        // 8. Battery bypass rule.
        var b = BatteryState(percent: 9, onAC: false, charging: false, hasBattery: true)
        check("battery <10% unplugged bypasses GPU", b.bypassLocalGPU)
        b.onAC = true
        check("battery on AC does not bypass", !b.bypassLocalGPU)
        b = BatteryState(percent: 50, onAC: false, charging: false, hasBattery: true)
        check("battery 50% unplugged does not bypass", !b.bypassLocalGPU)
        _ = BatteryState.read()

        var allOK = true
        for (n, ok, note) in results {
            print("\(ok ? "PASS" : "FAIL")  \(n)\(note.isEmpty ? "" : "  [\(note)]")")
            if !ok { allOK = false }
        }
        print(allOK ? "SELFTEST OK (\(results.count) checks)" : "SELFTEST FAILED")
        return allOK
    }
}
