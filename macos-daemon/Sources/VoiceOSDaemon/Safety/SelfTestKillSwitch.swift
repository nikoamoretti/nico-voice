import Foundation
import Darwin

extension SelfTest {
    /// A one-off command can run beside a conversation: each is a client of its own, and the kill switch stands for all that are there.
    /// Through a real socket, as the daemon wires it.
    @MainActor static func severalOrchestrators(_ check: (String, Bool, String) -> Void) async {
        let dir = NSTemporaryDirectory() + "vos-selftest-\(getpid())", path = dir + "/s.sock"
        let reg = ChildRegistry(), gone = Locked<Int>(0), last = Locked<UnixSocketServer.Connection?>(nil)
        let server = UnixSocketServer(path: path) { _, p, conn in
            reg.setOrchestrator(pid_t(p.int("pid") ?? 0), of: conn, isOpen: { conn.isOpen })
            last.with { $0 = conn }
            return JObj(["ok": true])
        }
        server.onDisconnect = { reg.forget($0); gone.with { $0 += 1 } }
        var shells: [Process] = []
        defer { server.stop(); shells.forEach { $0.terminate() }; try? FileManager.default.removeItem(atPath: dir) }

        func shell() throws -> Process {
            let sh = Process()
            sh.executableURL = URL(fileURLWithPath: "/bin/sh")
            sh.arguments = ["-c", "sleep 60 & sleep 60 & wait"]
            try sh.run(); shells.append(sh)
            return sh
        }
        func client(_ pid: pid_t) -> Int32 {                        // connected and registered
            guard var addr = UnixSocketServer.makeAddr(path) else { return -1 }
            let fd = socket(AF_UNIX, SOCK_STREAM, 0)
            _ = withUnsafePointer(to: &addr) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size)) } }
            let line = Array("{\"id\":1,\"method\":\"register\",\"params\":{\"pid\":\(pid)}}\n".utf8)
            _ = write(fd, line, line.count)
            return fd
        }
        func until(_ met: () -> Bool) async { for _ in 0..<100 where !met() { try? await Task.sleep(nanoseconds: 20_000_000) } }
        func answered(_ fd: Int32) async { var b = pollfd(fd: fd, events: Int16(POLLIN), revents: 0); await until { poll(&b, 1, 0) > 0 } }
        func alive(_ pids: [pid_t]) -> Int { pids.filter { kill($0, 0) == 0 }.count }

        do {
            try server.start()
            let long = try shell(), short = try shell()
            await until { ChildRegistry.descendants(of: long.processIdentifier).count >= 2 && ChildRegistry.descendants(of: short.processIdentifier).count >= 2 }
            let a = client(long.processIdentifier); await answered(a)
            let b = client(short.processIdentifier); await answered(b)
            var first = ChildRegistry.descendants(of: long.processIdentifier), second = ChildRegistry.descendants(of: short.processIdentifier)
            _ = reg.killAll(grace: 0.1); await until { alive(first + second) == 0 }
            check("kill switch covers every orchestrator there is", first.count >= 2 && second.count >= 2 && alive(first + second) == 0,
                  "alive=\(alive(first)),\(alive(second))")

            let long2 = try shell(), short2 = try shell()
            await until { ChildRegistry.descendants(of: long2.processIdentifier).count >= 2 && ChildRegistry.descendants(of: short2.processIdentifier).count >= 2 }
            let c = client(long2.processIdentifier); await answered(c)
            let d = client(short2.processIdentifier); await answered(d)
            close(d); await until { gone.value >= 1 }
            first = ChildRegistry.descendants(of: long2.processIdentifier); second = ChildRegistry.descendants(of: short2.processIdentifier)
            _ = reg.killAll(grace: 0.1); await until { alive(first) == 0 }
            check("one that leaves does not take the other's place", first.count >= 2 && alive(first) == 0, "alive=\(alive(first))")
            check("one that has left is no longer touched", second.count >= 2 && alive(second) == second.count, "alive=\(alive(second)) of \(second.count)")

            // Its request can still be waiting for the main thread when it leaves: it must not come back after it was forgotten.
            if let conn = last.value { reg.setOrchestrator(short2.processIdentifier, of: conn, isOpen: { conn.isOpen }) }
            _ = reg.killAll(grace: 0.1); try? await Task.sleep(nanoseconds: 200_000_000)
            check("a request that outlives its client registers nothing", alive(second) == second.count && last.value?.isOpen == false, "alive=\(alive(second))")
            for fd in [a, b, c] { close(fd) }
            for p in second { kill(p, SIGTERM) }
        } catch { check("kill switch covers every orchestrator there is", false, "\(error)") }
    }
}
