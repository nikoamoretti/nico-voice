// Reads the app in front with the daemon's own AXTreeBridge and WorldStateDaemon, and nothing else of the daemon: no window, event
// tap, hotkey, HUD, microphone or socket, so it can run while somebody is at the Mac. It presses, types and sets nothing:
// `world_real.sh` takes the daemon's one write (AXManualAccessibility) out of the copy it compiles, so an Electron app nobody has
// set it on may show few controls here. It prints counts and times only: never a name, title or label.
// `world_real.sh` compiles it against two revisions (-D LAZY for a tree read on demand) and runs it.
import AppKit
import Darwin

func screenLocked() -> Bool { (CGSessionCopyCurrentDictionary() as? [String: Any])?["CGSSessionScreenIsLocked"] as? Bool ?? false }

/// CPU seconds of a process and everything it started: a browser does its accessibility work in its renderers.
func cpuSeconds(_ pid: pid_t) -> Double {
    var r = rusage_info_v2()
    let rc = withUnsafeMutablePointer(to: &r) { $0.withMemoryRebound(to: rusage_info_t?.self, capacity: 1) { proc_pid_rusage(pid, RUSAGE_INFO_V2, $0) } }
    var total = rc == 0 ? Double(r.ri_user_time + r.ri_system_time) * 125 / 3 / 1e9 : 0
    var kids = [pid_t](repeating: 0, count: 512)
    let n = proc_listchildpids(pid, &kids, Int32(kids.count * MemoryLayout<pid_t>.size))
    for k in kids.prefix(max(0, Int(n))) where k > 0 { total += cpuSeconds(k) }
    return total
}

func stop(_ why: String, _ code: Int32) -> Never { print(why); exit(code) }

@MainActor func wait(_ seconds: Double) async {
    let end = Date().addingTimeInterval(seconds)
    while Date() < end {
        try? await Task.sleep(nanoseconds: UInt64(min(1, max(0.01, end.timeIntervalSinceNow)) * 1e9))
        if screenLocked(), ProcessInfo.processInfo.environment["VW_LOCKED_OK"] == nil { stop("the screen was locked: stopped", 3) }
    }
}

/// What a caller about to click would get.
@MainActor func read(_ world: WorldStateDaemon) async -> (count: Int, complete: Bool, ms: Double) {
    let t = Date()
    #if LAZY
    await world.readTree()
    #else
    await world.freshen(maxAgeMs: 250)
    #endif
    return (world.current().tree.count, world.current().treeComplete, Date().timeIntervalSince(t) * 1000)
}

@MainActor func measure(_ mode: String, _ seconds: Double) async {
    let locked = ProcessInfo.processInfo.environment["VW_LOCKED_OK"] != nil
    guard AXTreeBridge.isTrusted() else { stop("no Accessibility permission here: nothing to read", 2) }
    if screenLocked(), !locked { stop("the screen is locked", 3) }
    guard let app = NSWorkspace.shared.frontmostApplication else { stop("no app in front", 4) }
    let id = (app.bundleIdentifier ?? "").lowercased()
    if ["1password", "bitwarden", "passwords", "keychain", "lastpass", "dashlane", "keepass", "securityagent"].contains(where: id.contains) {
        stop("skipped: the app in front is one the daemon never reports", 4)
    }
    let chromium = AXTreeBridge.isChromiumLike(app)
    if mode == "sparse", !chromium { stop("skipped: the app in front is not Chromium or Electron", 4) }
    let target = app.processIdentifier
    let notes = Locked<Int>(0), walks = Locked<Int>(0), last = Locked<Double>(0)
    let world = WorldStateDaemon(ax: AXTreeBridge())
    world.onChange = { r in if r.hasPrefix("AX") { notes.with { $0 += 1 } } }
    world.start()
    let poll = Timer(timeInterval: 0.02, repeats: true) { _ in
        MainActor.assumeIsolated { let ts = world.current().treeTs; if ts != last.value { last.with { $0 = ts }; walks.with { $0 += 1 } } }
    }
    RunLoop.main.add(poll, forMode: .common)
    await wait(2)
    func same() -> Bool { NSWorkspace.shared.frontmostApplication?.processIdentifier == target }
    switch mode {
    case "idle":
        let n = notes.value, w = walks.value, mine = cpuSeconds(getpid()), theirs = cpuSeconds(target), t = Date()
        await wait(seconds)
        let perMinute = 60 / Date().timeIntervalSince(t)
        let a = notes.value - n, b = walks.value - w, c = cpuSeconds(getpid()) - mine, d = cpuSeconds(target) - theirs
        let r = await read(world)
        print(String(format: "notifications/min %.0f  walks/min %.0f  reader CPU %.2f s/min  app CPU %.2f s/min  on demand: %d controls in %.0f ms, complete %@, same app %@",
                     Double(a) * perMinute, Double(b) * perMinute, c * perMinute, d * perMinute, r.count, r.ms, "\(r.complete)", "\(same())"))
    case "sparse":
        let before = await read(world)
        await wait(seconds)                                 // nobody reads: only what the daemon does by itself
        let first = await read(world)
        await wait(1)
        let second = await read(world)
        print(String(format: "chromium, unread %.0f s: before %d, first read %d (%.0f ms, complete %@), second read %d (%.0f ms), same app %@",
                     seconds, before.count, first.count, first.ms, "\(first.complete)", second.count, second.ms, "\(same())"))
    default:
        let r = await read(world)
        print("controls \(r.count), complete \(r.complete), same app \(same())")
    }
    exit(0)
}

MainActor.assumeIsolated {
    NSApplication.shared.setActivationPolicy(.prohibited)
    let args = CommandLine.arguments
    Task { @MainActor in await measure(args.count > 1 ? args[1] : "count", args.count > 2 ? Double(args[2]) ?? 20 : 20) }
}
RunLoop.main.run()
