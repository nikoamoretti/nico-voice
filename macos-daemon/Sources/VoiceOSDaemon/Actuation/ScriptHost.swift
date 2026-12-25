import Foundation

/// One `osascript` kept running for the orchestrator's own fixed scripts (`drivers/tabs.py`, `jxa.run` with `warm`): a new
/// process costs about 190 ms for one Chrome request, this one about 8. Never for a model's script: a script can change the
/// interpreter it runs in, and the next one would inherit it.
///
/// A request is a line {"id":n,"src":"…"} on stdin, the answer one line on stdout. It runs one script at a time. When it cannot
/// take one (busy, gone, will not start) `run` answers nil and the caller starts a process as for any other script, so a browser
/// that does not answer never holds up the others. It ends on its own when stdin closes, so also when the daemon dies.
///
/// The child is absent, idle or claimed by one call. Every change happens under the lock:
///   claim    absent or idle -> claimed (an absent one is started; a claimed one is left alone and `run` answers nil)
///   release  claimed -> idle, after a script that succeeded
///   drop     -> absent: its own call's timeout, a script that failed, a child that ended, `stop`
/// A kept osascript reaches an app that quit and started again (tried with System Events), so nothing else ends it: no idle
/// timer, no watching of apps.
final class ScriptHost: @unchecked Sendable {
    /// Requests are ASCII (everything else is escaped), so a chunk of input never ends inside a character. A failure reads as
    /// osascript's own stderr would.
    static let loop = #"""
    ObjC.import('Foundation');
    function run(){
      var i=$.NSFileHandle.fileHandleWithStandardInput, o=$.NSFileHandle.fileHandleWithStandardOutput, buf='';
      while(true){
        var d=i.availableData; if(d.length==0) return;           // the daemon is gone. length is a string here: "0" is truthy
        buf+=ObjC.unwrap($.NSString.alloc.initWithDataEncoding(d,$.NSASCIIStringEncoding));
        for(var k;(k=buf.indexOf('\n'))>=0;){
          var q=JSON.parse(buf.slice(0,k)), a={id:q.id}; buf=buf.slice(k+1);
          try{var r=(0,eval)(q.src); a.out=r===undefined?'':String(r)}
          catch(e){a.err='execution error: Error: '+e+' ('+(e.errorNumber===undefined?-2700:e.errorNumber)+')\n'}
          o.writeData($(JSON.stringify(a)+'\n').dataUsingEncoding($.NSUTF8StringEncoding));
        }
      }
    }
    """#

    private final class Child: @unchecked Sendable {
        let process = Process()
        let input = Pipe(), output = Pipe()
        var unread = Data()          // this and the two below: only the call that has claimed the child
        var lastID = 0
        var greeted = false
        var claimed = true           // this and the two below: under the lock
        var waiting = 0              // the request a timeout may still end it for
        var stopped = false
        let status = Locked<Int32?>(nil)       // set when it ends: `waitUntilExit` on a background thread can miss that and hang
    }

    private enum Reply { case notSent, gone, answer(out: String?, err: String?) }

    private let source: String
    private let spawned: @Sendable (Process) -> Void
    private let lock = NSLock()
    private var child: Child?
    private var failedAt = Date.distantPast

    init(loop: String = ScriptHost.loop, spawned: @escaping @Sendable (Process) -> Void) {
        self.source = loop; self.spawned = spawned
    }

    private func locked<T>(_ work: () -> T) -> T { lock.lock(); defer { lock.unlock() }; return work() }

    var pid: pid_t? { locked { child?.process.processIdentifier } }

    /// The script's value. nil: it was not sent here, start a process for it. Throws as a process of its own would have failed.
    /// `stillWanted` is asked once the child is claimed, so a stop either finds it claimed and ends it, or is seen here.
    func run(_ script: String, timeoutMs: Int, stillWanted: @Sendable () -> Bool) async throws -> String? {
        guard let c = claim() else { return nil }
        if !c.greeted {
            guard case .answer("ready", _) = await ask(c, "'ready'", timeoutMs: 5000) else {
                let stopped = locked { () -> Bool in
                    if !c.stopped { failedAt = Date() }          // a child that was stopped is not a failure to start
                    return c.stopped
                }
                end(c)
                if stopped { throw RPCError.failed("osascript exit 15: ") }
                return nil
            }
            c.greeted = true
        }
        guard stillWanted() else { release(c); return nil }
        switch await ask(c, script, timeoutMs: timeoutMs) {
        case .notSent:                                       // it ended while idle, unless we stopped it
            end(c)
            if locked({ c.stopped }) { throw RPCError.failed("osascript exit 15: ") }
            return nil
        case .gone:                                          // ended mid-script: timed out, stopped or crashed
            end(c)
            for _ in 0..<100 where c.status.value == nil { try? await Task.sleep(nanoseconds: 10_000_000) }
            throw RPCError.failed("osascript exit \(c.status.value ?? 15): ")
        case .answer(let out, let err):
            // After a failure the next call gets a new child: nothing it holds (a refusal by macOS, a half-made value) lasts.
            if let err { end(c); throw RPCError.failed("osascript exit 1: \(err.prefix(400))") }
            release(c)
            return out ?? ""
        }
    }

    /// A takeover: a script running here is ended, as its own process would be. `idleToo`: the kill switch and the daemon
    /// leaving end the child whatever it is doing, so no later call is written to one that is dying.
    func stop(idleToo: Bool) {
        let taken: Child? = locked {
            guard let c = child, idleToo || c.claimed else { return nil }
            c.stopped = true
            child = nil
            return c
        }
        if let taken { terminate(taken) }
    }

    private func claim() -> Child? {
        locked {
            if let c = child, !c.claimed, !c.process.isRunning { child = nil }          // it died while idle
            if let c = child {
                if c.claimed { return nil }
                c.claimed = true
                return c
            }
            return start()
        }
    }

    private func start() -> Child? {                              // under the lock, so no child is on offer before it runs
        guard Date().timeIntervalSince(failedAt) > 60 else { return nil }
        let c = Child()
        c.process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        c.process.arguments = ["-l", "JavaScript", "-e", source]
        c.process.standardInput = c.input; c.process.standardOutput = c.output; c.process.standardError = FileHandle.nullDevice
        c.process.terminationHandler = { p in c.status.with { $0 = p.terminationStatus } }
        do { try c.process.run() } catch { failedAt = Date(); return nil }
        child = c
        spawned(c.process)
        return c
    }

    private func release(_ c: Child) { locked { c.claimed = false } }

    private func end(_ c: Child) {
        locked { if child === c { child = nil } }
        terminate(c)
    }

    private func terminate(_ c: Child) { if c.process.isRunning { c.process.terminate() } }

    /// One request and its answer. The timeout ends the child only while this very request is still unanswered: a timer that
    /// fires as the answer arrives must not end the child under the next command.
    private func ask(_ c: Child, _ script: String, timeoutMs: Int) async -> Reply {
        c.lastID += 1
        let id = c.lastID
        locked { c.waiting = id }
        defer { locked { c.waiting = 0 } }
        do { try c.input.fileHandleForWriting.write(contentsOf: Self.request(id, script)) } catch { return .notSent }
        let timeout = DispatchWorkItem { [weak self] in
            guard let self else { return }
            let late = self.locked { () -> Bool in
                guard c.waiting == id else { return false }
                if self.child === c { self.child = nil }
                return true
            }
            if late { self.terminate(c) }
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + .milliseconds(timeoutMs), execute: timeout)
        defer { timeout.cancel() }
        return await withCheckedContinuation { done in
            DispatchQueue.global().async { done.resume(returning: Self.read(c, id: id)) }
        }
    }

    private static func request(_ id: Int, _ script: String) -> Data {
        var s = "{\"id\":\(id),\"src\":\""
        for u in script.utf16 {
            if u >= 0x20 && u < 0x7f && u != 0x22 && u != 0x5c { s.unicodeScalars.append(Unicode.Scalar(UInt8(u))) }
            else { s += String(format: "\\u%04x", u) }
        }
        return Data((s + "\"}\n").utf8)
    }

    /// The answer to request `id`, skipping any other; `gone` when the child has ended.
    private static func read(_ c: Child, id: Int) -> Reply {
        var line = Data()
        while true {
            var chunk = c.unread.isEmpty ? c.output.fileHandleForReading.availableData : c.unread
            c.unread = Data()
            if chunk.isEmpty { return .gone }
            guard let nl = chunk.firstIndex(of: 0x0a) else { line.append(chunk); continue }
            line.append(chunk[chunk.startIndex..<nl])
            chunk.removeSubrange(chunk.startIndex...nl)
            c.unread = Data(chunk)
            if let a = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any], a["id"] as? Int == id {
                return .answer(out: a["out"] as? String, err: a["err"] as? String)
            }
            line = Data()
        }
    }
}
