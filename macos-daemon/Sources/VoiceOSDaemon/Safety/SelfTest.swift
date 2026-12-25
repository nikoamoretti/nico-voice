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
        results += await clickPointChecks()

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
        await scriptHostChecks { check($0, $1, $2) }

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

        // Their engine, rendering to nowhere: no device is opened and nothing sounds.
        let engines = Locked<[AVAudioEngine]>([])
        let beeper = EarconPlayer(rest: 1, prepare: { e, _ in
            try e.enableManualRenderingMode(.offline, format: AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 1)!, maximumFrameCount: 512)
            engines.with { $0.append(e) }
        })
        let asleep = !beeper.awake
        beeper.play(.exec)                                    // 0.12 s long, so let go at 1.12 s
        let woke = beeper.awake
        try? await Task.sleep(nanoseconds: 600_000_000)
        beeper.play(.ack); beeper.play(.exec)                 // and now at 1.72 s
        try? await Task.sleep(nanoseconds: 700_000_000)
        let kept = beeper.awake && engines.value.count == 1
        beeper.stopAll()
        for _ in 0..<30 where beeper.awake { try? await Task.sleep(nanoseconds: 100_000_000) }
        let rested = !beeper.awake
        beeper.play(.confirm)
        let wokeAgain = beeper.awake && engines.value.count == 2
        engines.value.last?.stop()                            // what macOS does when the output device changes
        beeper.play(.confirm)
        check("the earcon engine rests after a beep, wakes for the next, and is replaced if macOS stopped it",
              asleep && woke && kept && rested && wokeAgain && beeper.awake && engines.value.count == 3)
        beeper.stopAll()

        // While a microphone is open the one engine stays; afterwards it is let go without another beep.
        let talking = Locked<Bool>(true), made = Locked<Int>(0)
        let held = EarconPlayer(rest: 0.2, mayRest: { !talking.value }, prepare: { e, _ in
            try e.enableManualRenderingMode(.offline, format: AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 1)!, maximumFrameCount: 512)
            made.with { $0 += 1 }
        })
        held.play(.ack)
        try? await Task.sleep(nanoseconds: 1_000_000_000)     // five rests long
        let stayed = held.awake
        held.play(.exec)
        try? await Task.sleep(nanoseconds: 1_000_000_000)
        let one = held.awake && made.value == 1
        held.beginMicSetup()
        held.beginMicSetup()
        talking.with { $0 = false }
        held.endMicSetup()
        try? await Task.sleep(nanoseconds: 600_000_000)
        check("engine cannot rest during overlapping microphone starts", held.awake)
        held.endMicSetup()
        for _ in 0..<20 where held.awake { try? await Task.sleep(nanoseconds: 100_000_000) }
        check("the earcon engine stays through a conversation and rests after it, with no beep needed", stayed && one && !held.awake,
              "stayed=\(stayed) one engine=\(one) let go=\(!held.awake)")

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
        hudChecks(check)
        phase2Checks(check)
        await worldChecks(check)

        // 6. Child registry: SIGTERM -> SIGKILL reaches orchestrator descendants.
        let reg = ChildRegistry()
        let sh = Process()
        sh.executableURL = URL(fileURLWithPath: "/bin/sh")
        sh.arguments = ["-c", "sleep 60 & sleep 60 & wait"]
        do {
            try sh.run()
            try await Task.sleep(nanoseconds: 300_000_000)
            reg.setOrchestrator(sh.processIdentifier, of: reg, isOpen: { true })  // children of the "orchestrator" must die, sh itself is spared
            let kids = ChildRegistry.descendants(of: sh.processIdentifier)
            let killed = reg.killAll(grace: 0.2)
            try await Task.sleep(nanoseconds: 600_000_000)
            let alive = kids.filter { kill($0, 0) == 0 }
            check("kill switch reaches descendants", kids.count >= 2 && Set(killed).isSuperset(of: Set(kids)) && alive.isEmpty,
                  "kids=\(kids.count) alive=\(alive.count)")
            sh.terminate()
        } catch { check("kill switch reaches descendants", false, "\(error)") }

        await severalOrchestrators(check)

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
    /// The Accessibility tree is walked when somebody asks for it, not for every notification. A pretend walk counts them.
    @MainActor static func worldChecks(_ check: (String, Bool, String) -> Void) async {
        let walks = Locked<Int>(0), said = Locked<Int>(0)
        let world = WorldStateDaemon(ax: AXTreeBridge(), build: { _ in
            walks.with { $0 += 1 }
            return ([], true)
        })
        world.onChange = { _ in said.with { $0 += 1 } }
        world.state.with { $0.pid = 999_999 }               // no such process: nothing real is asked
        func quiet() async { try? await Task.sleep(nanoseconds: 200_000_000) }

        for _ in 0..<5 { world.axNotification("AXTitleChanged"); await quiet() }
        check("world: notifications walk no tree", walks.value == 0, "walks=\(walks.value)")
        check("world: they still say world.changed", said.value == 5, "events=\(said.value)")
        _ = world.snapshot(includeTree: false, paused: false)
        check("world: a snapshot without the tree never walks, and counts no old tree",
              walks.value == 0 && world.snapshot(includeTree: false, paused: false).d["tree_count"] == nil, "walks=\(walks.value)")

        await withTaskGroup(of: Void.self) { g in for _ in 0..<5 { g.addTask { await world.readTree() } } }
        check("world: five readers at once, one walk", walks.value == 1, "walks=\(walks.value)")
        await world.readTree()
        check("world: nothing changed, nothing walked", walks.value == 1, "walks=\(walks.value)")
        await quiet(); await quiet()
        await world.readTree()
        check("world: silence proves nothing, an old tree is walked again", walks.value == 2, "walks=\(walks.value)")
        world.axNotification("AXTitleChanged")
        await world.readTree()
        await quiet()
        await world.readTree()
        check("world: read while the app settles, then read again after", walks.value == 4, "walks=\(walks.value)")

        await worldRaces(check)
        await worldGate(check)
        await worldPrime(check)
    }
}

extension SelfTest {
    /// Another app comes to the front while one is being read, and a walk that fails.
    @MainActor static func worldRaces(_ check: (String, Bool, String) -> Void) async {
        let walks = Locked<[pid_t]>([]), front = Locked<Locked<WorldState>?>(nil), fails = Locked<Bool>(false)
        let world = WorldStateDaemon(ax: AXTreeBridge(), build: { pid in
            walks.with { $0.append(pid) }
            if walks.value.count == 3 { front.value?.with { $0.changes += 1 } }
            if walks.value.count == 1 { front.value?.with { $0.pid = 999_998 } }
            if fails.value { usleep(100_000); return ([], false) }   // a hung app takes a while to say nothing
            return ([AXNode(id: "e1", role: "AXButton", label: "for \(pid)", value: nil, enabled: true, focused: false, frame: [0, 0, 9, 9])], true)
        })
        front.with { $0 = world.state }
        world.state.with { $0.pid = 999_999 }
        func labels() -> [String] { (world.snapshot(includeTree: true, paused: false).d["tree"] as? [[String: Any]] ?? []).compactMap { $0["label"] as? String } }

        await world.readTree()
        check("world: an app that came forward mid-walk is walked instead", walks.value == [999_999, 999_998] && labels() == ["for 999998"], "\(walks.value)")
        world.touched()
        check("world: never expose a tree invalidated just before snapshot",
              labels().isEmpty && world.snapshot(includeTree: true, paused: false).d["tree_complete"] as? Bool == false, "")
        world.state.with { $0.pid = 999_997 }
        check("world: another app's controls are never handed out", labels().isEmpty, "")

        await world.readTree()
        check("world: retry a walk invalidated while reading the same app",
              walks.value.count == 4 && labels() == ["for 999997"], "walks=\(walks.value.count)")
        fails.with { $0 = true }; walks.with { $0 = [] }
        world.state.with { $0.pid = 999_996 }
        await withTaskGroup(of: Void.self) { g in for _ in 0..<5 { g.addTask { await world.readTree() } } }
        check("world: readers waiting on a failed walk do not walk one each", walks.value.count <= 2, "walks=\(walks.value.count)")
        walks.with { $0 = [] }
        await world.readTree()
        check("world: a failed walk is tried again", walks.value.count == 1, "walks=\(walks.value.count)")
    }
}

extension SelfTest {
    /// What the gate is told: a caller about to act never gets a tree older than the last change, and whoever hears
    /// `world.changed` can tell that the tree is not yet the new one.
    @MainActor static func worldGate(_ check: (String, Bool, String) -> Void) async {
        let walks = Locked<Int>(0), slow = Locked<Bool>(false), heard = Locked<[Bool]>([])
        let world = WorldStateDaemon(ax: AXTreeBridge(), build: { _ in
            let n = walks.with { $0 += 1; return $0 }
            if slow.value { usleep(100_000) }
            return ([AXNode(id: "e1", role: "AXButton", label: "walk \(n)", value: nil, enabled: true, focused: false, frame: [0, 0, 9, 9])], true)
        })
        let state = world.state
        world.onChange = { _ in heard.with { $0.append(state.value.stale) } }
        state.with { $0.pid = 999_999 }
        func quiet() async { try? await Task.sleep(nanoseconds: 200_000_000) }

        await world.readTree()
        world.axNotification("AXValueChanged")
        await world.readTree()
        check("world: a change just after a walk is walked again for a fresh reader", walks.value == 2, "walks=\(walks.value)")
        await quiet()
        check("world: world.changed is said with the tree marked out of date", heard.value == [true], "\(heard.value)")

        walks.with { $0 = 0 }; slow.with { $0 = true }
        world.axNotification("AXValueChanged"); await quiet()
        async let first: Void = world.readTree()
        for _ in 0..<100 where walks.value == 0 { try? await Task.sleep(nanoseconds: 2_000_000) }
        // One change during a walk. touched() avoids scheduling a second invalidation
        // while the fresh read runs. The notification and its delayed mark are tested above.
        world.touched()
        await world.readTree()
        await first
        let latest = world.current()
        check("world: a fresh reader does not take a walk begun before a change",
              walks.value == 2 && !latest.stale && latest.tree.first?.label == "walk 2", "walks=\(walks.value)")

        check("ax: a nameless control that has a name now is refused", !ActionExecutor.stillThatControl(expected: "", now: { "Send" })
              && ActionExecutor.stillThatControl(expected: "", now: { "" }) && ActionExecutor.stillThatControl(expected: nil, now: { "Send" })
              && !ActionExecutor.stillThatControl(expected: "Next", now: { "Send" }), "")
    }
}

extension SelfTest {
    /// Chrome turns `AXManualAccessibility` down (only Electron has it) and is still a browser that builds its tree when asked.
    @MainActor static func worldPrime(_ check: (String, Bool, String) -> Void) async {
        let walks = Locked<Int>(0)
        let world = WorldStateDaemon(ax: AXTreeBridge(), build: { _ in
            let n = walks.with { $0 += 1; return $0 }
            let nodes = (1...5).map { AXNode(id: "e\($0)", role: "AXButton", label: "Button \($0)", value: nil,
                                          enabled: true, focused: false, frame: [0, 0, 9, 9]) }
            return (n == 2 ? Array(nodes.prefix(1)) : nodes, true)
        })
        world.looksChromium = { _ in true }                 // this process takes no AXManualAccessibility either
        for _ in 0..<3 {
            world.cameForward(NSRunningApplication.current)
            try? await Task.sleep(nanoseconds: 250_000_000)
        }
        check("world: a Chromium app that refuses the setting is still walked once", walks.value == 1, "walks=\(walks.value)")
        world.state.with { $0.treeTs = nowMs() - 31_000 }
        await world.readTree()
        check("world: first sparse answer after a long pause is retried even when the setting was refused",
              walks.value == 3 && world.current().tree.count == 5, "walks=\(walks.value)")
    }

    /// Rows of separate words drawn in a picture, read by Vision: a click on a word must land inside that word, not in the
    /// middle of the row, which is a neighbouring link.
    static func clickPointChecks() async -> [(String, Bool, String)] {
        var results: [(String, Bool, String)] = []
        func check(_ name: String, _ ok: Bool, _ note: String) { results.append((name, ok, note)) }
        // One row under the other: the row, the words asked for, and where in the row they are (its n-th occurrence).
        let menu = "Guidelines, FAQ, Lists, API", accents = "Réglages, Aperçu, Détails, Clavier", twice = "Reply, Forward, Reply, Archive"
        let slashes = "Guidelines/FAQ/Lists/API", inside = "Capital gains, rapid API, Legal"
        let rows = [menu, accents, twice, slashes, inside, "Create account"]
        let asked: [(what: String, row: String, query: String, on: String)] = [
            ("first word", menu, "Guidelines", "Guidelines"), ("middle word", menu, "Lists", "Lists"), ("last word", menu, "API", "API"),
            ("several words", menu, "Lists API", "Lists, API"), ("another case", menu, "guidelines", "Guidelines"),
            ("accents", accents, "aperçu", "Aperçu"), ("accents, last word", accents, "clavier", "Clavier"),
            ("a word that is there twice", twice, "Reply", "Reply"),
            ("words with no space between", slashes, "Guidelines", "Guidelines"), ("the last of them", slashes, "API", "API"),
            ("a word that is also inside another", inside, "API", "API"),
        ]
        let size = CGSize(width: 700, height: 60 * rows.count + 40)
        guard let ctx = CGContext(data: nil, width: Int(size.width), height: Int(size.height), bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue) else {
            return [("click point: picture", false, "no bitmap")]
        }
        ctx.setFillColor(CGColor(gray: 1, alpha: 1))
        ctx.fill(CGRect(origin: .zero, size: size))
        func draw(_ s: String) -> CTLine { CTLineCreateWithAttributedString(NSAttributedString(string: s, attributes: [.font: NSFont.systemFont(ofSize: 16)])) }
        for (i, row) in rows.enumerated() {
            ctx.textPosition = CGPoint(x: 40, y: size.height - CGFloat(60 * i + 40))
            CTLineDraw(draw(row), ctx)
        }
        guard let image = ctx.makeImage(), let lines = try? await LocalOCR.recognize(image, crop: nil),
              let part = try? await LocalOCR.recognize(image, crop: CGRect(x: 16, y: 10, width: 600, height: 60)) else {
            return [("click point: picture", false, "not read")]
        }
        // The window is drawn at half the picture's size and stands at 100, 50, so the way back to the screen is tested too.
        let window = CGRect(x: 100, y: 50, width: size.width / 2, height: size.height / 2)
        func point(_ query: String, _ lines: [OCRLine], row i: Int) -> CGPoint? {
            LocalOCR.matchText(query, in: lines, windowFrame: window, imageSize: size)
                .map { CGPoint(x: ($0.x - 100) * 2, y: ($0.y - 50) * 2) }.first { abs($0.y - CGFloat(60 * i + 35)) < 12 }
        }
        func lands(_ what: String, _ lines: [OCRLine], _ row: String, _ query: String, on word: String) {
            let i = rows.firstIndex(of: row)!, r = (row as NSString).range(of: word, options: .backwards), first = (row as NSString).range(of: word)
            let at = row == inside ? r : first, line = draw(row)
            let from = 40 + CTLineGetOffsetForStringIndex(line, at.location, nil), to = 40 + CTLineGetOffsetForStringIndex(line, at.location + at.length, nil)
            let p = point(query, lines, row: i)
            check("click point: \(what)", p.map { $0.x > from && $0.x < to } ?? false,
                  "“\(query)” in “\(row)”: \(p.map { "x=\(Int($0.x))" } ?? "not found"), the word is \(Int(from))-\(Int(to))")
        }
        for a in asked { lands(a.what, lines, a.row, a.query, on: a.on) }
        lands("a part of the picture read again", part, menu, "API", on: "API")
        lands("a whole line", lines, "Create account", "create account", on: "Create account")

        // The rules on made-up lines: ten pixels a letter, and a reader that knows the place of every letter, of nothing, or of nothing real.
        enum Reader { case letters, silent, empty }
        func line(_ t: String, y: Double = 100, _ reader: Reader = .letters) -> OCRLine {
            OCRLine(text: t, rect: [0, y, Double(t.count) * 10, 20], part: { r in
                switch reader {
                case .letters: [Double(t.distance(from: t.startIndex, to: r.lowerBound)) * 10, y, Double(t.distance(from: r.lowerBound, to: r.upperBound)) * 10, 20]
                case .silent: nil
                case .empty: [0, 0, 0, 0]
                }
            })
        }
        func find(_ query: String, _ lines: [OCRLine]) -> LocalOCR.Match? {
            LocalOCR.matchText(query, in: lines, windowFrame: CGRect(x: 0, y: 0, width: 800, height: 600), imageSize: CGSize(width: 800, height: 600)).first
        }
        func at(_ query: String, _ lines: OCRLine..., x: Double, y: Double = 110, score: Int, text: String) -> Bool {
            find(query, lines).map { abs($0.x - x) < 0.01 && $0.y == y && $0.score == score && $0.text == text } ?? false
        }
        check("click point: the text and the score stay the whole line's", at("API", line(menu), x: 255, score: 779, text: menu)
              && at("create account", line("Create account"), x: 70, score: 1000, text: "Create account"), "")
        check("click point: no box, or an empty one: the middle of the line", at("API", line(menu, .silent), x: 135, score: 779, text: menu)
              && at("API", line(menu, .empty), x: 135, score: 779, text: menu), "")
        check("click point: inside a longer word when it is nowhere on its own", at("list", line(menu), x: 195, score: 780, text: menu), "")
        let partial = "Unfollow Followers Message"
        check("click point: a partial word prefers a word that starts with it",
              at("follow", line(partial), x: 135, score: 780, text: partial), "")
        check("click point: words that are not together: the longest stretch of them",
              at("create account now", line("Sign in or Create an account"), x: 245, score: 350, text: "Sign in or Create an account"), "")
        let joined = OCRLine(text: "EN/FR/DE", rect: [0, 100, 90, 20], part: { r in
            // Mimic Vision's harmless last-digit drift between a word and its joined token.
            [0, 100, 90 + Double(r.upperBound.utf16Offset(in: "EN/FR/DE") - r.lowerBound.utf16Offset(in: "EN/FR/DE")) * 0.01, 20]
        })
        let joinedMatch = find("DE", [joined])
        check("click point: joined separators tolerate Vision box drift",
              joinedMatch.map { $0.x > 55 && $0.x < 80 } ?? false, "")
        let wild = OCRLine(text: "File link", rect: [100, 100, 80, 20], part: { _ in [500, 500, 40, 20] })
        check("click point: a wild word box falls back inside its line",
              at("file", wild, x: 140, y: 110, score: 795, text: "File link"), "")
        let upper = "Something else", lower = "guidelines or the FAQ"
        check("click point: a pair of lines with the words only in the lower one",
              at("guidelines FAQ", line(upper, y: 100), line(lower, y: 124), x: 50, y: 134, score: 650, text: upper + " " + lower), "")
        return results
    }
}
