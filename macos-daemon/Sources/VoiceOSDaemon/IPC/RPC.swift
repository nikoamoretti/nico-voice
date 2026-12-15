import Foundation

/// A JSON object crossing concurrency domains. Values are plain JSON types only.
struct JObj: @unchecked Sendable {
    var d: [String: Any]
    init(_ d: [String: Any] = [:]) { self.d = d }
    subscript(_ k: String) -> Any? { d[k] }
    func string(_ k: String) -> String? { d[k] as? String }
    func int(_ k: String) -> Int? { (d[k] as? NSNumber)?.intValue }
    func double(_ k: String) -> Double? { (d[k] as? NSNumber)?.doubleValue }
    func bool(_ k: String) -> Bool? {
        if let n = d[k] as? NSNumber { return n.boolValue }
        return nil
    }
    func obj(_ k: String) -> JObj? { (d[k] as? [String: Any]).map(JObj.init) }
}

struct RPCError: Error, Sendable {
    let code: Int
    let message: String
    static func invalid(_ m: String) -> RPCError { .init(code: -32602, message: m) }
    static func denied(_ m: String) -> RPCError { .init(code: -32001, message: m) }
    static func failed(_ m: String) -> RPCError { .init(code: -32000, message: m) }
    static func takenOver() -> RPCError { .init(code: -32003, message: "cancelled: the user took over the mouse") }
    static func paused() -> RPCError { .init(code: -32002, message: "paused by kill switch; call system.resume") }
}

/// Small lock-protected box. All mutation goes through `with`.
final class Locked<T>: @unchecked Sendable {
    private var v: T
    private let lock = NSLock()
    init(_ v: T) { self.v = v }
    func with<R>(_ f: (inout T) -> R) -> R {
        lock.lock(); defer { lock.unlock() }
        return f(&v)
    }
    var value: T {
        lock.lock(); defer { lock.unlock() }
        return v
    }
}

func nowMs() -> Double { Date().timeIntervalSince1970 * 1000 }

func expandTilde(_ p: String) -> String {
    (p as NSString).expandingTildeInPath
}

func log(_ s: String) {
    FileHandle.standardError.write(Data("[voiceos] \(s)\n".utf8))
}
