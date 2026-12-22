import Foundation
import AppKit
import ApplicationServices

/// Sendable wrapper: AXUIElement is a CF type. Access is serialized by the bridge's queue/locks.
struct AXRef: @unchecked Sendable {
    let el: AXUIElement
    let pid: pid_t
}

struct AXNode: Sendable {
    let id: String
    let role: String
    let label: String
    let value: String?
    let enabled: Bool
    let focused: Bool
    let frame: [Double]   // x, y, w, h

    var json: [String: Any] {
        var o: [String: Any] = ["id": id, "role": role, "label": label,
                                "enabled": enabled, "focused": focused, "frame": frame]
        if let value { o["value"] = value }
        return o
    }
}

/// Reads and prunes the Accessibility tree into at most `maxElements` interactive nodes (ids e1...e150).
final class AXTreeBridge: @unchecked Sendable {
    static let maxElements = 150
    static let interactiveRoles: Set<String> = [
        "AXButton", "AXTextField", "AXTextArea", "AXCheckBox", "AXRadioButton", "AXPopUpButton",
        "AXMenuButton", "AXMenuItem", "AXLink", "AXComboBox", "AXSlider", "AXSearchField",
        "AXTabButton", "AXDisclosureTriangle", "AXIncrementor", "AXSwitch", "AXToolbarButton",
    ]
    /// Bundle-id prefixes (and framework hints) of Chromium/Electron apps that need AXManualAccessibility.
    static let chromiumPrefixes = [
        "com.google.Chrome", "org.chromium.Chromium", "com.microsoft.edgemac", "com.brave.Browser",
        "company.thebrowser.Browser", "com.vivaldi.Vivaldi", "com.operasoftware.Opera",
        "com.tinyspeck.slackmacgap", "com.microsoft.VSCode", "com.todesktop", "com.hnc.Discord",
        "notion.id", "com.spotify.client", "md.obsidian", "com.figma.Desktop", "com.openai.chat",
    ]

    private let registry = Locked<[String: AXRef]>([:])
    private let manualAXPids = Locked<[pid_t: Date]>([:])

    static func isTrusted(prompt: Bool = false) -> Bool {
        // Literal key: the kAXTrustedCheckOptionPrompt global is a mutable var and not Swift 6 safe.
        let opts = ["AXTrustedCheckOptionPrompt": prompt] as CFDictionary
        return AXIsProcessTrustedWithOptions(opts)
    }

    static func isChromiumLike(_ app: NSRunningApplication) -> Bool {
        if let b = app.bundleIdentifier, chromiumPrefixes.contains(where: { b.hasPrefix($0) }) { return true }
        if let url = app.bundleURL {
            let fw = url.appendingPathComponent("Contents/Frameworks")
            for name in ["Electron Framework.framework", "Chromium Embedded Framework.framework"] {
                if FileManager.default.fileExists(atPath: fw.appendingPathComponent(name).path) { return true }
            }
        }
        return false
    }

    /// Sets AXManualAccessibility = true on the app element. Re-applied whenever the PID changes.
    /// Never touches AXEnhancedUserInterface (that causes 0.5-3 s UI freezes).
    @discardableResult
    func enableManualAccessibility(for app: NSRunningApplication) -> Bool {
        guard Self.isChromiumLike(app) else { return false }
        let pid = app.processIdentifier
        if manualAXPids.value[pid] != nil { return true }
        let el = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(el, 0.25)
        let rc = AXUIElementSetAttributeValue(el, "AXManualAccessibility" as CFString, kCFBooleanTrue)
        if rc == .success {
            manualAXPids.with { $0[pid] = Date() }
            // forget pids that no longer exist so a relaunch gets the flag again
            manualAXPids.with { m in
                for p in m.keys where kill(p, 0) != 0 { m.removeValue(forKey: p) }
            }
            return true
        }
        return false
    }

    // MARK: attribute helpers

    /// A hung app must not hold a reader for the default six seconds per question. The limit belongs to one element, not its app.
    static func quick(_ el: AXUIElement) { AXUIElementSetMessagingTimeout(el, 0.25) }
    /// Acting is allowed to take the usual time: cut short, a press that worked would be reported as failed.
    static func patient(_ el: AXUIElement) { AXUIElementSetMessagingTimeout(el, 0) }

    static func attr(_ el: AXUIElement, _ name: String) -> AnyObject? {
        var out: CFTypeRef?
        guard AXUIElementCopyAttributeValue(el, name as CFString, &out) == .success else { return nil }
        return out
    }

    static func string(_ el: AXUIElement, _ name: String) -> String? {
        if let s = attr(el, name) as? String, !s.isEmpty { return s }
        return nil
    }

    static func point(_ el: AXUIElement, _ name: String) -> CGPoint? {
        guard let v = attr(el, name), CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
        var p = CGPoint.zero
        return AXValueGetValue(v as! AXValue, .cgPoint, &p) ? p : nil
    }

    static func size(_ el: AXUIElement, _ name: String) -> CGSize? {
        guard let v = attr(el, name), CFGetTypeID(v) == AXValueGetTypeID() else { return nil }
        var s = CGSize.zero
        return AXValueGetValue(v as! AXValue, .cgSize, &s) ? s : nil
    }

    static func frame(_ el: AXUIElement) -> [Double] {
        let p = point(el, "AXPosition") ?? .zero
        let s = size(el, "AXSize") ?? .zero
        let raw: [Double] = [Double(p.x), Double(p.y), Double(s.width), Double(s.height)]
        return raw.map { ($0 * 10).rounded() / 10 }
    }

    static func label(_ el: AXUIElement) -> String {
        for k in ["AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp", "AXIdentifier"] {
            if let s = string(el, k) { return String(s.prefix(80)) }
        }
        if let t = attr(el, "AXTitleUIElement"), CFGetTypeID(t) == AXUIElementGetTypeID(),
           let s = string(t as! AXUIElement, "AXValue") { return String(s.prefix(80)) }
        return ""
    }

    // MARK: tree

    func focusedWindow(pid: pid_t) -> AXUIElement? {
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 0.25)
        for k in ["AXFocusedWindow", "AXMainWindow"] {
            if let w = Self.attr(app, k), CFGetTypeID(w) == AXUIElementGetTypeID() {
                let win = w as! AXUIElement
                Self.quick(win)
                return win
            }
        }
        return nil
    }

    /// Breadth-first prune. Budget: 150 interactive elements, depth 14, 150 ms.
    func buildTree(pid: pid_t, maxElements: Int = AXTreeBridge.maxElements) -> [AXNode] {
        guard Self.isTrusted(), let win = focusedWindow(pid: pid) else {
            registry.with { $0.removeAll() }
            return []
        }
        let deadline = Date().addingTimeInterval(0.15)
        var nodes: [AXNode] = []
        var refs: [String: AXRef] = [:]
        var queue: [(AXUIElement, Int)] = [(win, 0)]
        var head = 0, visited = 0
        while head < queue.count, nodes.count < maxElements, visited < 4000, Date() < deadline {
            let (el, depth) = queue[head]; head += 1; visited += 1
            Self.quick(el)
            let role = Self.string(el, "AXRole") ?? ""
            if Self.interactiveRoles.contains(role) {
                let id = "e\(nodes.count + 1)"
                let value: String? = {
                    if let s = Self.attr(el, "AXValue") as? String { return String(s.prefix(60)) }
                    if let n = Self.attr(el, "AXValue") as? NSNumber { return n.stringValue }
                    return nil
                }()
                let enabled = (Self.attr(el, "AXEnabled") as? NSNumber)?.boolValue ?? true
                let focused = (Self.attr(el, "AXFocused") as? NSNumber)?.boolValue ?? false
                nodes.append(AXNode(id: id, role: role, label: Self.label(el), value: value,
                                    enabled: enabled, focused: focused, frame: Self.frame(el)))
                refs[id] = AXRef(el: el, pid: pid)
            }
            if depth < 14, let kids = Self.attr(el, "AXChildren") as? [AXUIElement] {
                for k in kids { queue.append((k, depth + 1)) }
            }
        }
        registry.with { $0 = refs }
        return nodes
    }

    func resolve(_ id: String) -> AXRef? { registry.value[id] }

    func actions(of el: AXUIElement) -> [String] {
        var names: CFArray?
        guard AXUIElementCopyActionNames(el, &names) == .success, let a = names as? [String] else { return [] }
        return a
    }

    func describe(_ ref: AXRef) -> [String: Any] {
        let el = ref.el
        var o: [String: Any] = [
            "role": Self.string(el, "AXRole") ?? "",
            "label": Self.label(el),
            "frame": Self.frame(el),
            "actions": actions(of: el),
        ]
        if let s = Self.attr(el, "AXValue") as? String { o["value"] = String(s.prefix(2000)) }
        else if let n = Self.attr(el, "AXValue") as? NSNumber { o["value"] = n }
        if let e = Self.attr(el, "AXEnabled") as? NSNumber { o["enabled"] = e.boolValue }
        if let f = Self.attr(el, "AXFocused") as? NSNumber { o["focused"] = f.boolValue }
        return o
    }
}
