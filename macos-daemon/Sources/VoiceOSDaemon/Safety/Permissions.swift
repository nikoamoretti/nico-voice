import Foundation

/// Host-side view of config/permissions.yaml. Parses the small YAML subset the file uses
/// (top-level maps, one nested map level, scalar values and "- item" lists). No dependencies.
struct Permissions: Sendable {
    var flags: [String: Bool] = [:]
    var lists: [String: [String]] = [:]
    var scalars: [String: String] = [:]

    var allowedApps: [String] { lists["allowed_apps"] ?? [] }
    var deniedPaths: [String] { (lists["denied_paths"] ?? []).map(expandTilde) }
    var allowedPaths: [String] { (lists["allowed_paths"] ?? []).map(expandTilde) }
    var killDoubleTapMs: Int { Int(scalars["safety.kill_switch_double_escape_ms"] ?? "") ?? 300 }
    var privateSkylight: Bool { flags["feature_flags.enable_private_skylight"] ?? false }

    static func load(from path: String) -> Permissions {
        var p = Permissions()
        guard let text = try? String(contentsOfFile: path, encoding: .utf8) else {
            log("permissions file missing at \(path); using deny-by-default")
            return p
        }
        var top = "", sub = ""
        for raw in text.split(separator: "\n", omittingEmptySubsequences: false) {
            var line = String(raw)
            if let r = line.range(of: " #") { line = String(line[..<r.lowerBound]) }
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty || trimmed.hasPrefix("#") { continue }
            let indent = line.prefix { $0 == " " }.count
            if trimmed.hasPrefix("- ") {
                let item = unquote(String(trimmed.dropFirst(2)))
                let key = indent > 2 && !sub.isEmpty ? "\(top).\(sub)" : top
                p.lists[key, default: []].append(item)
                continue
            }
            guard let colon = trimmed.firstIndex(of: ":") else { continue }
            let key = String(trimmed[..<colon])
            let value = trimmed[trimmed.index(after: colon)...].trimmingCharacters(in: .whitespaces)
            if indent == 0 {
                top = key; sub = ""
                if !value.isEmpty { p.scalars[key] = unquote(value) }
            } else if value.isEmpty {
                sub = key
            } else {
                let full = "\(top).\(key)"
                p.scalars[full] = unquote(value)
                if value == "true" || value == "false" { p.flags[full] = (value == "true") }
            }
        }
        return p
    }

    private static func unquote(_ s: String) -> String {
        var t = s.trimmingCharacters(in: .whitespaces)
        if t.count >= 2, (t.hasPrefix("\"") && t.hasSuffix("\"")) || (t.hasPrefix("'") && t.hasSuffix("'")) {
            t = String(t.dropFirst().dropLast())
        }
        return t
    }

    func isAppAllowed(_ name: String) -> Bool {
        allowedApps.contains { $0.caseInsensitiveCompare(name) == .orderedSame }
    }

    /// True when `path` (after ~ expansion and symlink resolution) sits under a denied root.
    func isPathDenied(_ path: String) -> Bool {
        let resolved = URL(fileURLWithPath: expandTilde(path)).resolvingSymlinksInPath().path
        for d in deniedPaths {
            let dr = URL(fileURLWithPath: d).resolvingSymlinksInPath().path
            if resolved == dr || resolved.hasPrefix(dr + "/") || path.contains(d) { return true }
        }
        return false
    }

    /// Scan free text (scripts) for references to denied locations.
    func mentionsDeniedPath(_ text: String) -> String? {
        let t = text.replacingOccurrences(of: NSHomeDirectory(), with: "~")
        for d in lists["denied_paths"] ?? [] {
            if t.contains(d) || text.contains(expandTilde(d)) { return d }
        }
        return nil
    }
}
