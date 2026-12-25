import Foundation

/// A child that may not cooperate: it can ignore SIGTERM, say nothing, stop reading, close its output and live on, or leave
/// its pipes to a child of its own. Nothing here waits past its deadline, and no thread is left reading afterwards.
enum Bounded {
    static let grace = 0.3

    /// SIGTERM, and SIGKILL after the grace for one that is still there. Does not wait.
    static func end(_ p: Process) {
        guard p.isRunning else { return }
        p.terminate()
        DispatchQueue.global().asyncAfter(deadline: .now() + grace) { if p.isRunning { kill(p.processIdentifier, SIGKILL) } }
    }

    static func msLeft(_ deadline: DispatchTime) -> Int {
        let now = DispatchTime.now().uptimeNanoseconds, until = deadline.uptimeNanoseconds
        return until > now ? Int((until - now) / 1_000_000) + 1 : 0
    }

    /// What can be read from `fds` within a few milliseconds: per entry, nil for nothing yet, empty for end of file.
    static func wait(_ fds: [Int32], by deadline: DispatchTime) -> [Data?] {
        var polled = fds.map { pollfd(fd: $0, events: Int16(POLLIN), revents: 0) }          // poll skips a negative one
        var got = [Data?](repeating: nil, count: fds.count)
        guard poll(&polled, nfds_t(polled.count), Int32(min(msLeft(deadline), 5))) > 0 else { return got }
        var buf = [UInt8](repeating: 0, count: 65_536)
        for i in polled.indices where polled[i].revents != 0 {
            let n = read(polled[i].fd, &buf, buf.count)
            if n >= 0 || errno != EINTR { got[i] = Data(buf[0..<max(n, 0)]) }
        }
        return got
    }

    /// True once all of `data` is written to the non-blocking `fd`, false if it cannot be, nil if there was no room in time.
    static func send(_ data: Data, to fd: Int32, by deadline: DispatchTime) -> Bool? {
        data.withUnsafeBytes { raw -> Bool? in
            var done = 0
            while done < raw.count {
                let n = write(fd, raw.baseAddress! + done, raw.count - done)
                if n > 0 { done += n; continue }
                if n < 0 && errno != EAGAIN && errno != EINTR { return false }
                if msLeft(deadline) == 0 { return nil }
                var p = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
                _ = poll(&p, 1, 5)
            }
            return true
        }
    }

    /// One process from start to end. nil: not finished in time, and it is being ended.
    static func run(_ command: [String], by deadline: DispatchTime, started: @Sendable (Process) -> Void) async throws
        -> (status: Int32, out: Data, err: Data)? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: command[0])
        p.arguments = Array(command.dropFirst())
        let out = Pipe(), err = Pipe()
        p.standardOutput = out; p.standardError = err
        // Not `waitUntilExit`: on a background thread it can miss the end and never return, and the call was never answered.
        let status = Locked<Int32?>(nil)
        p.terminationHandler = { p in status.with { $0 = p.terminationStatus } }
        try p.run()
        started(p)
        let result: (status: Int32, out: Data, err: Data)? = await withCheckedContinuation { c in
            DispatchQueue.global().async {
                var fds = [out.fileHandleForReading.fileDescriptor, err.fileHandleForReading.fileDescriptor]
                var data = [Data(), Data()]
                while true {
                    let ended = status.value                             // read first: what it wrote is in the pipe by now
                    let got = wait(fds, by: deadline)
                    for i in 0..<2 {
                        if let d = got[i] { if d.isEmpty { fds[i] = -1 } else { data[i].append(d) } }
                    }
                    if let ended, got.allSatisfy({ $0 == nil }) || fds == [-1, -1] {
                        return c.resume(returning: (ended, data[0], data[1]))
                    }
                    if msLeft(deadline) == 0 { return c.resume(returning: nil) }
                }
            }
        }
        if result == nil { end(p) }
        return result
    }
}
