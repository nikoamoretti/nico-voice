import AppKit
import Foundation

// voiceos-daemon: warm world state, actuation, HUD, earcons, OCR and the kill switch behind one owner-only Unix socket.

let args = CommandLine.arguments
if args.contains("--version") { print("voiceos-daemon 1.0"); exit(0) }
if args.contains("--selftest") {
    NSApplication.shared.setActivationPolicy(.prohibited)
    Task { @MainActor in
        let ok = await SelfTest.run()
        exit(ok ? 0 : 1)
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
    let cursor = VirtualCursorOverlay()
    let earcons = EarconPlayer()
    let audio = AudioPipeline()
    let speaker: Speaker
    let ocr = LocalOCR()
    let executor: ActionExecutor
    let kill: KillSwitch
    var server: UnixSocketServer!
    private var audioSeq = 0

    init() {
        world = WorldStateDaemon(ax: ax)
        speaker = Speaker(children: children)
        executor = ActionExecutor(ax: ax, perms: perms, gate: gate, children: children)
        kill = KillSwitch(windowMs: perms.killDoubleTapMs)
    }

    func start() throws {
        let path = defaultSocketPath()
        server = UnixSocketServer(path: path) { [self] method, params, conn in
            try await self.dispatch(method, params, conn)
        }
        try server.start()
        log("listening on \(path) (0600), perms from \(permissionsPath()), AX trusted=\(AXTreeBridge.isTrusted())")

        let srv = server!
        world.onChange = { reason in
            if srv.hasSubscribers("world.changed") { srv.broadcast(topic: "world.changed", params: ["reason": reason]) }
        }
        executor.onCursor = { [self] x, y in Task { @MainActor in self.cursor.move(toX: x, y: y) } }
        world.start()

        kill.onTrigger = { [self] why in Task { @MainActor in _ = self.abortAll(reason: why) } }
        kill.onConfirmReturn = { [self] in
            Task { @MainActor in
                self.hud.hide()
                self.server.broadcast(topic: "confirm.return", params: ["ts_ms": nowMs()])
            }
        }
        if !kill.install() {
            log("kill switch tap not installed yet (needs Accessibility/Input Monitoring); retrying every 3 s")
            Task { @MainActor [self] in
                while !self.kill.install() { try? await Task.sleep(nanoseconds: 3_000_000_000) }
                log("kill switch tap installed")
            }
        }
        hud.update(title: "voice-os ready", detail: "", style: .done, autoHideAfter: 1.2)
    }

    /// The emergency stop. Runs entirely in host code: no model, no network, no waiting on the orchestrator.
    func abortAll(reason: String) -> JObj {
        let t0 = nowMs()
        gate.trip()                       // 1. clear actuation queues + pause
        speaker.stop()                    // 2. silence
        earcons.stopAll()
        audio.stop()
        let killed = children.killAll()   // 3. SIGTERM -> SIGKILL children
        kill.armConfirm(false)
        hud.update(title: "STOPPED: kill switch (\(reason))", detail: "All actions cancelled. Say or call resume to continue.", style: .kill, autoHideAfter: nil)
        earcons.play(.error)
        server?.broadcast(topic: "system.aborted", params: ["reason": reason, "killed": killed.map { Int($0) }])
        log("ABORT reason=\(reason) killed=\(killed)")
        return JObj(["aborted": true, "reason": reason, "killed": killed.map { Int($0) }, "ms": nowMs() - t0])
    }

    func dispatch(_ method: String, _ p: JObj, _ conn: UnixSocketServer.Connection) async throws -> JObj {
        switch method {
        case "system.ping":
            return JObj(["pong": true, "pid": Int(getpid()), "paused": gate.paused, "version": "1.0"])

        case "world.get_snapshot":
            return world.snapshot(includeTree: p.bool("include_tree") ?? true, paused: gate.paused)

        case "events.subscribe":
            let topics = (p["topics"] as? [String]) ?? []
            conn.subscribe(topics)
            return JObj(["subscribed": topics])

        case "ax.perform":
            let r = try await executor.axPerform(p)
            if p.string("op") != "access" { Task { await world.rebuildNow(); } }
            return r

        case "jxa.run":
            guard let src = p.string("script") else { throw RPCError.invalid("script required") }
            return try await executor.runJXA(src, isolated: p.bool("isolated") ?? false, timeoutMs: p.int("timeout_ms") ?? 8000)

        case "ocr.scan_window":
            if gate.paused { throw RPCError.paused() }
            return try await ocr.scanWindow(pid: p.int("pid").map { pid_t($0) }, requestPermission: p.bool("request_permission") ?? false)

        case "hud.update":
            let style = HUDStyle(rawValue: p.string("style") ?? "info") ?? .info
            hud.update(title: p.string("title") ?? "", detail: p.string("detail") ?? "", style: style,
                       autoHideAfter: p.double("auto_hide_s"))
            kill.armConfirm(style == .confirm)   // physical Return is accepted only while a confirm is on screen
            if style == .confirm { earcons.play(.confirm) }
            return JObj(["ok": true, "visible": hud.visible, "style": style.rawValue])

        case "earcon.play":
            guard let name = p.string("name"), let e = Earcon(rawValue: name) else {
                throw RPCError.invalid("name must be one of \(Earcon.allCases.map(\.rawValue))")
            }
            earcons.play(e)
            return JObj(["ok": true, "name": name])

        case "cursor.move":
            guard let x = p.double("x"), let y = p.double("y") else { throw RPCError.invalid("x,y required") }
            cursor.move(toX: x, y: y)
            return JObj(["ok": true])

        case "tts.say":
            if gate.paused { throw RPCError.paused() }
            speaker.say(p.string("text") ?? "")
            return JObj(["ok": true])

        case "audio.start":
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
            audio.stop()
            return JObj(["ok": true])

        case "system.abort":
            return abortAll(reason: p.string("reason") ?? "rpc")

        case "system.resume":
            gate.resume()
            hud.hide()
            return JObj(["ok": true, "paused": false])

        case "system.register_orchestrator":
            guard let pid = p.int("pid") else { throw RPCError.invalid("pid required") }
            children.setOrchestrator(pid_t(pid))
            return JObj(["ok": true])

        case "system.status":
            return JObj([
                "paused": gate.paused, "pending_actions": executor.pending,
                "kill_switch_installed": kill.isInstalled, "ax_trusted": AXTreeBridge.isTrusted(),
                "screen_recording": CGPreflightScreenCaptureAccess(), "mic": AudioPipeline.micStatus(),
                "audio_running": audio.isRunning, "hud_visible": hud.visible,
                "private_skylight": perms.privateSkylight, "last_earcon": earcons.lastPlayed?.rawValue ?? NSNull(),
                "rss_mb": Double(residentBytes()) / 1_048_576,
            ])

        case "system.shutdown":
            Task { @MainActor in
                try? await Task.sleep(nanoseconds: 100_000_000)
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
    s.setEventHandler { MainActor.assumeIsolated { delegate.daemon?.server?.stop() }; exit(0) }
    s.resume()
    return s
}
withExtendedLifetime(sigSources) { app.run() }
