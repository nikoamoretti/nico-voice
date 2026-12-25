import AppKit
import Foundation

// voiceos-daemon: warm world state, actuation, HUD, earcons, OCR and the kill switch behind one owner-only Unix socket.

let args = CommandLine.arguments
if args.contains("--version") { print("voiceos-daemon 1.0"); exit(0) }
if args.contains("--selftest") {
    NSApplication.shared.setActivationPolicy(.prohibited)
    signal(SIGPIPE, SIG_IGN)                                 // as the daemon runs: a write to an ended child is an error
    Task { @MainActor in
        let ok = await SelfTest.run()
        exit(ok ? 0 : 1)
    }
    RunLoop.main.run()
}

if args.contains("--download-models") {
    // Setup step: fetch the Parakeet + Silero Core ML models into FluidAudio's cache (the one time the network is needed).
    let ver = args.drop { $0 != "--download-models" }.dropFirst().first.flatMap { $0.hasPrefix("-") ? nil : $0 } ?? "v3"
    Task {
        do { try await LocalSpeechEngine.prefetch(version: ver); print("models ready (\(ver))"); exit(0) }
        catch { print("download failed: \(error)"); exit(1) }
    }
    RunLoop.main.run()
}

func defaultSocketPath() -> String {
    if let o = ProcessInfo.processInfo.environment["VOICEOS_SOCKET"], !o.isEmpty { return o }
    return NSHomeDirectory() + "/Library/Application Support/VoiceOS/daemon.sock"
}

func permissionsPath() -> String {
    if let o = ProcessInfo.processInfo.environment["VOICEOS_PERMISSIONS"], !o.isEmpty { return o }
    for c in [NSHomeDirectory() + "/voice-os/config/permissions.yaml",
              FileManager.default.currentDirectoryPath + "/config/permissions.yaml"]
    where FileManager.default.fileExists(atPath: c) { return c }
    return NSHomeDirectory() + "/voice-os/config/permissions.yaml"
}

@MainActor
final class Daemon {
    let perms = Permissions.load(from: permissionsPath())
    let gate = AbortGate()
    let children = ChildRegistry()
    let ax = AXTreeBridge()
    let world: WorldStateDaemon
    let hud = HUDPanel()
    let menuBar = MenuBarItem()
    let cursor = VirtualCursorOverlay()
    let earcons: EarconPlayer
    let audio = AudioPipeline()
    let speaker: Speaker
    let ocr = LocalOCR()
    let capture = ScreenCapture()
    let ptt = PTTHotkey()
    let appsWatcher = AppsWatcher()
    var speech: LocalSpeechEngine? { didSet { recogniser.with { [speech] in $0 = speech } } }
    private let recogniser = Locked<LocalSpeechEngine?>(nil)     // the same, for the earcons' own queue
    let executor: ActionExecutor
    let kill: KillSwitch
    let takeover = Takeover()
    let liveAudio = LiveAudioIO()
    /// The connection that started live audio or armed the takeover: if it goes away, so do they.
    /// `liveOwner` is set before the microphone opens, and every stop moves `liveEpoch`, so a start that was
    /// overtaken by an abort, a stop or a disconnect closes what it opened.
    private var liveOwner: UnixSocketServer.Connection?
    private var liveEpoch = 0
    private var takeoverOwner: UnixSocketServer.Connection?
    private var confirmOwner: UnixSocketServer.Connection?
    private var resumeSpeechMic = false
    private var resumePipelineMic = false
    private var listening = false       // the on-device recogniser was asked to hear the room (local-only mode)
    private var voiceReplies = true     // true = spoken + HUD, false = text-only silent HUD
    private var persistPrefs = false    // only persist ~/.voice-os/prefs.json for real user sessions (not temp-socket tests)
    var server: UnixSocketServer!
    private var audioSeq = 0

    init() {
        world = WorldStateDaemon(ax: ax)
        speaker = Speaker(children: children)
        earcons = EarconPlayer(mayRest: { [liveAudio, audio, recogniser] in !liveAudio.isRunning && !audio.isRunning && recogniser.value?.micOpen != true })
        executor = ActionExecutor(ax: ax, perms: perms, gate: gate, children: children, takeover: takeover)
        kill = KillSwitch(windowMs: perms.killDoubleTapMs, takeover: takeover)
    }

    func start() throws {
        let path = defaultSocketPath()
        server = UnixSocketServer(path: path) { [self] method, params, conn in
            try await self.dispatch(method, params, conn)
        }
        let processes = children
        server.onDisconnect = { [self] conn in
            processes.forget(conn)                        // here, not on the main thread: its pid may soon be another program's
            Task { @MainActor in await self.disconnected(conn) }
        }
        try server.start()
        log("listening on \(path) (0600), perms from \(permissionsPath()), AX trusted=\(AXTreeBridge.isTrusted())")

        let srv = server!
        world.onChange = { reason in
            if srv.hasSubscribers("world.changed") { srv.broadcast(topic: "world.changed", params: ["reason": reason]) }
        }
        executor.onCursor = { [self] x, y in Task { @MainActor in self.cursor.move(toX: x, y: y) } }
        executor.onRipple = { [self] x, y in Task { @MainActor in self.cursor.ripple(atX: x, y: y) } }
        let rules = perms
        world.isHidden = { rules.isAppDenied($0) }
        world.start()

        let brake = gate, procs = children
        kill.onTrigger = { [self] why in
            brake.trip(); procs.killAll()                 // at once, even if the main thread is busy running a script
            Task { @MainActor in _ = self.abortAll(reason: why) }
        }
        kill.onConfirmReturn = { [self] in
            Task { @MainActor in
                self.hud.hide()
                self.refreshMenuBar()
                self.server.broadcast(topic: "confirm.return", params: ["ts_ms": nowMs()])
            }
        }
        let gate = self.gate
        let runner = executor
        kill.onUserTakeover = { [self] why in
            gate.bump()                                   // at once, on the tap's thread: whatever is mid-way stops
            runner.cancelScripts()
            Task { @MainActor in
                self.cursor.clear()                      // nothing of ours lingers under the user's hand
                self.hud.update(title: "You have control", style: .info, autoHideAfter: 1.5)
                self.server.broadcast(topic: "user.takeover", params: ["reason": why, "ts_ms": nowMs()])
                log("takeover reason=\(why)")
            }
        }
        let hotkey = ptt
        // Until something listens for the toggle, Control-Option-Space stays the input-source switch it already is.
        kill.onToggleChord = { srv.hasSubscribers("session.toggle") && hotkey.chord(keycode: $0, flags: $1, autorepeat: $2) }
        ptt.onToggle = { [self] in
            Task { @MainActor in self.triggerToggle(source: "hotkey") }
        }
        menuBar.onToggle = { [self] in self.triggerToggle(source: "menubar") }
        menuBar.onReplyMode = { [self] voice in self.setReplyMode(voice, source: "menubar") }
        menuBar.onAbort = { [self] in _ = self.abortAll(reason: "menubar") }
        menuBar.onResume = { [self] in
            self.gate.resume()
            self.hud.hide()
            self.server.broadcast(topic: "system.resumed", params: ["reason": "menubar"])
            self.refreshMenuBar()
        }
        menuBar.onQuit = { [self] in self.quitAll() }
        persistPrefs = MenuBarItem.shouldShow(socketPath: path)
        if persistPrefs {
            voiceReplies = Self.loadVoiceRepliesPref() ?? true
            menuBar.setVoiceReplies(voiceReplies)
            menuBar.install()
            refreshMenuBar()
        }
        if !kill.install() {
            log("kill switch tap not installed yet (needs Accessibility/Input Monitoring); retrying every 3 s")
            Task { @MainActor [self] in
                while !self.kill.install() { try? await Task.sleep(nanoseconds: 3_000_000_000) }
                log("kill switch tap installed")
            }
        }
        ptt.onChange = { [self] down in
            Task { @MainActor in
                if self.gate.paused {                       // after a kill switch, holding the key is a deliberate "carry on"
                    if down { self.gate.resume(); self.server.broadcast(topic: "system.resumed", params: ["reason": "ptt"]) } else { return }
                }
                if down && self.liveOwner != nil { return }   // the microphone is already in the live conversation
                // While a confirmation is on screen the local recogniser keeps listening: "confirm" must be heard on this Mac, not by a model.
                if down && self.kill.confirmArmed { return }
                if !down { try? await Task.sleep(nanoseconds: 250_000_000) }   // the microphone buffer still holds the last syllable
                await self.speech?.setPTT(down)
                if down {
                    self.earcons.play(.ack)
                    self.hud.update(title: "Listening", detail: "release to send", style: .running, autoHideAfter: nil, badge: "LIVE")
                }
            }
        }
        if !ptt.install() {
            Task { @MainActor [self] in
                while !self.ptt.install() { try? await Task.sleep(nanoseconds: 3_000_000_000) }
                log("push-to-talk hotkey installed (\(self.ptt.keyName))")
            }
        }
        appsWatcher.start { [self] in Task { await self.speech?.setVocabulary(extra: []) } }
        hud.update(title: "voice-os ready", detail: "", style: .done, autoHideAfter: 1.2, badge: "LOCAL")
    }

    // MARK: menu bar & lifecycle

    private func refreshMenuBar() {
        let s = MenuBarState.derive(
            paused: gate.paused,
            confirmArmed: kill.confirmArmed,
            liveActive: liveOwner != nil || liveAudio.isRunning,
            hudBadge: hud.badge,
            connected: server?.hasSubscribers("session.toggle") ?? false
        )
        menuBar.update(s)
    }

    private static var prefsPath: String { expandTilde("~/.voice-os/prefs.json") }

    private static func loadVoiceRepliesPref() -> Bool? {
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: prefsPath)),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let val = obj["voice_replies"] as? Bool else { return nil }
        return val
    }

    private static func saveVoiceRepliesPref(_ enabled: Bool) {
        let path = prefsPath
        let dir = (path as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        var obj = (try? Data(contentsOf: URL(fileURLWithPath: path)))
            .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] } ?? [:]
        obj["voice_replies"] = enabled
        if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: URL(fileURLWithPath: path), options: .atomic)
        }
    }

    private func setReplyMode(_ voice: Bool, source: String) {
        voiceReplies = voice
        if persistPrefs { Self.saveVoiceRepliesPref(voice) }
        menuBar.setVoiceReplies(voice)
        if !voice { liveAudio.clearPlayback() }
        let mode = voice ? "voice" : "text"
        if source != "sync", !kill.confirmArmed {              // never over a question: Return would still answer it, unseen
            hud.update(
                title: voice ? "Reply mode: Voice + Text" : "Reply mode: Text only (silent)",
                detail: voice ? "Skydive will speak back aloud." : "Skydive will write replies here without talking.",
                style: .info, autoHideAfter: 2.2, badge: voice ? "LIVE" : "TEXT"
            )
        }
        server?.broadcast(topic: "session.reply_mode", params: ["voice_replies": voice, "mode": mode, "source": source, "ts_ms": nowMs()])
        log("reply mode -> \(mode) (source=\(source))")
    }

    @discardableResult
    private func triggerToggle(source: String) -> Bool {
        guard server.hasSubscribers("session.toggle") else { return false }
        if gate.paused {                     // after a kill switch, the toggle is a deliberate "carry on"
            gate.resume()
            server.broadcast(topic: "system.resumed", params: ["reason": source])
            refreshMenuBar()
        }
        server.broadcast(topic: "session.toggle", params: ["source": source, "ts_ms": nowMs()])
        return true
    }

    private func quitAll() {
        closeLiveAudio()
        speaker.stop()
        earcons.stopAll()
        audio.stop()
        server?.broadcast(topic: "system.quit", params: ["reason": "menubar", "ts_ms": nowMs()])
        let uid = getuid()
        for label in ["ai.voiceos.orchestrator", "ai.voiceos.daemon"] {
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
            p.arguments = ["bootout", "gui/\(uid)/\(label)"]
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
            try? p.run()
        }
        Task { @MainActor in
            try? await Task.sleep(nanoseconds: 250_000_000)
            await Capturing.finish()
            self.executor.cancelScripts(hostToo: true)
            self.server?.stop()
            exit(0)
        }
    }

    // MARK: live audio

    private func startLiveAudio(_ p: JObj, _ conn: UnixSocketServer.Connection) async throws -> JObj {
        earcons.beginMicSetup()
        defer { earcons.endMicSetup() }
        if gate.paused { throw RPCError.paused() }
        liveEpoch += 1
        let epoch = liveEpoch
        liveOwner = conn
        refreshMenuBar()
        if let s = speech, await s.pauseMic() { resumeSpeechMic = true }
        if audio.isRunning { audio.stop(); resumePipelineMic = true }
        let srv = server!, ks = kill
        var ears: LocalSpeechEngine?                    // only a recogniser that is actually running can hear an answer
        if let s = speech, await s.isRunning { ears = s }
        let local = ears
        do {
            let aec = try await liveAudio.start(voiceProcessing: p.bool("aec") ?? true) { chunk in
                // A question is on screen: the answer is heard on this Mac, not by the model. With no recogniser running,
                // the audio must not simply vanish: the conversation hears it and its transcript is checked for the answer.
                if ks.confirmArmed, let local { local.yieldAudio(LiveAudioIO.floats(fromInt16LE: chunk)); return }
                if srv.hasSubscribers("live_audio.mic_chunk") {
                    srv.broadcast(topic: "live_audio.mic_chunk", params: ["pcm_b64": chunk.base64EncodedString(), "rate": 16000])
                }
            }
            if epoch != liveEpoch {
                if liveOwner == nil { liveAudio.stop(); await resumeLocalMics() }   // a newer start keeps its own
                throw RPCError.failed("live audio was stopped while it was starting")
            }
            return JObj(["ok": true, "aec": aec, "mic": AudioPipeline.micStatus()])
        } catch {
            if epoch == liveEpoch { liveOwner = nil }
            if liveOwner == nil { await resumeLocalMics() }          // also when an abort overtook a start that then failed
            refreshMenuBar()
            throw error
        }
    }

    private func stopLiveAudio() async {
        closeLiveAudio()
        cursor.clear()
        if HUDPanel.liveBadges.contains(hud.badge) { hud.hide() }
        refreshMenuBar()
        await resumeLocalMics()
    }

    private func closeLiveAudio() {
        liveEpoch += 1; liveOwner = nil
        liveAudio.clearPlayback(); liveAudio.stop()
        refreshMenuBar()
    }

    /// An abort must leave the local recogniser listening, or "resume" could never be heard. A device that is still
    /// busy just after voice processing lets go gets a few tries.
    private func resumeLocalMics() async {
        earcons.beginMicSetup()
        defer { earcons.endMicSetup() }
        for attempt in 1...5 {
            guard liveOwner == nil, resumeSpeechMic || resumePipelineMic else { return }
            do {
                if resumeSpeechMic {
                    try await speech?.resumeMic(); resumeSpeechMic = false
                    if liveOwner != nil, await speech?.pauseMic() == true { resumeSpeechMic = true }   // live started meanwhile
                }
                if resumePipelineMic { try await audio.restart(); resumePipelineMic = false }
                return
            } catch {
                log("microphone did not come back after live audio (attempt \(attempt)): \(error)")
                try? await Task.sleep(nanoseconds: 500_000_000)
            }
        }
    }

    private func disconnected(_ conn: UnixSocketServer.Connection) async {
        if takeoverOwner === conn { takeover.arm(false); takeoverOwner = nil }
        if confirmOwner === conn { kill.armConfirm(false); confirmOwner = nil; hud.hide() }   // nobody is waiting for the answer
        if liveOwner === conn { await stopLiveAudio() }          // nobody left to hear: close the microphone
        refreshMenuBar()
    }

    func makeSpeech(_ p: JObj) -> LocalSpeechEngine {
        var o = SpeechOptions()
        let env = ProcessInfo.processInfo.environment
        o.modelVersion = p.string("model") ?? env["VOICEOS_ASR_MODEL"] ?? "v3"
        o.offline = p.bool("offline") ?? (env["VOICEOS_OFFLINE"] == "1")
        let srv = server!
        let eng = LocalSpeechEngine(options: o) { topic, params in
            if srv.hasSubscribers(topic) { srv.broadcast(topic: topic, params: params.d) }
        }
        let spk = speaker, ear = earcons
        Task { await eng.setOnsetHook { spk.stop(); ear.stopAll() } }   // duck TTS/earcons the moment speech starts
        return eng
    }

    func pathAllowedForRead(_ path: String) -> Bool {
        let r = URL(fileURLWithPath: expandTilde(path)).resolvingSymlinksInPath().path
        if perms.isPathDenied(r) { return false }
        let roots = perms.allowedPaths.map { URL(fileURLWithPath: $0).resolvingSymlinksInPath().path } + ["/private/tmp", "/tmp"]
        return roots.contains { r == $0 || r.hasPrefix($0 + "/") }
    }

    /// The emergency stop. Runs entirely in host code: no model, no network, no waiting on the orchestrator.
    func abortAll(reason: String) -> JObj {
        let t0 = nowMs()
        gate.trip()                       // 1. clear actuation queues + pause
        speaker.stop()                    // 2. silence
        earcons.stopAll()
        audio.stop()
        closeLiveAudio()
        cursor.clear()                    // no highlight or ripple outlives a stop
        takeover.arm(false)
        Task { await speech?.abort(); await resumeLocalMics() }    // drop any in-flight utterance or PTT stream; the orchestrator closes the live session
        let killed = children.killAll()   // 3. SIGTERM -> SIGKILL children
        executor.cancelScripts(hostToo: true)   // the script host is one of them: no later call is written to it
        kill.armConfirm(false)
        let key = ptt.toggleKeyName.replacingOccurrences(of: "_", with: " ").capitalized
        let again = listening ? "Say \"resume\" to carry on." : "Double-tap \(key) to start again."
        hud.update(title: "STOPPED: kill switch (\(reason))", detail: "Everything stopped. \(again)", style: .kill, autoHideAfter: nil)
        refreshMenuBar()
        earcons.play(.error)
        server?.broadcast(topic: "system.aborted", params: ["reason": reason, "killed": killed.map { Int($0) }])
        log("ABORT reason=\(reason) killed=\(killed)")
        return JObj(["aborted": true, "reason": reason, "killed": killed.map { Int($0) }, "ms": nowMs() - t0])
    }

    func dispatch(_ method: String, _ p: JObj, _ conn: UnixSocketServer.Connection) async throws -> JObj {
        let takesPicture = method == "screen.capture_frame" || method.hasPrefix("ocr.")
        if takesPicture { try Capturing.begin() }
        defer { if takesPicture { Capturing.end() } }
        switch method {
        case "system.ping":
            return JObj(["pong": true, "pid": Int(getpid()), "paused": gate.paused, "version": "1.0"])

        case "world.get_snapshot":
            // The tree is walked only for a caller that wants it. Scrolling and page changes send no notification: what a caller
            // gets is read now, not remembered (`WorldStateDaemon.shortAgeMs`).
            let withTree = p.bool("include_tree") ?? true
            if withTree { await world.readTree() }
            return world.snapshot(includeTree: withTree, paused: gate.paused)

        case "events.subscribe":
            let topics = (p["topics"] as? [String]) ?? []
            conn.subscribe(topics)
            refreshMenuBar()
            return JObj(["subscribed": topics])

        case "session.toggle":
            let toggled = triggerToggle(source: p.string("source") ?? "rpc")
            return JObj(["ok": toggled])

        case "session.set_reply_mode":
            let voice: Bool
            if let v = p.bool("voice_replies") {
                voice = v
            } else if let m = p.string("mode")?.lowercased() {
                switch m {
                case "voice", "speak", "spoken", "audio", "on": voice = true
                case "text", "silent", "quiet", "mute", "muted", "off": voice = false
                default: throw RPCError.invalid("mode must be voice or text")
                }
            } else {
                throw RPCError.invalid("voice_replies (bool) or mode (voice|text) required")
            }
            setReplyMode(voice, source: p.string("source") ?? "rpc")
            return JObj(["ok": true, "voice_replies": voiceReplies, "mode": voiceReplies ? "voice" : "text"])

        case "ax.perform":
            // Not read again first: a number then still means the control its caller saw, and `expect_label` checks it is that one.
            let r = try await executor.axPerform(p)
            if p.string("op") != "access" { world.touched() }
            return r

        case "jxa.run":
            guard let src = p.string("script") else { throw RPCError.invalid("script required") }
            return try await executor.runJXA(src, isolated: p.bool("isolated") ?? false, timeoutMs: p.int("timeout_ms") ?? 8000,
                                             warm: p.bool("warm") ?? false)

        case "ocr.scan_window":
            if gate.paused { throw RPCError.paused() }
            let rules = perms
            return try await ocr.scanWindow(pid: p.int("pid").map { pid_t($0) }, requestPermission: p.bool("request_permission") ?? false,
                                            hidden: { rules.isAppDenied($0) })

        case "ocr.find_text":
            if gate.paused { throw RPCError.paused() }
            guard let q = p.string("query"), !q.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
                throw RPCError.invalid("query required")
            }
            let rules = perms
            return try await ocr.findText(query: q, also: p["also"] as? [String] ?? [], pid: p.int("pid").map { pid_t($0) }, hidden: { rules.isAppDenied($0) })

        case "ocr.warm":
            return try await ocr.warm()

        case "hud.update":
            let style = HUDStyle(rawValue: p.string("style") ?? "info") ?? .info
            hud.update(title: p.string("title") ?? "", detail: p.string("detail") ?? "", style: style,
                       autoHideAfter: p.double("auto_hide_s"), badge: p.string("badge") ?? (style == .confirm ? "CONFIRM" : ""))
            let fresh = style == .confirm && !kill.confirmArmed
            kill.armConfirm(style == .confirm)   // physical Return is accepted only while a confirm is on screen; first, before any await
            confirmOwner = style == .confirm ? conn : nil
            if style == .confirm {               // the model is silent while a question is up, so it can never answer it
                liveAudio.clearPlayback()
                earcons.play(.confirm)
                if fresh, liveOwner != nil { await speech?.abort() }   // half an earlier sentence is not an answer
            }
            refreshMenuBar()
            return JObj(["ok": true, "visible": hud.visible, "style": style.rawValue])

        case "earcon.play":
            let aliases = ["listening": "ack", "acting": "exec"]   // the two-tier UX names for the same tones
            guard let name = p.string("name"), let e = Earcon(rawValue: aliases[name] ?? name) else {
                throw RPCError.invalid("name must be one of \(Earcon.allCases.map(\.rawValue)) or listening/acting")
            }
            earcons.play(e)
            return JObj(["ok": true, "name": name])

        case "cursor.move":
            guard let x = p.double("x"), let y = p.double("y") else { throw RPCError.invalid("x,y required") }
            cursor.move(toX: x, y: y)
            return JObj(["ok": true])

        case "overlay.highlight":
            if gate.paused { throw RPCError.paused() }
            guard let x1 = p.double("x1"), let y1 = p.double("y1"), let x2 = p.double("x2"), let y2 = p.double("y2") else {
                throw RPCError.invalid("x1,y1,x2,y2 required")
            }
            guard [x1, y1, x2, y2].allSatisfy({ $0.isFinite && abs($0) < 100_000 }) else {
                throw RPCError.invalid("x1,y1,x2,y2 must be finite screen points")
            }
            let label = p.string("label").map { String($0.prefix(80)) }
            let duration = p.double("duration_s") ?? 3.0
            let r = cursor.highlight(x1: x1, y1: y1, x2: x2, y2: y2, label: label, color: p.string("color"), duration: duration)
            return JObj(["ok": true, "rect": [r.minX, r.minY, r.width, r.height], "count": cursor.highlightCount])

        case "overlay.clear":
            cursor.clear()
            return JObj(["ok": true])

        case "tts.say":
            if gate.paused { throw RPCError.paused() }
            speaker.say(p.string("text") ?? "")
            return JObj(["ok": true])

        case "live_audio.start":
            return try await startLiveAudio(p, conn)

        case "live_audio.stop":
            await stopLiveAudio()
            return JObj(["ok": true])

        case "live_audio.play_chunk":
            if gate.paused { throw RPCError.paused() }
            guard liveAudio.isRunning else { throw RPCError.failed("call live_audio.start first") }
            guard let b64 = p.string("pcm_b64"), let pcm = Data(base64Encoded: b64) else { throw RPCError.invalid("pcm_b64 required") }
            if kill.confirmArmed { return JObj(["ok": true, "played": false, "why": "a confirmation is on screen"]) }
            liveAudio.playPCM24k(pcm)
            return JObj(["ok": true, "played": true])

        case "live_audio.clear_playback":
            liveAudio.clearPlayback()
            return JObj(["ok": true])

        case "takeover.arm":
            let on = p.bool("on") ?? true
            takeover.arm(on, ttlSeconds: p.double("ttl_s") ?? 120)
            takeoverOwner = on ? conn : nil
            return JObj(["ok": true, "armed": takeover.armed])

        case "audio.start":
            earcons.beginMicSetup()
            defer { earcons.endMicSetup() }
            if liveOwner != nil { throw RPCError.failed("live audio has the microphone; call live_audio.stop first") }
            let srv = server!
            let spk = speaker, ear = earcons
            try await audio.start(sink: { data in
                if srv.hasSubscribers("audio.frame") {
                    srv.broadcast(topic: "audio.frame", params: ["pcm_b64": data.base64EncodedString(), "rate": 16000])
                }
            }, onSpeechOnset: {
                spk.stop(); ear.stopAll()      // duck TTS/earcons on speech onset
                if srv.hasSubscribers("audio.onset") { srv.broadcast(topic: "audio.onset", params: ["ts_ms": nowMs()]) }
            })
            return JObj(["ok": true, "mic": AudioPipeline.micStatus()])

        case "audio.stop":
            resumePipelineMic = false
            audio.stop()
            return JObj(["ok": true])

        case "speech.start":
            earcons.beginMicSetup()
            defer { earcons.endMicSetup() }
            if speech == nil { speech = makeSpeech(p) }
            let wantsMic = p.bool("mic") ?? true
            try await speech!.start(withMic: wantsMic && liveOwner == nil)
            listening = wantsMic
            if wantsMic {                                     // live may have started or stopped while the models loaded
                if liveOwner == nil { try await speech!.resumeMic() } else { _ = await speech!.pauseMic(); resumeSpeechMic = true }
            }
            return JObj(["ok": true, "status": (await speech!.status()).d, "ptt_hotkey": ptt.keyName,
                         "ptt_installed": ptt.isInstalled, "mic": AudioPipeline.micStatus()])

        case "speech.stop":
            resumeSpeechMic = false; listening = false
            await speech?.stop()
            return JObj(["ok": true])

        case "speech.status":
            var d = (await speech?.status())?.d ?? ["loaded": false, "running": false]
            d["ptt_hotkey"] = ptt.keyName; d["ptt_installed"] = ptt.isInstalled
            d["mic_open"] = speech?.micOpen ?? false
            return JObj(d)

        case "speech.configure":
            if let k = p.string("ptt_key"), !ptt.setKey(name: k) { throw RPCError.invalid("ptt_key must be one of \(PTTHotkey.named.keys.sorted())") }
            guard ptt.configure(toggle: p.string("toggle"), toggleKey: p.string("toggle_key"), holdToTalk: p.bool("hold_to_talk")) else {
                throw RPCError.invalid("toggle must be double_tap|chord|both|off and toggle_key one of \(PTTHotkey.named.keys.sorted())")
            }
            return JObj(["ok": true, "ptt_hotkey": ptt.keyName, "toggle": ptt.toggle.rawValue,
                         "toggle_key": ptt.toggleKeyName, "hold_to_talk": ptt.holdToTalk])

        case "speech.set_vocabulary":
            if speech == nil { speech = makeSpeech(p) }
            await speech!.setVocabulary(extra: (p["terms"] as? [String]) ?? [])
            return JObj(["ok": true, "apps": VocabularyBuilder.installedApps().count])

        case "speech.ptt":     // programmatic push-to-talk (same path as the hotkey)
            if gate.paused { throw RPCError.paused() }
            await speech?.setPTT(p.bool("down") ?? false)
            return JObj(["ok": true])

        case "speech.transcribe_file":
            guard let path = p.string("path") else { throw RPCError.invalid("path required") }
            guard pathAllowedForRead(path) else { throw RPCError.denied("path is outside allowed_paths or denied") }
            if speech == nil { speech = makeSpeech(p) }
            return try await speech!.transcribe(file: path)

        case "speech.transcribe_pcm":   // a short clip of the conversation's own microphone (16 kHz, 16-bit, mono), never written to disk
            guard let b64 = p.string("pcm_b64"), let data = Data(base64Encoded: b64), data.count >= 2 else { throw RPCError.invalid("pcm_b64 required") }
            guard data.count <= 16000 * 2 * 6 else { throw RPCError.invalid("at most 6 s") }
            if speech == nil { speech = makeSpeech(p) }
            let samples: [Float] = data.withUnsafeBytes { raw in
                (0..<(data.count / 2)).map { Float(Int16(littleEndian: raw.loadUnaligned(fromByteOffset: $0 * 2, as: Int16.self))) / 32768.0 }
            }
            return try await speech!.transcribe(samples: samples)

        case "speech.feed_file":     // test hook: play a clip through the live audio path (no microphone)
            guard let path = p.string("path") else { throw RPCError.invalid("path required") }
            guard pathAllowedForRead(path) else { throw RPCError.denied("path is outside allowed_paths or denied") }
            guard let eng = speech else { throw RPCError.failed("call speech.start first") }
            let samples = try PCM16kConverter.samples(fromFile: path)
            try await eng.inject(samples: Array(samples), trailingSilenceMs: p.int("trailing_silence_ms") ?? 1600)
            return JObj(["ok": true, "samples": samples.count])

        case "app.open":
            if gate.paused { throw RPCError.paused() }
            guard let n = p.string("name"), !n.isEmpty else { throw RPCError.invalid("name required") }
            if perms.isAppDenied(n) { throw RPCError.denied("app '\(n)' is in denied_apps") }
            try takeover.check()
            return try await AppLauncher.open(name: n)

        case "app.open_url":
            if gate.paused { throw RPCError.paused() }
            try takeover.check()
            return try AppLauncher.open(url: p.string("url") ?? "")

        case "app.media":
            if gate.paused { throw RPCError.paused() }
            try takeover.check()
            return try AppLauncher.mediaKey(p.string("key") ?? "")

        case "screen.capture_frame":
            if gate.paused { throw RPCError.paused() }
            let rules = perms
            guard rules.screenCapture else { throw RPCError.denied("enable_screen_capture is not true in config/permissions.yaml") }
            return try await capture.capture(maxWidth: min(2560, max(320, p.int("max_width") ?? 1280)),
                                             quality: min(1, max(0.2, (p.double("quality") ?? 70) / 100)),
                                             onlyIfChanged: p.bool("only_if_changed") ?? false,
                                             minDirtyTiles: p.int("min_dirty_tiles") ?? 1,
                                             showsCursor: p.bool("shows_cursor") ?? true,
                                             sinceHash: p.string("since_hash"),
                                             hide: { rules.isAppDenied($0) || rules.isAppDenied($1) })

        case "hid.click", "hid.drag", "hid.scroll", "hid.type", "hid.hotkey":
            guard perms.hidActuation else { throw RPCError.denied("enable_hid_actuation is not true in config/permissions.yaml") }
            return try await executor.hid(method, p)

        case "system.abort":
            return abortAll(reason: p.string("reason") ?? "rpc")

        case "system.resume":
            gate.resume()
            hud.hide()
            refreshMenuBar()
            return JObj(["ok": true, "paused": false])

        case "system.register_orchestrator":
            guard let pid = p.int("pid") else { throw RPCError.invalid("pid required") }
            children.setOrchestrator(pid_t(pid), of: conn, isOpen: { conn.isOpen })
            return JObj(["ok": true])

        case "system.status":
            // `only` names the fields wanted, and nothing else is worked out: the two permissions asked of macOS take 34 ms of this
            // thread, and the lock is looked at once a second. A name not listed here is left out.
            let only = (p["only"] as? [String]).map(Set.init)
            var d: [String: Any] = [:]
            func give(_ key: String, _ value: @autoclosure () -> Any) { if only?.contains(key) ?? true { d[key] = value() } }
            give("paused", gate.paused); give("pending_actions", executor.pending)
            give("kill_switch_installed", kill.isInstalled); give("ax_trusted", AXTreeBridge.isTrusted())
            give("display_awake", ScreenCapture.displayAwake); give("screen_recording", CGPreflightScreenCaptureAccess()); give("mic", AudioPipeline.micStatus())
            give("screen_locked", (CGSessionCopyCurrentDictionary() as? [String: Any])?["CGSSessionScreenIsLocked"] as? Bool ?? false)
            give("audio_running", audio.isRunning); give("hud_visible", hud.visible); give("hud_badge", hud.badge)
            give("ptt_installed", ptt.isInstalled); give("ptt_hotkey", ptt.keyName)
            if only?.contains("speech_running") ?? true { d["speech_running"] = await speech?.isRunning ?? false }   // an autoclosure cannot wait
            give("private_skylight", perms.privateSkylight)
            give("live_audio", liveAudio.isRunning); give("live_aec", liveAudio.aec); give("takeover_armed", kill.mouseTakeoverArmed)
            give("toggle", ptt.toggle.rawValue); give("toggle_key", ptt.toggleKeyName); give("hold_to_talk", ptt.holdToTalk)
            give("last_earcon", earcons.lastPlayed?.rawValue as Any? ?? NSNull())
            give("menubar_state", menuBar.state.rawValue)
            give("voice_replies", voiceReplies)
            give("reply_mode", voiceReplies ? "voice" : "text")
            give("rss_mb", Double(residentBytes()) / 1_048_576)
            return JObj(d)

        case "system.shutdown":
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 100_000_000)
                await Capturing.finish()
                self.executor.cancelScripts(hostToo: true)
                self.server.stop(); exit(0)
            }
            return JObj(["ok": true])

        default:
            throw RPCError(code: -32601, message: "method not found: \(method)")
        }
    }
}

func residentBytes() -> UInt64 {
    var info = mach_task_basic_info()
    var count = mach_msg_type_number_t(MemoryLayout<mach_task_basic_info>.size / MemoryLayout<natural_t>.size)
    let kr = withUnsafeMutablePointer(to: &info) {
        $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
            task_info(mach_task_self_, task_flavor_t(MACH_TASK_BASIC_INFO), $0, &count)
        }
    }
    return kr == KERN_SUCCESS ? UInt64(info.resident_size) : 0
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    var daemon: Daemon?
    func applicationDidFinishLaunching(_ notification: Notification) {
        do {
            let d = Daemon()
            try d.start()
            daemon = d
        } catch let e as RPCError {
            log("fatal: \(e.message)"); exit(1)
        } catch {
            log("fatal: \(error)"); exit(1)
        }
    }
    func applicationWillTerminate(_ notification: Notification) { daemon?.server?.stop() }
}

signal(SIGPIPE, SIG_IGN)
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = AppDelegate()
app.delegate = delegate

// Clean exit on SIGTERM/SIGINT so the socket file is removed.
let sigSources: [DispatchSourceSignal] = [SIGTERM, SIGINT].map { sig in
    signal(sig, SIG_IGN)
    let s = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    s.setEventHandler { Task { @MainActor in await Capturing.finish(); delegate.daemon?.executor.cancelScripts(hostToo: true); delegate.daemon?.server?.stop(); exit(0) } }
    s.resume()
    return s
}
withExtendedLifetime(sigSources) { app.run() }
