import Foundation
import FluidAudio

/// Builds the decode-time custom vocabulary: installed macOS apps plus the command words in config/aliases.yaml.
/// FluidAudio's v3 TDT decoder biases these terms on the joint's top-K logits (no separate CTC model).
enum VocabularyBuilder {
    static let appDirs = ["/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
                          "/System/Library/CoreServices", NSHomeDirectory() + "/Applications"]
    /// Words that must always decode correctly even when no app bundle carries them.
    static let pinned = ["Chrome", "Google Chrome", "Cursor", "Terminal", "Finder", "Slack", "VS Code", "Visual Studio Code",
                         "confirm", "undo last", "Safari", "Notes", "Calendar", "Xcode", "iTerm", "Spotify", "Obsidian"]

    static func dockAppURLs() -> [URL] {
        let plist = NSHomeDirectory() + "/Library/Preferences/com.apple.dock.plist"
        guard let data = FileManager.default.contents(atPath: plist),
              let root = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
              let items = root["persistent-apps"] as? [[String: Any]] else { return [] }
        var urls: [URL] = []
        for item in items {
            guard let tile = item["tile-data"] as? [String: Any],
                  let file = tile["file-data"] as? [String: Any],
                  let raw = file["_CFURLString"] as? String,
                  let url = URL(string: raw), url.isFileURL, url.pathExtension.lowercased() == "app",
                  FileManager.default.fileExists(atPath: url.path) else { continue }
            urls.append(url)
        }
        return urls
    }

    static func installedApps() -> [String] {
        var out: [String] = []
        for d in appDirs {
            guard let items = try? FileManager.default.contentsOfDirectory(atPath: d) else { continue }
            for i in items where i.hasSuffix(".app") { out.append(String(i.dropLast(4))) }
        }
        for url in dockAppURLs() {
            out.append(url.deletingPathExtension().lastPathComponent)
        }
        return Array(Set(out)).sorted()
    }

    static func aliasWords(path: String) -> [String] {
        guard let text = try? String(contentsOfFile: path, encoding: .utf8) else { return [] }
        var out: [String] = []
        for line in text.split(separator: "\n") where line.contains("phrases:") {
            guard let a = line.firstIndex(of: "["), let b = line.lastIndex(of: "]"), a < b else { continue }
            for raw in line[line.index(after: a)..<b].split(separator: ",") {
                let w = raw.trimmingCharacters(in: CharacterSet(charactersIn: " \"'"))
                if !w.isEmpty { out.append(w) }
            }
        }
        return out
    }

    static func aliasesPath() -> String {
        if let o = ProcessInfo.processInfo.environment["VOICEOS_ALIASES"], !o.isEmpty { return o }
        return NSHomeDirectory() + "/voice-os/config/aliases.yaml"
    }

    /// De-duplicated, at most `cap` terms. Each must be usable by the decoder (>= 3 letters).
    static func terms(extra: [String] = [], cap: Int = 400) -> [CustomVocabularyTerm] {
        var seen = Set<String>(), words: [String] = []
        func add(_ w: String) {
            let t = w.trimmingCharacters(in: .whitespaces)
            guard t.filter(\.isLetter).count >= 3, seen.insert(t.lowercased()).inserted else { return }
            words.append(t)
        }
        pinned.forEach(add)
        extra.forEach(add)
        aliasWords(path: aliasesPath()).forEach(add)
        for app in installedApps() {
            add(app)
            // "Google Chrome" is spoken as "Chrome"; "Visual Studio Code" as "Code".
            let parts = app.split(separator: " ").map(String.init)
            if parts.count > 1, let last = parts.last { add(last) }
        }
        return words.prefix(cap).map { CustomVocabularyTerm(text: $0) }
    }
}

/// Fires `onChange` (debounced) when an applications folder changes so the vocabulary can be rebuilt.
final class AppsWatcher: @unchecked Sendable {
    private var sources: [DispatchSourceFileSystemObject] = []
    private let debounce = Locked<DispatchWorkItem?>(nil)
    private let queue = DispatchQueue(label: "voiceos.appswatch")

    func start(onChange: @escaping @Sendable () -> Void) {
        for d in VocabularyBuilder.appDirs.prefix(2) + [NSHomeDirectory() + "/Applications"] {
            let fd = open(d, O_EVTONLY)
            guard fd >= 0 else { continue }
            let s = DispatchSource.makeFileSystemObjectSource(fileDescriptor: fd, eventMask: [.write, .rename, .delete], queue: queue)
            s.setEventHandler { [weak self] in
                guard let self else { return }
                let w = DispatchWorkItem { onChange() }
                self.debounce.with { $0?.cancel(); $0 = w }
                self.queue.asyncAfter(deadline: .now() + 2.0, execute: w)
            }
            s.setCancelHandler { close(fd) }
            s.resume()
            sources.append(s)
        }
    }
    func stop() { sources.forEach { $0.cancel() }; sources.removeAll() }
}
