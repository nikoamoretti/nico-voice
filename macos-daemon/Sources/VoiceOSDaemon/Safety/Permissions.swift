import Foundation
import AppKit

/// Host-side view of config/permissions.yaml. Parses the small YAML subset the file uses
/// (top-level maps, one nested map level, scalar values and "- item" lists). No dependencies.
struct Permissions: Sendable {
    var flags: [String: Bool] = [:]
    var lists: [String: [String]] = [:]
    var scalars: [String: String] = [:]

    var allowedApps: [String] { lists["allowed_apps"] ?? [] }
    var deniedPaths: [String] { (lists["denied_paths"] ?? []).map(expandTilde) }
    var allowedPaths: [String] { (lists["allowed_paths"] ?? []).map(expandTilde) }
    var deniedApps: [String] { lists["denied_apps"] ?? [] }
    var deniedBundleIds: [String] { lists["denied_bundle_ids"] ?? [] }
    /// Any app but `denied_apps` may be controlled. Only when the file says so and names those apps; anything else is strict.
    var interactive: Bool { scalars["policy_mode"] == "interactive" && !deniedApps.isEmpty }
    var killDoubleTapMs: Int { Int(scalars["safety.kill_switch_double_escape_ms"] ?? "") ?? 300 }
    var privateSkylight: Bool { flags["feature_flags.enable_private_skylight"] ?? false }
    var screenCapture: Bool { flags["feature_flags.enable_screen_capture"] ?? false }
    var hidActuation: Bool { flags["feature_flags.enable_hid_actuation"] ?? false }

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

    /// "/System/Applications/Passwords.app" and "passwords" are the same app.
    private static func appKey(_ name: String) -> String {
        var k = (name.trimmingCharacters(in: .whitespaces) as NSString).lastPathComponent.lowercased()
        if k.hasSuffix(".app") { k = String(k.dropLast(4)) }
        return k
    }

    /// `name` is an app name, a bundle path or a bundle id. Password stores are refused in every mode.
    func isAppDenied(_ name: String) -> Bool {
        let k = Self.appKey(name)
        return deniedApps.contains { let d = Self.appKey($0); return k == d || k.hasPrefix(d + " ") }
            || deniedBundleIds.contains { k.hasPrefix($0.lowercased()) }
    }

    /// Every name a running app goes by: the displayed one is localised, the bundle's file name and id are not.
    private static func names(of app: NSRunningApplication) -> [String] {
        [app.localizedName, app.bundleIdentifier, app.bundleURL?.lastPathComponent, app.executableURL?.lastPathComponent].compactMap { $0 }
    }

    func isAppDenied(_ app: NSRunningApplication) -> Bool { Self.names(of: app).contains { isAppDenied($0) } }

    func isAppAllowed(_ name: String) -> Bool {
        if isAppDenied(name) { return false }
        return interactive || allowedApps.contains { $0.caseInsensitiveCompare(name) == .orderedSame }
    }

    func isAppAllowed(_ app: NSRunningApplication) -> Bool {
        if isAppDenied(app) { return false }
        return interactive || allowedApps.contains { $0.caseInsensitiveCompare(app.localizedName ?? "") == .orderedSame }
    }

    private static let quoted = try! NSRegularExpression(pattern: #"'([^'\n]{2,120})'|"([^"\n]{2,120})\"|`([^`\n]{2,120})`"#)
    private static let escape = try! NSRegularExpression(pattern: #"\\u\{([0-9a-fA-F]{1,6})\}|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})"#)

    /// "Passw\u006frds" is "Passwords" to the script engine.
    private static func unescapeJS(_ s: String) -> String {
        let out = NSMutableString(string: s)
        for m in escape.matches(in: s, range: NSRange(location: 0, length: out.length)).reversed() {
            for g in 1...3 where m.range(at: g).location != NSNotFound {
                if let v = UInt32((s as NSString).substring(with: m.range(at: g)), radix: 16), let u = Unicode.Scalar(v) {
                    out.replaceCharacters(in: m.range, with: String(u))
                }
            }
        }
        return out as String
    }

    /// An absolute root ("/etc", "/system") has to start a path of its own: "src/system/" is a project folder.
    private static func names(root: String, in text: String) -> Bool {
        let before = root.hasPrefix("/") ? #"(?<![\w.~-])"# : ""
        return text.range(of: before + NSRegularExpression.escapedPattern(for: root) + #"(?![\w-])"#, options: .regularExpression) != nil
    }

    /// A script can reach an app by name, id or path, directly or through System Events: look at every quoted string.
    /// Only the app's own name or bundle id counts, so a note titled "Bitwarden renewal due" is left alone.
    func deniedAppMentioned(_ source: String) -> String? {
        let text = Self.unescapeJS(source)
        let ns = text as NSString
        for m in Self.quoted.matches(in: text, range: NSRange(location: 0, length: ns.length)) {
            guard let r = (1...3).map({ m.range(at: $0) }).first(where: { $0.location != NSNotFound }) else { continue }
            let q = ns.substring(with: r), k = Self.appKey(q)
            let named = deniedApps.contains {
                let d = Self.appKey($0)
                return k == d || (k.hasPrefix(d + " ") && k.dropFirst(d.count + 1).first?.isNumber == true)
            }
            let byId = k.contains(".") && !k.contains(" ") && deniedBundleIds.contains { k.hasPrefix($0.lowercased()) }
            if named || byId { return q }
        }
        return nil
    }

    /// True when `path` (after ~ expansion and symlink resolution) sits under a denied root.
    func isPathDenied(_ path: String) -> Bool {
        let resolved = URL(fileURLWithPath: expandTilde(path)).resolvingSymlinksInPath().path
        let low = resolved.lowercased()                              // the Mac's file system ignores case
        for d in deniedPaths {
            let dr = URL(fileURLWithPath: d).resolvingSymlinksInPath().path.lowercased()
            if low == dr || low.hasPrefix(dr + "/") || Self.names(root: d.lowercased(), in: path.lowercased()) { return true }
        }
        return false
    }

    /// Scan free text (scripts) for references to denied locations.
    func mentionsDeniedPath(_ text: String) -> String? {
        let low = Self.unescapeJS(text).lowercased()
        let t = low.replacingOccurrences(of: "${home}", with: "~").replacingOccurrences(of: "$home", with: "~")
            .replacingOccurrences(of: NSHomeDirectory().lowercased(), with: "~")
        for d in lists["denied_paths"] ?? [] {
            if Self.names(root: d.lowercased(), in: t) || Self.names(root: expandTilde(d).lowercased(), in: low) { return d }
        }
        return nil
    }
}
