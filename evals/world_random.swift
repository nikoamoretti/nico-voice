// The old `WorldStateDaemon` (a walk at every notification) and the new one (a walk when somebody reads), side by side on
// made-up apps: the same changes, notifications (on time, late, twice or never), app switches and reads go to both, and every
// tree handed out is checked against what the app really showed. `world_random.sh` compiles the two from git and runs this.
// No app is read, nothing is pressed: `AXTreeBridge` here is a stand-in.
import AppKit
import ApplicationServices

struct AXNode: Sendable {
    let id, role, label: String
    let value: String?
    let enabled, focused: Bool
    let frame: [Double]
    var json: [String: Any] { ["id": id, "role": role, "label": label, "frame": frame] }
}

struct Control: Sendable, Equatable { var label: String; var x: Int }
func signature(_ c: [Control]) -> String { c.map { "\($0.label)@\($0.x)" }.joined(separator: ",") }

/// One made-up app. `history` is every screen it has shown and since when.
struct App: Sendable {
    var controls: [Control]
    var history: [(t: Double, sig: String)] = []
    var chromium: Bool
    var askedAt: Double? = nil      // a Chromium app builds its tree 100 ms after it is first asked
    var busyUntil = 0.0             // hung: a walk gets nothing
}

final class AXTreeBridge: Sendable {
    let apps = Locked<[pid_t: App]>([:])
    func buildTree(pid: pid_t) -> (nodes: [AXNode], complete: Bool) {
        let (shown, busy) = apps.with { a -> ([Control], Bool) in
            guard var app = a[pid] else { return ([], false) }
            if app.chromium, app.askedAt == nil { app.askedAt = nowMs(); a[pid] = app }
            let building = app.chromium && nowMs() - app.askedAt! < 100
            return (building ? Array(app.controls.prefix(1)) : app.controls, nowMs() < app.busyUntil)
        }
        usleep(UInt32.random(in: 1_000...15_000))
        if busy { return ([], false) }
        return (shown.enumerated().map { AXNode(id: "e\($0.offset + 1)", role: "AXButton", label: $0.element.label, value: nil,
                                                enabled: true, focused: false, frame: [Double($0.element.x), 0, 9, 9]) }, true)
    }
    func enableManualAccessibility(for _: NSRunningApplication) -> Bool { false }
    static func isChromiumLike(_: NSRunningApplication) -> Bool { false }
    func focusedWindow(pid _: pid_t) -> AXUIElement? { AXUIElementCreateSystemWide() }
    static func string(_: AXUIElement, _: String) -> String? { "" }
    static func frame(_: AXUIElement) -> [Double] { [] }
    static func isTrusted() -> Bool { true }
}

struct Rng: RandomNumberGenerator {
    var s: UInt64
    mutating func next() -> UInt64 { s &+= 0x9E3779B97F4A7C15; var z = s; z = (z ^ (z >> 30)) &* 0xBF58476D1CE4E5B9; z = (z ^ (z >> 27)) &* 0x94D049BB133111EB; return z ^ (z >> 31) }
}

struct Tally { var reads = 0, oldBad = 0, newBad = 0, newOnlyBad = 0, oldEmpty = 0, newEmpty = 0, newOnlyEmpty = 0, changes = 0, unsaid = 0, emptyAim = 0, emptyUnexplained = 0 }

@MainActor final class Sequence_ {
    let ax = AXTreeBridge(), pids: [pid_t] = [999_991, 999_992, 999_993]
    let old: OldDaemon, new: WorldStateDaemon
    var rng: Rng, tally = Tally(), front: pid_t = 999_991, told: [pid_t: Double] = [:], next = 0
    init(_ seed: UInt64) {
        rng = Rng(s: seed)
        old = OldDaemon(ax: ax); new = WorldStateDaemon(ax: ax)
        for (i, pid) in pids.enumerated() {
            var app = App(controls: [], chromium: i == 2)
            for _ in 0..<Int.random(in: 6...9, using: &rng) { app.controls.append(fresh()) }
            app.history = [(0, signature(app.controls))]
            ax.apps.with { $0[pid] = app }
        }
        switchTo(pids[0])
    }
    func fresh() -> Control { next += 1; return Control(label: "c\(next)", x: Int.random(in: 0...999, using: &rng)) }
    func roll(_ n: Int) -> Int { Int.random(in: 0..<n, using: &rng) }
    func say(_ name: String) { old.axNotification(name); new.axNotification(name) }

    func switchTo(_ pid: pid_t) {
        front = pid
        let chromium = ax.apps.value[pid]!.chromium
        old.state.with { $0.pid = pid; $0.chromium = chromium }
        new.state.with { $0.pid = pid; $0.chromium = chromium }
        say("frontmost")            // macOS says which app is in front; an app's own notifications are the unreliable ones
    }

    func change() {
        let pid = front, at = nowMs()
        ax.apps.with { a in
            var app = a[pid]!
            switch Int.random(in: 0..<4, using: &rng) {
            case 0 where app.controls.count < 12: app.controls.insert(fresh(), at: roll(app.controls.count + 1))
            case 1 where app.controls.count > 5: app.controls.remove(at: roll(app.controls.count))
            case 2: app.controls[roll(app.controls.count)].x += 1 + roll(50)
            default: next += 1; app.controls[roll(app.controls.count)].label = "c\(next)"
            }
            app.history.append((at, signature(app.controls))); a[pid] = app
        }
        tally.changes += 1
        let tell: @MainActor () -> Void = { [self] in
            guard front == pid else { return }       // only the app in front is listened to
            told[pid] = max(told[pid] ?? 0, at); say("AXValueChanged")
        }
        switch roll(10) {
        case 0...3: tell()
        case 4, 5: Task { try? await Task.sleep(nanoseconds: UInt64(Int.random(in: 30...700)) * 1_000_000); tell() }
        case 6: tell(); tell()
        default: tally.unsaid += 1
        }
    }

    /// Both are asked at once, as `world.get_snapshot` asks each. `fresh`: a caller about to click.
    func read(fresh: Bool) async {
        let asked = nowMs(), pid = front
        let heard = told[pid] ?? 0
        async let a: [String: Any] = { if fresh { await old.freshen(maxAgeMs: 250) }; return old.snapshot(includeTree: true, paused: false).d }()
        async let b: [String: Any] = { await new.readTree(); return new.snapshot(includeTree: true, paused: false).d }()
        let got = await (a, b)
        guard front == pid else { return }           // switched while reading: which app's controls were wanted is not defined
        // Right if the app showed this at some moment since the last change it was told of, and no more than a short age ago.
        let since = max(heard, asked - 250 - 60)
        let history = ax.apps.value[pid]!.history
        func judge(_ d: [String: Any]) -> (bad: Bool, empty: Bool) {
            let tree = d["tree"] as? [[String: Any]] ?? []
            if tree.isEmpty { return (false, true) }
            let sig = tree.map { "\($0["label"]!)@\(Int(($0["frame"] as! [Double])[0]))" }.joined(separator: ",")
            let ok = history.indices.contains { history[$0].sig == sig && ($0 + 1 == history.count || history[$0 + 1].t >= since) }
            return (!ok, false)
        }
        let o = judge(got.0), n = judge(got.1)
        tally.reads += 1
        if o.bad { tally.oldBad += 1 }; if n.bad { tally.newBad += 1 }; if n.bad && !o.bad { tally.newOnlyBad += 1 }
        if o.empty { tally.oldEmpty += 1 }; if n.empty { tally.newEmpty += 1 }
        if n.empty && !o.empty {
            tally.newOnlyEmpty += 1
            if fresh { tally.emptyAim += 1 }
            if ax.apps.value[pid]!.busyUntil < asked { tally.emptyUnexplained += 1 }      // not because the app was hung
        }
    }

    func run() async -> Tally {
        var readers: [Task<Void, Never>] = []
        for _ in 0..<16 {
            switch roll(12) {
            case 0...3: change()
            case 4, 5: await read(fresh: true)
            case 6, 7: await read(fresh: false)
            case 8: let f = roll(2) == 0; readers.append(Task { await read(fresh: f) })       // readers who overlap changes
            case 9: switchTo(pids[roll(pids.count)])
            case 10: let p = front, ms = Double(20 + roll(200)); ax.apps.with { $0[p]!.busyUntil = nowMs() + ms }
            default: if roll(2) == 0 { say("AXTitleChanged") } else { await old.rebuildNow(); new.touched() }
            }
            let pause = [0, 0, 5, 20, 60, 130, 200, 300, 600][roll(9)]
            if pause > 0 { try? await Task.sleep(nanoseconds: UInt64(pause) * 1_000_000) }
        }
        for r in readers { await r.value }
        return tally
    }
}

MainActor.assumeIsolated {
    let count = CommandLine.arguments.count > 1 ? Int(CommandLine.arguments[1]) ?? 3000 : 3000
    Task { @MainActor in
        var total = Tally(), started = 0
        await withTaskGroup(of: Tally.self) { g in
            func start() { guard started < count else { return }; started += 1; let seed = UInt64(started); g.addTask { await Sequence_(seed).run() } }
            for _ in 0..<40 { start() }
            while let t = await g.next() {
                total.reads += t.reads; total.oldBad += t.oldBad; total.newBad += t.newBad; total.newOnlyBad += t.newOnlyBad
                total.oldEmpty += t.oldEmpty; total.newEmpty += t.newEmpty; total.newOnlyEmpty += t.newOnlyEmpty
                total.changes += t.changes; total.unsaid += t.unsaid; total.emptyAim += t.emptyAim; total.emptyUnexplained += t.emptyUnexplained
                start()
            }
        }
        print("sequences \(count), reads \(total.reads), changes \(total.changes) (\(total.unsaid) never notified)")
        print("trees that were out of date: old \(total.oldBad), new \(total.newBad), new where old was right \(total.newOnlyBad)")
        print("no controls: old \(total.oldEmpty), new \(total.newEmpty), new where old had some \(total.newOnlyEmpty) "
              + "(for a caller about to click \(total.emptyAim), with the app not hung \(total.emptyUnexplained))")
        exit(total.newBad == 0 ? 0 : 1)
    }
}
RunLoop.main.run()
