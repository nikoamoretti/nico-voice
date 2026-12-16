import AppKit

/// Opens installed apps and web pages through NSWorkspace: no Apple Events (so no per-app Automation prompt), always in the
/// foreground, and only for bundles found in the applications folders. Opening an app grants no control over it: clicks, typing
/// and accessibility actions are checked on their own (Permissions.isAppAllowed).
enum AppLauncher {
    static let ignoredAppSubstrings = ["/.Trash/", "/DerivedData/", "/node_modules/", "/.git/", "/Volumes/", ".app/Contents/"]

    static func isUsableAppPath(_ path: String) -> Bool {
        guard path.hasSuffix(".app") else { return false }
        return !ignoredAppSubstrings.contains(where: path.contains)
    }

    /// Spotlight fallback: finds a top-level .app bundle anywhere indexed on this Mac (e.g. local dev builds or Homebrew Casks).
    static func spotlightBundleURL(for name: String) -> URL? {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: " .-_"))
        let cleaned = String(name.unicodeScalars.filter { allowed.contains($0) }).trimmingCharacters(in: .whitespaces)
        guard cleaned.count >= 2 else { return nil }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/mdfind")
        p.arguments = ["kMDItemContentType == \"com.apple.application-bundle\" && kMDItemFSName == \"\(cleaned)*.app\"cd"]
        let pipe = Pipe()
        p.standardOutput = pipe; p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { return nil }
        let kill = DispatchWorkItem { if p.isRunning { p.terminate() } }
        DispatchQueue.global().asyncAfter(deadline: .now() + 1.5, execute: kill)
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        kill.cancel()
        let low = cleaned.lowercased()
        let home = NSHomeDirectory() + "/"
        let hits = String(decoding: data, as: UTF8.self)
            .split(separator: "\n")
            .map { String($0).trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { isUsableAppPath($0) && FileManager.default.fileExists(atPath: $0) }
            .sorted { a, b in
                let na = URL(fileURLWithPath: a).deletingPathExtension().lastPathComponent.lowercased()
                let nb = URL(fileURLWithPath: b).deletingPathExtension().lastPathComponent.lowercased()
                let ea = na == low ? 0 : 1, eb = nb == low ? 0 : 1
                if ea != eb { return ea < eb }
                func tier(_ s: String) -> Int {
                    if s.hasPrefix("/Applications/") || s.hasPrefix("/System/Applications/") { return 0 }
                    if s.hasPrefix(home + "Applications/") { return 1 }
                    if s.hasPrefix(home) { return 2 }
                    return 3
                }
                let ta = tier(a), tb = tier(b)
                return ta != tb ? ta < tb : na.count < nb.count
            }
        return hits.first.map { URL(fileURLWithPath: $0) }
    }

    static func bundleURL(for name: String) -> URL? {
        for d in VocabularyBuilder.appDirs {
            guard let items = try? FileManager.default.contentsOfDirectory(atPath: d) else { continue }
            if let hit = items.first(where: { $0.hasSuffix(".app") && String($0.dropLast(4)).caseInsensitiveCompare(name) == .orderedSame }) {
                return URL(fileURLWithPath: d).appendingPathComponent(hit)
            }
        }
        // Also find apps pinned on the Dock (e.g. local dev builds outside /Applications) or currently running.
        if let hit = VocabularyBuilder.dockAppURLs().first(where: {
            $0.deletingPathExtension().lastPathComponent.caseInsensitiveCompare(name) == .orderedSame
        }) {
            return hit
        }
        for app in NSWorkspace.shared.runningApplications where app.activationPolicy == .regular {
            guard let url = app.bundleURL, url.pathExtension.lowercased() == "app" else { continue }
            let bundleName = url.deletingPathExtension().lastPathComponent
            if bundleName.caseInsensitiveCompare(name) == .orderedSame
                || (app.localizedName?.caseInsensitiveCompare(name) == .orderedSame) {
                return url
            }
        }
        return spotlightBundleURL(for: name)
    }

    static func open(name: String) async throws -> JObj {
        guard let url = bundleURL(for: name) else { throw RPCError.failed("\(name) is not installed") }
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = true
        do {
            let app = try await NSWorkspace.shared.openApplication(at: url, configuration: cfg)
            return JObj(["ok": true, "rung": 1, "output": app.localizedName ?? name, "pid": Int(app.processIdentifier)])
        } catch { throw RPCError.failed("could not open \(name): \(error.localizedDescription)") }
    }

    static func webURL(_ s: String) -> URL? {
        guard let u = URL(string: s), let scheme = u.scheme?.lowercased(), ["http", "https"].contains(scheme), u.host != nil else { return nil }
        return u
    }

    static func open(url s: String) throws -> JObj {
        guard let u = webURL(s) else { throw RPCError.invalid("only http(s) addresses can be opened") }
        guard NSWorkspace.shared.open(u) else { throw RPCError.failed("could not open \(u.host ?? s)") }
        return JObj(["ok": true, "rung": 1, "output": u.host ?? ""])
    }

    /// Hardware media keys: whatever is playing (Spotify, Music, a browser tab) answers, without scripting any app.
    static func mediaKey(_ name: String) throws -> JObj {
        let codes = ["play_pause": 16, "next": 17, "previous": 18]
        guard let code = codes[name] else { throw RPCError.invalid("key must be one of \(codes.keys.sorted())") }
        for down in [true, false] {
            let state = down ? 0xA : 0xB
            let e = NSEvent.otherEvent(with: .systemDefined, location: .zero, modifierFlags: NSEvent.ModifierFlags(rawValue: UInt(state << 8)),
                                       timestamp: 0, windowNumber: 0, context: nil, subtype: 8, data1: (code << 16) | (state << 8), data2: -1)
            e?.cgEvent?.post(tap: .cghidEventTap)
        }
        return JObj(["ok": true, "rung": 1, "action": name])
    }
}

/// A dedicated run loop for keyboard taps. The kill switch is an active tap: on the main run loop, any main-thread stall would
/// delay every keystroke on the Mac.
final class TapThread: @unchecked Sendable {
    static let shared = TapThread()
    private var loop: CFRunLoop!
    private init() {
        let ready = DispatchSemaphore(value: 0)
        let t = Thread { [unowned self] in
            self.loop = CFRunLoopGetCurrent()
            var ctx = CFRunLoopSourceContext()                       // keeps the loop alive before the first tap is added
            CFRunLoopAddSource(self.loop, CFRunLoopSourceCreate(nil, 0, &ctx), .commonModes)
            ready.signal()
            CFRunLoopRun()
        }
        t.name = "voiceos.taps"; t.qualityOfService = .userInteractive
        t.start(); ready.wait()
    }
    func add(_ src: CFRunLoopSource?) {
        CFRunLoopAddSource(loop, src, .commonModes); CFRunLoopWakeUp(loop)
    }
}
