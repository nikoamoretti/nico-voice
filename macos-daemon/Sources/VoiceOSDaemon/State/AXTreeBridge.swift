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

    /// Several attributes of one element in one question to its app: a browser page has hundreds of elements, and one question
    /// per attribute ran out of time before it reached the page's own buttons. A missing attribute is nil.
    static func attrs(_ el: AXUIElement, _ names: [String]) -> [AnyObject?] {
        var out: CFArray?
        guard AXUIElementCopyMultipleAttributeValues(el, names as CFArray, AXCopyMultipleAttributeOptions(), &out) == .success,
              let got = out as? [AnyObject], got.count == names.count else { return Array(repeating: nil, count: names.count) }
        return got.map { v in
            if v is NSNull { return nil }
            if CFGetTypeID(v) == AXValueGetTypeID(), AXValueGetType(v as! AXValue) == .axError { return nil }
            return v
        }
    }

    static func rect(_ position: AnyObject?, _ size: AnyObject?) -> CGRect {
        var p = CGPoint.zero, s = CGSize.zero
        if let v = position, CFGetTypeID(v) == AXValueGetTypeID() { AXValueGetValue(v as! AXValue, .cgPoint, &p) }
        if let v = size, CFGetTypeID(v) == AXValueGetTypeID() { AXValueGetValue(v as! AXValue, .cgSize, &s) }
        return CGRect(origin: p, size: s)
    }

    /// What scrolls hides what is outside it: the rows above and below are in the tree with the frames they would have.
    static let clippingRoles: Set<String> = ["AXScrollArea", "AXWebArea"]
    /// These hang outside the window they belong to.
    static let floatingRoles: Set<String> = ["AXPopover", "AXMenu", "AXSheet", "AXDrawer"]
    static let maxDepth = 60
    static let minSide: CGFloat = 4

    /// Breadth-first prune. Budget: 150 interactive elements, 4000 visited, 150 ms. Depth is only a guard against a loop: an
    /// Electron window keeps its buttons 20 to 33 levels down, and at the old limit of 14 the Claude app showed 3 of 97 (24 Dec 2026).
    /// A control's frame is the part of it that shows: the middle of a button half scrolled away can be on another button.
    /// `complete` is false when a limit ended the walk first, so that nobody takes the one "Close" it reached for the only one.
    func buildTree(pid: pid_t, maxElements: Int = AXTreeBridge.maxElements) -> (nodes: [AXNode], complete: Bool) {
        guard Self.isTrusted(), let win = focusedWindow(pid: pid) else {
            registry.with { $0.removeAll() }
            return ([], false)
        }
        let deadline = Date().addingTimeInterval(0.15)
        let own = Self.attrs(win, ["AXPosition", "AXSize"])
        let outer = Self.rect(own[0], own[1])
        var nodes: [AXNode] = []
        var refs: [String: AXRef] = [:]
        var queue: [(AXUIElement, Int, CGRect)] = [(win, 0, outer.isEmpty ? .infinite : outer)]
        var head = 0, visited = 0
        func add(_ el: AXUIElement, _ role: String, _ r: CGRect, focused: Bool = false) {
            let id = "e\(nodes.count + 1)"
            let more = Self.attrs(el, ["AXValue", "AXEnabled", "AXFocused", "AXTitle", "AXDescription", "AXPlaceholderValue",
                                       "AXHelp", "AXIdentifier"])
            let value = (more[0] as? String).map { String($0.prefix(60)) } ?? (more[0] as? NSNumber)?.stringValue
            var label = more[3...].lazy.compactMap { $0 as? String }.first { !$0.isEmpty }.map { String($0.prefix(80)) } ?? ""
            if label.isEmpty { label = Self.label(el) }            // the name may be on another element
            let frame = [r.minX, r.minY, r.width, r.height].map { (Double($0) * 10).rounded() / 10 }
            nodes.append(AXNode(id: id, role: role, label: label, value: value, enabled: (more[1] as? NSNumber)?.boolValue ?? true,
                                focused: focused || (more[2] as? NSNumber)?.boolValue ?? false, frame: frame))
            refs[id] = AXRef(el: el, pid: pid)
        }
        while head < queue.count, nodes.count < maxElements, visited < 4000, Date() < deadline {
            let (el, depth, within) = queue[head]; head += 1; visited += 1
            Self.quick(el)
            let basic = Self.attrs(el, ["AXRole", "AXPosition", "AXSize", "AXChildren"])
            let role = basic[0] as? String ?? ""
            let clip = Self.floatingRoles.contains(role) ? CGRect.infinite : within
            let r = Self.rect(basic[1], basic[2])
            let sized = r.width > 0 && r.height > 0
            if sized, !r.intersects(clip) { continue }             // scrolled out of view, with everything in it
            let seen = sized ? r.intersection(clip) : r
            // Under 4 points: a row scrolled out of an Electron list (squeezed flat), or a button that appears under the pointer.
            if min(seen.width, seen.height) >= Self.minSide, Self.interactiveRoles.contains(role) {
                add(el, role, seen)
            }
            if depth < Self.maxDepth, let kids = basic[3] as? [AXUIElement] {
                let inner = sized && Self.clippingRoles.contains(role) ? clip.intersection(r) : clip
                for k in kids { queue.append((k, depth + 1, inner)) }
            }
        }
        let complete = head == queue.count
        // What Return or space would press is listed wherever it is, for the gate to read its name: scrolling a page does not move
        // the focus. Out of view it has no size, so nothing can be clicked by it.
        if !nodes.contains(where: \.focused), let f = Self.attr(AXUIElementCreateApplication(pid), "AXFocusedUIElement"),
           CFGetTypeID(f) == AXUIElementGetTypeID() {
            let el = f as! AXUIElement
            Self.quick(el)
            if let role = Self.string(el, "AXRole"), Self.interactiveRoles.contains(role) { add(el, role, .zero, focused: true) }
        }
        registry.with { $0 = refs }
        return (nodes, complete)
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
