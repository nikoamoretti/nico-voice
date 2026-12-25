import Foundation
import Darwin

/// Owner-only (0600) Unix domain socket speaking newline-delimited JSON-RPC 2.0.
/// There is deliberately no TCP/WebSocket listener anywhere in this daemon.
final class UnixSocketServer: @unchecked Sendable {
    typealias Handler = @MainActor @Sendable (String, JObj, Connection) async throws -> JObj

    final class Connection: @unchecked Sendable {
        let fd: Int32
        private let writeLock = NSLock()
        private let topicSet = Locked<Set<String>>([])
        private let leaving = Locked<Bool>(false)         // its own lock: writeLock can be held by a write to a client that reads slowly
        private var closed = false                        // guarded by writeLock: a queued write must never reach a reused fd
        private let outbox = DispatchQueue(label: "voiceos.ipc.outbox")
        private let backlog = Locked<Int>(0)
        static let maxAudioBacklog = 100, maxBacklog = 2000
        init(fd: Int32) { self.fd = fd }
        var isOpen: Bool { !leaving.value }

        func subscribe(_ topics: [String]) { topicSet.with { $0.formUnion(topics) } }
        func isSubscribed(_ topic: String) -> Bool { topicSet.value.contains(topic) }

        func send(_ obj: [String: Any]) {
            guard JSONSerialization.isValidJSONObject(obj),
                  var data = try? JSONSerialization.data(withJSONObject: obj, options: [.withoutEscapingSlashes]) else { return }
            data.append(0x0A)
            writeLock.lock(); defer { writeLock.unlock() }
            if closed { return }
            data.withUnsafeBytes { raw in
                var off = 0
                while off < raw.count {
                    let n = Darwin.write(fd, raw.baseAddress! + off, raw.count - off)
                    if n <= 0 { if errno == EINTR || errno == EAGAIN { continue }; return }
                    off += n
                }
            }
        }

        /// A notification, queued so that a client which stops reading can never block the sender (the main thread and
        /// the audio tap broadcast). Audio is dropped first; a client thousands of messages behind loses the rest.
        func post(_ topic: String, _ obj: UncheckedBox<[String: Any]>) {
            let audio = topic.hasSuffix("_chunk") || topic == "audio.frame"
            let take = backlog.with { n -> Bool in
                if n >= (audio ? Self.maxAudioBacklog : Self.maxBacklog) { return false }
                n += 1; return true
            }
            if take { outbox.async { [self] in send(obj.v); backlog.with { $0 -= 1 } } }
        }

        /// An answer, written by the outbox: a client that reads slowly, or a large screenshot, never holds the main thread up.
        func reply(_ obj: [String: Any]) {
            let box = UncheckedBox(obj)
            outbox.async { [self] in send(box.v) }
        }

        func shut() {
            leaving.with { $0 = true }
            shutdown(fd, SHUT_RDWR)                       // releases a write blocked on a client that stopped reading
            writeLock.lock(); defer { writeLock.unlock() }
            if !closed { closed = true; close(fd) }
        }
    }

    let path: String
    var onDisconnect: (@Sendable (Connection) -> Void)?
    private let handler: Handler
    private var listenFD: Int32 = -1
    private let connections = Locked<[Int32: Connection]>([:])
    private static let maxLine = 1 << 20

    init(path: String, handler: @escaping Handler) {
        self.path = path
        self.handler = handler
    }

    static func makeAddr(_ path: String) -> sockaddr_un? {
        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8CString)
        guard bytes.count <= MemoryLayout.size(ofValue: addr.sun_path) else { return nil }
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            for (i, b) in bytes.enumerated() { raw[i] = UInt8(bitPattern: b) }
        }
        return addr
    }

    private static func isLive(path: String) -> Bool {
        guard var addr = makeAddr(path) else { return false }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        let rc = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        return rc == 0
    }

    func start() throws {
        let dir = (path as NSString).deletingLastPathComponent
        try FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        chmod(dir, 0o700)
        if FileManager.default.fileExists(atPath: path) {
            if Self.isLive(path: path) { throw RPCError.failed("another daemon already listens on \(path)") }
            unlink(path)
        }
        guard var addr = Self.makeAddr(path) else { throw RPCError.failed("socket path too long") }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw RPCError.failed("socket() failed errno=\(errno)") }
        let old = umask(0o177)  // socket is created 0600 from the start, no race window
        let rc = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        umask(old)
        guard rc == 0 else { close(fd); throw RPCError.failed("bind failed errno=\(errno)") }
        chmod(path, 0o600)
        guard listen(fd, 16) == 0 else { close(fd); throw RPCError.failed("listen failed") }
        listenFD = fd
        let lfd = fd
        Thread.detachNewThread { [self] in self.acceptLoop(lfd) }
    }

    func stop() {
        if listenFD >= 0 { close(listenFD); listenFD = -1 }
        connections.with { c in for (_, v) in c { v.shut() }; c.removeAll() }
        unlink(path)
    }

    private func acceptLoop(_ lfd: Int32) {
        while true {
            let cfd = accept(lfd, nil, nil)
            if cfd < 0 {
                if errno == EBADF || errno == EINVAL { return }       // stop() closed the listener
                if errno != EINTR { log("accept failed errno=\(errno)"); usleep(100_000) }
                continue
            }
            var one: Int32 = 1
            setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &one, socklen_t(MemoryLayout<Int32>.size))
            var uid: uid_t = 0, gid: gid_t = 0
            guard getpeereid(cfd, &uid, &gid) == 0, uid == getuid() else { close(cfd); continue }
            let conn = Connection(fd: cfd)
            connections.with { $0[cfd] = conn }
            Thread.detachNewThread { [self] in self.readLoop(conn) }
        }
    }

    private func readLoop(_ conn: Connection) {
        var buf = Data()                                  // the start of a line not yet ended: there is no newline in it
        var chunk = [UInt8](repeating: 0, count: 65536)
        while true {
            let n = read(conn.fd, &chunk, chunk.count)
            if n < 0 && errno == EINTR { continue }
            if n <= 0 { break }
            // Only what has just arrived is searched. A read brings 8 KB at most, and searching all that is kept after each
            // one made a long line cost its square.
            var start = 0
            chunk.withUnsafeBufferPointer { raw in
                let bytes = raw.baseAddress!
                while let hit = memchr(bytes + start, 0x0A, n - start) {
                    let nl = UnsafeRawPointer(bytes).distance(to: UnsafeRawPointer(hit))
                    buf.append(bytes + start, count: nl - start)
                    if !buf.isEmpty { begin(buf, conn) }
                    buf = Data()
                    start = nl + 1
                }
                buf.append(bytes + start, count: n - start)
            }
            if start == 0 && buf.count > Self.maxLine { break }   // too long, and these bytes did not end it
        }
        connections.with { _ = $0.removeValue(forKey: conn.fd) }
        conn.shut()
        onDisconnect?(conn)
    }

    /// Read on the connection's own thread, begun on the main actor: a client's requests start in the order it sent them. An
    /// earlier "running" must never land after the question that followed it. One that waits does not hold up the next.
    private func begin(_ line: Data, _ conn: Connection) {
        guard let any = try? JSONSerialization.jsonObject(with: line),
              let req = any as? [String: Any], let method = req["method"] as? String else {
            conn.reply(["jsonrpc": "2.0", "id": NSNull(), "error": ["code": -32700, "message": "parse error"]])
            return
        }
        let id = req["id"].map { UncheckedBox($0) }
        let params = JObj((req["params"] as? [String: Any]) ?? [:])
        let handler = self.handler
        Task { @MainActor in
            do {
                let result = try await handler(method, params, conn)
                if let id { conn.reply(["jsonrpc": "2.0", "id": id.v, "result": result.d]) }
            } catch let e as RPCError {
                if let id { conn.reply(["jsonrpc": "2.0", "id": id.v, "error": ["code": e.code, "message": e.message]]) }
            } catch {
                if let id { conn.reply(["jsonrpc": "2.0", "id": id.v, "error": ["code": -32603, "message": "\(error)"]]) }
            }
        }
    }

    /// Push a JSON-RPC notification to every connection subscribed to `topic`.
    func broadcast(topic: String, params: [String: Any]) {
        let all = connections.value.values.filter { $0.isSubscribed(topic) }
        guard !all.isEmpty else { return }
        let msg: [String: Any] = ["jsonrpc": "2.0", "method": topic, "params": params]
        let box = UncheckedBox(msg)
        for c in all { c.post(topic, box) }
    }

    func hasSubscribers(_ topic: String) -> Bool {
        connections.value.values.contains { $0.isSubscribed(topic) }
    }
}
