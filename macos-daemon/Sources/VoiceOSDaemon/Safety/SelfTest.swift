import Foundation
import AppKit
import AVFoundation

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

        auditChecks { check($0, $1, $2) }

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

        let quiet = [Float](repeating: 0.001, count: 4800), word = [Float](repeating: 0.5, count: 8000)
        check("short clips lose their leading quiet", LocalSpeechEngine.trimLead(quiet + word).count == 8640 && LocalSpeechEngine.trimLead(word).count == 8000)
        check("app launcher finds Safari by name", AppLauncher.bundleURL(for: "safari") != nil && AppLauncher.bundleURL(for: "No Such App") == nil)
        check("app launcher only opens http(s)", AppLauncher.webURL("https://github.com") != nil && AppLauncher.webURL("file:///etc/passwd") == nil
              && AppLauncher.webURL("javascript:alert(1)") == nil)
        check("app launcher filters Trash and nested helper apps",
              AppLauncher.isUsableAppPath("/Applications/Demo.app")
              && !AppLauncher.isUsableAppPath("/Users/x/.Trash/Demo.app")
              && !AppLauncher.isUsableAppPath("/Applications/Chrome.app/Contents/Helpers/Helper.app")
              && !AppLauncher.isUsableAppPath("/Users/x/DerivedData/Build/Demo.app"))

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

        overlayChecks(check)
        phase2Checks(check)
        await scriptHostChecks { check($0, $1, $2) }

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

    /// Live audio, mouse takeover, the session toggle and display choice: all pure logic, no mic, tap or capture.
    @MainActor
    static func phase2Checks(_ check: (String, Bool, String) -> Void) {
        // Int16 24 kHz -> Float32 playback buffers.
        let pcm = Data([0x00, 0x00, 0xFF, 0x7F, 0x00, 0x80, 0x00, 0x40, 0x07])     // 0, max, min, half, one stray byte
        let f = LiveAudioIO.floats(fromInt16LE: pcm)
        check("pcm int16 -> float32", f.count == 4 && f[0] == 0 && abs(f[1] - 32767.0 / 32768.0) < 1e-6 && f[2] == -1 && f[3] == 0.5, "\(f)")
        let buf = LiveAudioIO.playbackBuffer(pcm)
        check("24 kHz mono playback buffer", buf?.format.sampleRate == 24000 && buf?.format.channelCount == 1 && buf?.frameLength == 4
              && buf?.floatChannelData?[0][3] == 0.5, "")
        check("empty pcm makes no buffer", LiveAudioIO.playbackBuffer(Data()) == nil && LiveAudioIO.playbackBuffer(Data([1])) == nil, "")

        // Mic path: 48 kHz multichannel (what voice processing hands over) -> 40 ms chunks of 16 kHz mono int16.
        let framer = MicFramer()
        var chunks: [Data] = []
        if let layout = AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_DiscreteInOrder | 3) {
            let fmt = AVAudioFormat(standardFormatWithSampleRate: 48000, channelLayout: layout)
            for n in 0..<20 {                                                       // 20 x 100 ms
                guard let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 4800) else { break }
                b.frameLength = 4800
                for i in 0..<4800 {
                    b.floatChannelData![0][i] = 0.25 * Float(sin(2 * Double.pi * 440 * Double(n * 4800 + i) / 48000))
                    b.floatChannelData![1][i] = 0.9; b.floatChannelData![2][i] = -0.9       // other channels must be ignored
                }
                chunks += framer.feed(b)
            }
        }
        let samples = chunks.flatMap { d in d.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) } }
        let peak = samples.map { abs(Int($0)) }.max() ?? 0
        check("mic chunks are 40 ms (1280 bytes)", !chunks.isEmpty && chunks.allSatisfy { $0.count == 1280 }, "n=\(chunks.count)")
        check("resampler keeps the duration", chunks.count >= 48 && chunks.count <= 50, "n=\(chunks.count) of 50")
        check("only the processed voice channel is sent", peak > 7000 && peak < 9500, "peak=\(peak)")

        // Synthetic event tag and the takeover rule.
        let mine = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: .zero, mouseButton: .left)
        check("untagged event is human", mine.map { !ActionExecutor.isSynthetic($0) } ?? false, "")
        if let mine { ActionExecutor.tag(mine) }
        check("tagged event is ours", ActionExecutor.syntheticEventTag == 0x564F5331 && (mine.map { ActionExecutor.isSynthetic($0) } ?? false), "")

        var t = TakeoverDetector()
        func move(_ x: Double, _ y: Double, synthetic: Bool = false, click: Bool = false, armed: Bool = true) -> String? {
            t.observe(at: CGPoint(x: x, y: y), click: click, synthetic: synthetic, armed: armed)
        }
        check("first position is only an anchor", move(100, 100) == nil, "")
        check("small jitter is not a takeover", move(140, 100) == nil && move(100, 140) == nil && move(190, 100) == nil, "")
        check("more than 90 points is", move(191, 100) == "mouse-move", "")
        check("slow movement adds up", move(200, 200, armed: false) == nil && move(250, 200) == nil && move(295, 200) == "mouse-move", "")
        check("our own moves re-anchor", move(900, 900, synthetic: true) == nil && move(910, 905) == nil, "")
        check("our own clicks never count", move(910, 905, synthetic: true, click: true) == nil, "")
        check("a physical click counts", move(910, 905, click: true) == "mouse-click", "")
        check("nothing counts when disarmed", move(0, 0, armed: false) == nil && move(500, 500, click: true, armed: false) == nil, "")

        var w = ActuationWindow()
        check("idle is not actuating", !w.isActuating(at: 1000), "")
        w.begin()
        check("an action is actuating", w.isActuating(at: 1000), "")
        w.end(); w.syntheticInput(at: 2000)
        check("600 ms tail after synthetic input", w.isActuating(at: 2599) && !w.isActuating(at: 2601), "")
        w.userTookOver(at: 3000)
        check("after a takeover the pointer is the user's", w.userHolds(at: 3000) && w.userHolds(at: 4400) && !w.userHolds(at: 4600) && !w.isActuating(at: 3000), "")
        w.userMoved(at: 4000)
        check("moving on keeps it theirs", w.userHolds(at: 5400) && !w.userHolds(at: 5600), "")

        let shared = Takeover()
        func hand(_ x: Double) -> String? { shared.mouse(at: CGPoint(x: x, y: 0), click: false, synthetic: false, suppressed: true) }
        shared.arm(true)
        check("a question up and nothing moving: the mouse cancels nothing", hand(0) == nil && hand(100) == nil, "")
        shared.begin()
        check("a question up while another task moves things: it does", hand(300) == "mouse-move", "")

        check("confirm needs a hardware Return", KillSwitch.isPhysical(sourcePid: 0, tagged: false) && !KillSwitch.isPhysical(sourcePid: 0, tagged: true)
              && !KillSwitch.isPhysical(sourcePid: 4242, tagged: false), "")

        // Session toggle: double tap, chords, ordinary typing.
        var d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        func tap(_ down: Double, _ up: Double) -> Bool { _ = d.key(down: true, at: down, alone: true); return d.key(down: false, at: up, alone: true) }
        check("double tap toggles", !tap(0, 80) && tap(200, 280), "")
        check("a third tap starts over", !tap(400, 480), "")
        d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        check("slow second tap does not", !tap(1000, 1080) && !tap(1400, 1480), "")
        d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        check("a single tap does nothing", !tap(2000, 2080), "")
        d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        _ = d.key(down: true, at: 3000, alone: true); d.interrupt(); _ = d.key(down: false, at: 3080, alone: true)
        check("chord then tap does not (accents, @, #)", !tap(3150, 3230), "")
        d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        check("tap then chord does not", !tap(4000, 4080) && { _ = d.key(down: true, at: 4150, alone: true); d.interrupt(); return !d.key(down: false, at: 4200, alone: true) }(), "")
        d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        check("typing between taps cancels", !tap(5000, 5080) && { d.interrupt(); return !tap(5150, 5230) }(), "")
        d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        check("tap then hold is talking, not toggling", !tap(6000, 6080) && !tap(6150, 6700), "")
        d = DoubleTap(windowMs: 350, maxHoldMs: 300)
        check("another modifier held cancels", !tap(7000, 7080) && { _ = d.key(down: true, at: 7150, alone: false); return !d.key(down: false, at: 7200, alone: true) }(), "")

        let opt: CGEventFlags = [.maskControl, .maskAlternate]
        check("ctrl-option-space is the chord", PTTHotkey.isToggleChord(keycode: 49, flags: opt, autorepeat: false)
              && !PTTHotkey.isToggleChord(keycode: 49, flags: [.maskAlternate], autorepeat: false)
              && !PTTHotkey.isToggleChord(keycode: 49, flags: [.maskControl, .maskAlternate, .maskCommand], autorepeat: false)
              && !PTTHotkey.isToggleChord(keycode: 49, flags: opt, autorepeat: true)
              && !PTTHotkey.isToggleChord(keycode: 36, flags: opt, autorepeat: false), "")
        let hot = PTTHotkey()
        check("toggle defaults", hot.toggle == .both && hot.holdToTalk && hot.toggleKeyName == "right_option", "")
        check("toggle settings", hot.configure(toggle: "chord", toggleKey: "right_command", holdToTalk: false)
              && hot.toggle == .chord && !hot.holdToTalk && hot.toggleKeyName == "right_command"
              && !hot.configure(toggle: "banana", toggleKey: nil, holdToTalk: nil) && hot.toggle == .chord, "")

        // Which display to look at.
        let two: [(id: UInt32, frame: CGRect)] = [(1, CGRect(x: 0, y: 0, width: 1512, height: 982)), (2, CGRect(x: -1920, y: -100, width: 1920, height: 1080))]
        func pick(_ win: CGPoint?, _ cur: CGPoint?) -> UInt32 { ScreenCapture.chooseDisplay(windowCenter: win, cursor: cur, displays: two, main: 1) }
        check("the focused window picks the display", pick(CGPoint(x: -900, y: 300), CGPoint(x: 100, y: 100)) == 2, "")
        check("else the pointer does", pick(nil, CGPoint(x: -5, y: 0)) == 2 && pick(CGPoint(x: 9000, y: 9000), CGPoint(x: 5, y: 5)) == 1, "")
        check("else the main display", pick(nil, nil) == 1 && pick(nil, CGPoint(x: 9000, y: 0)) == 1, "")

        check("live HUD badge colours", HUDPanel.badgeColor("LIVE") == .systemPurple && HUDPanel.badgeColor("SPEAKING") == .systemBlue
              && HUDPanel.badgeColor("ACTING") == .systemTeal && HUDPanel.badgeColor("CONFIRM") == .systemOrange
              && HUDPanel.badgeColor("STOPPED") == .systemRed && HUDPanel.badgeColor("LOCAL") == .systemGray, "")
        check("live badges get a compact pill", HUDPanel.width(badge: "LIVE", detail: "", style: .info) < HUDPanel.width(badge: "LIVE", detail: "x", style: .info), "")

        // Top-bar menu icon state derivation & eval suppression.
        check("menubar state derivation",
              MenuBarState.derive(paused: false, confirmArmed: false, liveActive: false, hudBadge: "", connected: false) == .disconnected
              && MenuBarState.derive(paused: false, confirmArmed: false, liveActive: false, hudBadge: "", connected: true) == .standby
              && MenuBarState.derive(paused: false, confirmArmed: false, liveActive: true, hudBadge: "LIVE", connected: true) == .listening
              && MenuBarState.derive(paused: false, confirmArmed: false, liveActive: true, hudBadge: "SPEAKING", connected: true) == .speaking
              && MenuBarState.derive(paused: false, confirmArmed: false, liveActive: true, hudBadge: "ACTING", connected: true) == .acting
              && MenuBarState.derive(paused: false, confirmArmed: true, liveActive: true, hudBadge: "LIVE", connected: true) == .confirm
              && MenuBarState.derive(paused: true, confirmArmed: false, liveActive: false, hudBadge: "", connected: true) == .stopped, "")
        check("menubar renders symbols for all states", MenuBarState.allCases.allSatisfy { MenuBarState.symbolImage(for: $0) != nil }, "")
        check("menubar hidden on temp sockets and when disabled",
              !MenuBarItem.shouldShow(socketPath: "/tmp/test.sock", env: [:])
              && !MenuBarItem.shouldShow(socketPath: "/private/tmp/test.sock", env: [:])
              && !MenuBarItem.shouldShow(socketPath: "/Users/x/Library/Application Support/VoiceOS/daemon.sock", env: ["VOICEOS_NO_MENUBAR": "1"])
              && MenuBarItem.shouldShow(socketPath: "/Users/x/Library/Application Support/VoiceOS/daemon.sock", env: [:]), "")

        // OCR text matching (single line & wrapped headline -> logical screen points).
        let sampleLines = [
            OCRLine(text: "The Odyssey and", rect: [100, 200, 200, 30]),
            OCRLine(text: "Taylor Swift's New Era", rect: [102, 236, 220, 30]),
            OCRLine(text: "Opinion: Howard Lutnick on Tariffs", rect: [600, 500, 300, 30]),
        ]
        let wf = CGRect(x: 0, y: 40, width: 1800, height: 1120)
        let isz = CGSize(width: 900, height: 560)
        let m1 = LocalOCR.matchText("Howard Lutnick", in: sampleLines, windowFrame: wf, imageSize: isz)
        let m2 = LocalOCR.matchText("Odyssey Taylor Swift", in: sampleLines, windowFrame: wf, imageSize: isz)
        check("ocr matches headline to exact logical points",
              m1.first?.text.contains("Howard Lutnick") == true && abs((m1.first?.x ?? 0) - 1500) < 1 && abs((m1.first?.y ?? 0) - 1070) < 1, "")
        check("ocr matches wrapped two-line headline",
              m2.first?.text.contains("Odyssey") == true && abs((m2.first?.x ?? 0) - 400) < 1 && abs((m2.first?.y ?? 0) - 470) < 1, "")
    }
}

extension SelfTest {
    /// The overlay's coordinate maths: top-left global CG points -> a per-display panel's bottom-left layer space.
    static func overlayChecks(_ check: (String, Bool, String) -> Void) {
        typealias O = VirtualCursorOverlay
        func near(_ a: CGPoint, _ b: CGPoint) -> Bool { abs(a.x - b.x) < 0.001 && abs(a.y - b.y) < 0.001 }
        func near(_ a: CGRect, _ b: CGRect) -> Bool { near(a.origin, b.origin) && abs(a.width - b.width) < 0.001 && abs(a.height - b.height) < 0.001 }
        let primary = CGRect(x: 0, y: 0, width: 1440, height: 900)            // AppKit frames, primary at the origin
        let right = CGRect(x: 1440, y: -180, width: 1920, height: 1080)        // taller external display to the right, bottoms not aligned
        let left = CGRect(x: -1920, y: 0, width: 1920, height: 1080)           // external display to the left: negative minX
        let ph: CGFloat = 900

        check("overlay: primary point flips to bottom-left",
              near(O.cgPointToLayerPoint(CGPoint(x: 100, y: 50), primaryHeight: ph, panelFrame: primary), CGPoint(x: 100, y: 850))
              && near(O.cgPointToLayerPoint(.zero, primaryHeight: ph, panelFrame: primary), CGPoint(x: 0, y: 900)), "")
        check("overlay: primary rect keeps its size, origin is its bottom-left",
              near(O.cgRectToLayerRect(CGRect(x: 100, y: 100, width: 200, height: 50), primaryHeight: ph, panelFrame: primary),
                   CGRect(x: 100, y: 750, width: 200, height: 50)), "")
        // CG top of the right display is primaryHeight - maxY = 900 - 900 = 0; its CG bottom is 1080.
        check("overlay: point on a display to the right",
              near(O.cgPointToLayerPoint(CGPoint(x: 1440 + 10, y: 20), primaryHeight: ph, panelFrame: right), CGPoint(x: 10, y: 1060))
              && near(O.cgPointToLayerPoint(CGPoint(x: 1440, y: 1080), primaryHeight: ph, panelFrame: right), CGPoint(x: 0, y: 0)), "")
        check("overlay: rect on a display to the right",
              near(O.cgRectToLayerRect(CGRect(x: 1540, y: 980, width: 100, height: 40), primaryHeight: ph, panelFrame: right),
                   CGRect(x: 100, y: 60, width: 100, height: 40)), "")
        // Left display: CG y runs from 900 - 1080 = -180 (top) to 900 (bottom).
        check("overlay: point on a display to the left (negative x)",
              near(O.cgPointToLayerPoint(CGPoint(x: -1920, y: -180), primaryHeight: ph, panelFrame: left), CGPoint(x: 0, y: 1080))
              && near(O.cgPointToLayerPoint(CGPoint(x: -20, y: 880), primaryHeight: ph, panelFrame: left), CGPoint(x: 1900, y: 20)), "")
        check("overlay: rect on a display to the left, reversed corners normalised",
              near(O.cgRectToLayerRect(CGRect(x: -100, y: 0, width: -200, height: -100).standardized, primaryHeight: ph, panelFrame: left),
                   CGRect(x: 1620, y: 900, width: 200, height: 100))
              && near(O.cgRectToLayerRect(CGRect(x: -100, y: 0, width: -200, height: -100), primaryHeight: ph, panelFrame: left),
                      CGRect(x: 1620, y: 900, width: 200, height: 100)), "")
        check("overlay: screen frames back to CG",
              near(O.appKitRectToCG(right, primaryHeight: ph), CGRect(x: 1440, y: 0, width: 1920, height: 1080))
              && near(O.appKitRectToCG(left, primaryHeight: ph), CGRect(x: -1920, y: -180, width: 1920, height: 1080)), "")
        check("overlay: a point becomes a 28 pt ring, a line keeps its length",
              near(O.highlightRect(x1: 500, y1: 400, x2: 501, y2: 400), CGRect(x: 486.5, y: 386, width: 28, height: 28))
              && near(O.highlightRect(x1: 300, y1: 200, x2: 100, y2: 200), CGRect(x: 100, y: 196, width: 200, height: 8))
              && near(O.highlightRect(x1: 300, y1: 260, x2: 100, y2: 200), CGRect(x: 100, y: 200, width: 200, height: 60)), "")
        let disp = CGRect(x: 0, y: 0, width: 1440, height: 900), pill = CGSize(width: 120, height: 22)
        check("overlay: label sits above the box, inside when at the top, never off-screen",
              near(O.labelOrigin(box: CGRect(x: 200, y: 300, width: 100, height: 50), size: pill, display: disp), CGPoint(x: 200, y: 272))
              && near(O.labelOrigin(box: CGRect(x: 200, y: 10, width: 100, height: 50), size: pill, display: disp), CGPoint(x: 200, y: 16))
              && near(O.labelOrigin(box: CGRect(x: 1400, y: 300, width: 30, height: 30), size: pill, display: disp), CGPoint(x: 1316, y: 272))
              && near(O.labelOrigin(box: CGRect(x: -50, y: 300, width: 30, height: 30), size: pill, display: disp), CGPoint(x: 4, y: 272)), "")
        check("overlay: colour presets, teal by default",
              O.color(named: "amber") == O.color(named: "orange") && O.color(named: nil) == O.color(named: "cyan")
              && O.color(named: "teal") == O.color(named: "banana") && O.color(named: "red") != O.color(named: "green"), "")
    }
}

extension SelfTest {
    /// Defects found in the December 2026 audit.
    @MainActor static func auditChecks(_ check: (String, Bool, String) -> Void) {
        func line(_ t: String, _ x: Double, _ y: Double, _ w: Double) -> OCRLine { OCRLine(text: t, rect: [x, y, w, 20]) }
        let page = [line("title", 0, 0, 200), line("long line across", 10, 100, 600), line("footer", 0, 300, 200)]
        let image = CGRect(x: 0, y: 0, width: 800, height: 400)
        let area = LocalOCR.wholeLines(CGRect(x: 64, y: 64, width: 64, height: 64), page, in: image)
        check("ocr: a line that sticks out of the changed area is read again whole", area.minX <= 10 && area.maxX >= 610, "\(area)")
        check("ocr: the area stays inside the picture", LocalOCR.wholeLines(CGRect(x: 768, y: 384, width: 32, height: 16),
              [line("edge", 790, 390, 50)], in: image).maxX == 800, "")
        check("ocr: lines read again keep their place", LocalOCR.splice(page, [line("new line", 10, 100, 500)], replacing: area).map(\.text)
              == ["title", "new line", "footer"], "")
        check("ocr: a new line lands between its neighbours", LocalOCR.splice(page, [line("popup", 10, 200, 90)],
              replacing: CGRect(x: 0, y: 192, width: 128, height: 64)).map(\.text) == ["title", "long line across", "popup", "footer"], "")
        let sums = [(-300, 0), (4, -5), (-1, 7), (2000, -2000)].map { (y, x) -> Bool in
            let s = ActionExecutor.wheelSteps(dy: Int32(y), dx: Int32(x))
            return s.count == 8 && s.reduce(0) { $0 + Int($1.0) } == y && s.reduce(0) { $0 + Int($1.1) } == x
        }
        check("scroll steps add up to what was asked", sums.allSatisfy { $0 }, "\(sums)")
        // 128 x 64: two tiles. A picture whose pixels are all 100, then one pixel of the second tile altered.
        func picture(_ v: UInt8) -> Data { var d = Data(repeating: 100, count: 128 * 64 * 4); d[70 * 4 + 10 * 512] = v; return d }
        let old = ScreenCapture.Shown(hash: "a", tiles: [1, 2], size: CGSize(width: 128, height: 64), displayID: 1, pixels: picture(100), bytesPerRow: 512)
        func moved(_ v: UInt8, _ tiles: [UInt64] = [1, 3], width: Int = 128) -> Int {
            ScreenCapture.movedTiles(old, tiles, picture(v), bytesPerRow: 512, width: width, height: 64)
        }
        check("scaler noise is not a change", moved(107) == 0 && moved(93) == 0, "")
        check("a changed pixel is", moved(120) == 1 && moved(80) == 1, "")
        check("another size is all new", moved(100, [1, 2, 3], width: 192) == 3, "")
        check("the same tiles on another display are another picture", ScreenCapture.frameHash([1, 2], display: 1)
              != ScreenCapture.frameHash([1, 2], display: 2), "")
        func window(_ owner: String, _ x: CGFloat, _ w: CGFloat = 260) -> [String: Any] {
            [kCGWindowOwnerName as String: owner, kCGWindowBounds as String: ["X": x, "Y": 300, "Width": w, "Height": 280] as [String: CGFloat]]
        }
        let asked = [window("Notes", 0, 1200), window("UserNotificationCenter", 700)]
        check("a click cannot answer what macOS asks", ActionExecutor.asker(in: asked, at: CGPoint(x: 800, y: 400)) != nil
              && ActionExecutor.asker(in: asked, at: CGPoint(x: 100, y: 400)) == nil, "")
        check("no key is sent while macOS asks", ActionExecutor.asker(in: asked) != nil && ActionExecutor.asker(in: [window("Notes", 0)]) == nil
              && ActionExecutor.asker(in: [window("UserNotificationCenter", 0, 0)]) == nil, "")
        check("menubar stays away from every temporary socket", !MenuBarItem.shouldShow(socketPath: "/var/folders/x/T/vo/s.sock", env: [:]), "")
    }
}

extension SelfTest {
    /// The warm script host's states and what moves between them. Real `osascript` children running plain JavaScript: no app is
    /// asked anything. A script leaves a mark in its interpreter, so it shows whether it ran and whether the child is the same.
    @MainActor static func scriptHostChecks(_ check: (String, Bool, String) -> Void) async {
        let spawned = Locked<[Process]>([])
        let h = ScriptHost(spawned: { p in spawned.with { $0.append(p) } })
        func run(_ script: String, _ ms: Int = 20_000, on host: ScriptHost? = nil, wanted: @escaping @Sendable () -> Bool = { true }) async -> String {
            do { return try await (host ?? h).run(script, by: .now() + .milliseconds(ms), stillWanted: wanted) ?? "nil" }
            catch { return "threw " + ((error as? RPCError)?.message ?? "\(error)") }
        }
        func nap(_ s: Double) async { try? await Task.sleep(nanoseconds: UInt64(s * 1e9)) }
        func gone() async -> Bool {                            // every child that is not on offer has ended
            for _ in 0..<100 {
                if spawned.value.allSatisfy({ !$0.isRunning || $0.processIdentifier == h.pid }) { return true }
                await nap(0.05)
            }
            return false
        }
        let marks = "String(globalThis.n=(globalThis.n||0)+1)"

        let first = await run(marks), second = await run(marks)
        check("script host: one child answers, call after call", first == "1" && second == "2" && spawned.value.count == 1, "\(first) \(second)")
        async let slow = run("delay(0.8); 'slow'")
        await nap(0.3)
        let busy = await run("'x'")
        let slowed = await slow
        check("script host: a claimed child is left alone", busy == "nil" && slowed == "slow", "\(busy) \(slowed)")
        let unwanted = await run(marks, wanted: { false }), after = await run(marks)
        check("script host: a script no longer wanted is not sent", unwanted == "nil" && after == "3", "\(unwanted) \(after)")

        h.stop(idleToo: false)
        let kept = await run(marks)
        check("script host: a takeover leaves an idle child", kept == "4", kept)
        h.stop(idleToo: true)
        let ended = await gone()
        let fresh = await run(marks)
        check("script host: the kill switch ends an idle child", ended && fresh == "1", "\(ended) \(fresh)")

        let between = await run(marks, wanted: { h.stop(idleToo: false); return true })
        let next = await run(marks)
        check("script host: a stop between the check and the write is an error, never a second route",
              between.hasPrefix("threw osascript exit") && next == "1", "\(between) / \(next)")
        async let long = run("delay(20); 'went on'")
        await nap(0.4)
        h.stop(idleToo: false)
        let stopped = await long
        let dead = await gone()
        check("script host: a stop ends a running script", stopped.hasPrefix("threw osascript exit 15") && dead, stopped)

        let tardy = ScriptHost(command: ScriptHost.osascript + ["delay(1);\n" + ScriptHost.loop], spawned: { p in spawned.with { $0.append(p) } })
        async let early = run("'ran'", on: tardy)
        await nap(0.3)
        tardy.stop(idleToo: false)
        let starting = await early
        check("script host: a stop while it is starting is an error too", starting.hasPrefix("threw osascript exit 15"), starting)

        _ = await run(marks)
        let timedOut = await run("delay(20); 'late'", 400), then = await run(marks)
        check("script host: its own timeout ends it, and the late answer is never given",
              timedOut.hasPrefix("threw osascript exit 15") && then == "1", "\(timedOut) / \(then)")
        var lost: [String] = []
        for i in 0..<40 {                                        // timeouts that fire about when the answer arrives
            _ = await run("delay(0.02); 'a'", 15 + i % 14)
            let v = await run("delay(0.05); 'mine'")
            if v != "mine" { lost.append(v) }
        }
        check("script host: a timeout never ends the next command", lost.isEmpty, lost.prefix(3).joined(separator: ", "))

        _ = await run("globalThis.n = 7")
        let failed = await run("throw new Error('the tabs moved')"), anew = await run(marks)
        check("script host: a failed script says so as osascript would, and the child is not kept",
              failed == "threw osascript exit 1: execution error: Error: Error: the tabs moved (-2700)\n" && anew == "1", "\(failed) / \(anew)")
        if let p = h.pid { kill(p, SIGKILL) }
        await nap(0.3)
        let revived = await run(marks)
        check("script host: a child that died while idle is replaced", revived == "1", revived)
        async let crashing = run("delay(20); 'x'")
        await nap(0.4)
        if let p = h.pid { kill(p, SIGKILL) }
        let crashed = await crashing
        check("script host: a crash mid-script is an error", crashed.hasPrefix("threw osascript exit 9"), crashed)

        let tries = Locked(0)
        let mute = ScriptHost(command: ScriptHost.osascript + ["1"], spawned: { _ in tries.with { $0 += 1 } })
        let a = await run("'a'", on: mute), b = await run("'a'", on: mute)
        check("script host: one that will not start sends nothing, and is not retried at once", a == "nil" && b == "nil" && tries.value == 1,
              "\(a) \(b) \(tries.value)")

        // Children that do not cooperate, stood in for by a shell. Each must be answered in its time and then be gone.
        let ready = #"read l; echo '{"id":1,"out":"ready"}'; "#, deaf = "trap '' TERM; "
        func odd(_ sh: String) -> ScriptHost {
            ScriptHost(command: ["/bin/sh", "-c", sh], spawned: { p in spawned.with { $0.append(p) } })
        }
        func timed(_ script: String, _ ms: Int, _ host: ScriptHost) async -> (String, Double) {
            let t = DispatchTime.now().uptimeNanoseconds
            let v = await run(script, ms, on: host)
            return (v, Double(DispatchTime.now().uptimeNanoseconds - t) / 1e9)
        }
        for (name, sh, script, want, limit) in [
            ("that never says hello gets half the time, and nothing is sent", deaf + "exec sleep 30", "'a'", "nil", 1.3),
            ("that ignores SIGTERM and says nothing is an error on time", deaf + ready + "read l; exec sleep 30", "'a'", "threw osascript exit 15: ", 2.3),
            ("that stops reading is an error on time", deaf + ready + "exec sleep 30", String(repeating: "x", count: 300_000), "threw osascript exit 15: ", 2.3),
            ("that closes its output and lives on is an error at once", deaf + ready + "read l; exec sleep 30 >&-", "'a'", "threw osascript exit 9: ", 1.5),
            ("that leaves its pipe to a child of its own is an error at once", ready + "read l; sleep 3 & exit 3", "'a'", "threw osascript exit 3: ", 1.5),
        ] {
            let (v, s) = await timed(script, 2000, odd(sh))
            let ended = await gone()
            check("script host: a child " + name, v == want && s < limit && ended, "\(v) \(String(format: "%.2f", s)) s \(ended)")
        }
        let stubborn = odd(deaf + ready + "read l; exec sleep 30")
        async let held = timed("'a'", 20_000, stubborn)
        await nap(0.5)
        stubborn.stop(idleToo: false)
        let (cut, took) = await held
        check("script host: a stop ends a child that ignores SIGTERM", cut == "threw osascript exit 9: " && took < 2, "\(cut) \(took)")

        // The process of its own that a call falls back to.
        for (name, sh) in [("ignores SIGTERM and says nothing", deaf + "exec sleep 30"), ("closes its output and lives on", deaf + "exec sleep 30 >&- 2>&-")] {
            let t = DispatchTime.now().uptimeNanoseconds
            let kept = Locked<Process?>(nil)
            let done = try? await Bounded.run(["/bin/sh", "-c", sh], by: .now() + .milliseconds(500)) { p in kept.with { $0 = p } }
            let s = Double(DispatchTime.now().uptimeNanoseconds - t) / 1e9
            await nap(Bounded.grace + 0.3)
            check("own process: one that \(name) is answered on time and killed", done == nil && s < 0.9 && kept.value?.isRunning == false, "\(s)")
        }
        let whole = try? await Bounded.run(["/bin/sh", "-c", "head -c 200000 /dev/zero >&2; head -c 300000 /dev/zero; exit 3"], by: .now() + 5) { _ in }
        check("own process: all it wrote on both pipes, and its status",
              whole?.status == 3 && whole?.out.count == 300_000 && whole?.err.count == 200_000, "")

        h.stop(idleToo: true)
        let all = await gone()
        check("script host: no child is left behind", all, "")
    }
}
