import Foundation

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
