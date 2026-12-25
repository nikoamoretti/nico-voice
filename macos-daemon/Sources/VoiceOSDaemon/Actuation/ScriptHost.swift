import Foundation

/// One `osascript` kept running for the orchestrator's own fixed scripts (`drivers/tabs.py`, `jxa.run` with `warm`): a new
/// process costs about 190 ms for one Chrome request, this one about 8. Never for a model's script: a script can change the
/// interpreter it runs in, and the next one would inherit it.
///
/// A request is a line {"id":n,"src":"…"} on stdin, the answer one line on stdout. It runs one script at a time. When it cannot
/// take one (busy, starting, gone) `run` answers nil and the caller starts a process as for any other script, so a browser
/// that does not answer never holds up the others. It ends on its own when stdin closes, so also when the daemon dies.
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
        var unread = Data()          // only the one call that has the child reads it
        var lastID = 0
        var ready = false, busy = false, stale = false
        let status = Locked<Int32?>(nil)       // set when it ends: `waitUntilExit` on a background thread can miss that and hang
    }

    private let source: String
    private let idleSeconds: Double
    private let spawned: @Sendable (Process) -> Void
    private let lock = NSLock()
    private var child: Child?
    private var idleEnd: DispatchWorkItem?
    private var failedAt = Date.distantPast

    init(idleSeconds: Double = 600, loop: String = ScriptHost.loop, spawned: @escaping @Sendable (Process) -> Void) {
        self.idleSeconds = idleSeconds; self.source = loop; self.spawned = spawned
    }

    private func locked<T>(_ work: () -> T) -> T { lock.lock(); defer { lock.unlock() }; return work() }

    var pid: pid_t? { locked { child?.process.processIdentifier } }

    /// The script's value. nil: it was not run here, start a process for it. Throws as a process of its own would have failed.
    /// `stillWanted` is asked once the child is taken, so a stop either sees it busy and ends it, or is seen here.
    func run(_ script: String, timeoutMs: Int, stillWanted: @Sendable () -> Bool) async throws -> String? {
        let taken: Child? = locked {
            if let c = child, c.ready, !c.process.isRunning { child = nil }
            guard let c = child else { start(); return nil }
            guard c.ready, !c.busy else { return nil }
            c.busy = true; idleEnd?.cancel()
            return c
        }
        guard let c = taken else { return nil }
        guard stillWanted() else { release(c); return nil }
        c.lastID += 1
        do { try c.input.fileHandleForWriting.write(contentsOf: Self.request(c.lastID, script)) } catch { end(c); return nil }
        let timedOut = Locked<Bool>(false)
        let kill = DispatchWorkItem { timedOut.with { $0 = true }; c.process.terminate() }
        DispatchQueue.global().asyncAfter(deadline: .now() + .milliseconds(timeoutMs), execute: kill)
        let answer = await Self.answer(c, id: c.lastID)
        kill.cancel()
        guard let answer else {                                   // ended mid-script: timed out, stopped or crashed
            end(c)
            for _ in 0..<100 where c.status.value == nil { try? await Task.sleep(nanoseconds: 10_000_000) }
            throw RPCError.failed("osascript exit \(c.status.value ?? 15): ")
        }
        if timedOut.value { end(c) } else { release(c) }
        if let err = answer.err { throw RPCError.failed("osascript exit 1: \(err.prefix(400))") }
        return answer.out ?? ""
    }

    /// A takeover: a script running here is ended, as its own process would be. `idleToo`: the kill switch and the daemon
    /// leaving end the child whatever it is doing, so no later call is written to one that is dying.
    func cancel(idleToo: Bool) {
        let taken: Child? = locked {
            guard let c = child, idleToo || c.busy || !c.ready else { return nil }
            child = nil
            return c
        }
        if let taken { end(taken) }
    }

    /// An app quit: what the child knew of it may be out of date. The next call gets a new one.
    func retire() {
        let idle: Child? = locked {
            guard let c = child else { return nil }
            c.stale = true
            if c.busy || !c.ready { return nil }
            child = nil
            return c
        }
        if let idle { end(idle) }
    }

    private func release(_ c: Child) {
        let stale = locked { () -> Bool in
            c.busy = false
            guard child === c else { return c.stale }
            if c.stale { child = nil } else { expire(c) }
            return c.stale
        }
        if stale { end(c) }
    }

    private func expire(_ c: Child) {                             // under the lock
        idleEnd?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            let idle = self.locked { () -> Bool in
                guard self.child === c, !c.busy else { return false }
                self.child = nil
                return true
            }
            if idle { self.end(c) }
        }
        idleEnd = work
        DispatchQueue.global().asyncAfter(deadline: .now() + idleSeconds, execute: work)
    }

    /// Whoever ends a child because it is idle takes it off offer in the same step as finding it idle (`child = nil` under the
    /// lock): otherwise `run` can claim it in between, and a browser command that has just begun is killed.
    private func end(_ c: Child) {
        locked { if child === c { child = nil } }
        if c.process.isRunning { c.process.terminate() }
    }

    private func start() {                                        // under the lock
        guard Date().timeIntervalSince(failedAt) > 60 else { return }
        let c = Child()
        c.process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        c.process.arguments = ["-l", "JavaScript", "-e", source]
        c.process.standardInput = c.input; c.process.standardOutput = c.output; c.process.standardError = FileHandle.nullDevice
        c.process.terminationHandler = { p in c.status.with { $0 = p.terminationStatus } }
        do { try c.process.run() } catch { failedAt = Date(); return }
        child = c
        spawned(c.process)
        DispatchQueue.global().async { [self] in
            let kill = DispatchWorkItem { c.process.terminate() }
            DispatchQueue.global().asyncAfter(deadline: .now() + 5, execute: kill)
            let hello = (try? c.input.fileHandleForWriting.write(contentsOf: Self.request(0, "'ready'"))) != nil && Self.read(c, id: 0)?.out == "ready"
            kill.cancel()
            if hello {
                locked { c.ready = true; if child === c { expire(c) } }
            } else {
                locked { if child === c { failedAt = Date() } }      // a child that was stopped is not a failure to start
                end(c)
            }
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

    private static func answer(_ c: Child, id: Int) async -> (out: String?, err: String?)? {
        await withCheckedContinuation { done in
            DispatchQueue.global().async { done.resume(returning: read(c, id: id)) }
        }
    }

    /// The answer to request `id`, skipping any other; nil when the child is gone.
    private static func read(_ c: Child, id: Int) -> (out: String?, err: String?)? {
        var line = Data()
        while true {
            var chunk = c.unread.isEmpty ? c.output.fileHandleForReading.availableData : c.unread
            c.unread = Data()
            if chunk.isEmpty { return nil }
            guard let nl = chunk.firstIndex(of: 0x0a) else { line.append(chunk); continue }
            line.append(chunk[chunk.startIndex..<nl])
            chunk.removeSubrange(chunk.startIndex...nl)
            c.unread = Data(chunk)
            if let a = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any], a["id"] as? Int == id {
                return (a["out"] as? String, a["err"] as? String)
            }
            line = Data()
        }
    }
}
