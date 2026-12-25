import Foundation
import AppKit
import ApplicationServices
import IOKit.ps

struct BatteryState: Sendable {
    var percent: Int = 100
    var onAC: Bool = true
    var charging: Bool = false
    var hasBattery: Bool = false
    /// True when local Metal inference must be bypassed (unplugged and under 10%).
    var bypassLocalGPU: Bool { hasBattery && !onAC && percent < 10 }

    static func read() -> BatteryState {
        var b = BatteryState()
        guard let info = IOPSCopyPowerSourcesInfo()?.takeRetainedValue(),
              let list = IOPSCopyPowerSourcesList(info)?.takeRetainedValue() as? [CFTypeRef] else { return b }
        for ps in list {
            guard let d = IOPSGetPowerSourceDescription(info, ps)?.takeUnretainedValue() as? [String: Any],
                  (d[kIOPSTypeKey] as? String) == kIOPSInternalBatteryType else { continue }
            b.hasBattery = true
            let cur = (d[kIOPSCurrentCapacityKey] as? Int) ?? 100
            let mx = max(1, (d[kIOPSMaxCapacityKey] as? Int) ?? 100)
            b.percent = Int((Double(cur) / Double(mx) * 100).rounded())
            b.onAC = (d[kIOPSPowerSourceStateKey] as? String) == kIOPSACPowerValue
            b.charging = (d[kIOPSIsChargingKey] as? Bool) ?? false
        }
        return b
    }
}

struct WorldState: Sendable {
    var seq = 0
    var appName = ""
    var bundleId = ""
    var pid: Int32 = 0
    var chromium = false
    var hidden = false          // a denied app is in front: its window title and controls are never reported
    var windowTitle = ""
    var windowBounds: [Double] = []
    var clipboardChange = 0
    var battery = BatteryState()
    var tree: [AXNode] = []
    var treeComplete = false    // every control on show was reached before a limit ended the walk
    var treeTs = 0.0
    var updatedMs = 0.0
    var changes = 1             // counts what may have altered the controls
    var treeChanges = 0         // `changes` as the walk behind `tree` began; 0 after a walk that failed
    var treePid: Int32 = 0      // whose controls `tree` holds
    var walks = 0               // walks begun
    var treeWalk = 0            // which of them `tree` came from
    var stale: Bool { treeChanges != changes || treePid != pid }
}

/// Keeps app, window and battery warm so `world.get_snapshot` is a lock + dictionary build (well under 5 ms). The tree of controls
/// is not: apps send notifications all day (70 to 90 title changes a minute from one browser), so a notification only marks the
/// tree out of date and the next caller that asks for it walks it. A kept tree answers only while nothing has been heard and it
/// is at most `shortAgeMs` old: apps send notifications late, twice or never, so silence proves nothing.
@MainActor
final class WorldStateDaemon {
    let ax: AXTreeBridge
    let state = Locked<WorldState>(WorldState())    // internal for the self-test
    nonisolated static let shortAgeMs = 250.0
    typealias Walk = @Sendable (pid_t) -> (nodes: [AXNode], complete: Bool)
    private let build: Walk
    private let axQueue = DispatchQueue(label: "voiceos.ax", qos: .userInitiated)
    private var observer: AXObserver?
    private var observedPid: pid_t = 0
    private var pending: DispatchWorkItem?
    private var timer: Timer?
    private var lastPasteboardCount = -1
    private var primed: Set<pid_t> = []
    var onChange: (@Sendable (_ reason: String) -> Void)?
    var isPaused: @Sendable () -> Bool = { false }
    var isHidden: @Sendable (NSRunningApplication) -> Bool = { _ in false }
    var looksChromium: (NSRunningApplication) -> Bool = AXTreeBridge.isChromiumLike    // a variable for the self-test

    nonisolated init(ax: AXTreeBridge, build: Walk? = nil) {
        self.ax = ax
        self.build = build ?? { ax.buildTree(pid: $0) }
    }

    /// Cheap, thread-safe read used by the RPC layer.
    nonisolated func snapshot(includeTree: Bool, paused: Bool) -> JObj {
        let s = state.value
        let fresh = !s.stale
        var o: [String: Any] = [
            "seq": s.seq,
            "ts_ms": s.updatedMs,
            "frontmost": ["name": s.appName, "bundle_id": s.bundleId, "pid": Int(s.pid), "chromium": s.chromium],
            "window": ["title": s.hidden ? "" : s.windowTitle, "bounds": s.windowBounds],
            "clipboard": ["change_count": s.clipboardChange, "tainted": true],
            "battery": ["percent": s.battery.percent, "on_ac": s.battery.onAC, "charging": s.battery.charging,
                        "has_battery": s.battery.hasBattery, "bypass_local_gpu": s.battery.bypassLocalGPU],
            "ax_trusted": AXTreeBridge.isTrusted(),
            "paused": paused,
            "tree_ts_ms": s.treeTs,
            "tree_complete": s.treeComplete && fresh,
        ]
        if includeTree { o["tree"] = s.hidden || !fresh ? [] : s.tree.map(\.json) }
        else if fresh { o["tree_count"] = s.hidden ? 0 : s.tree.count }   // out of date: no count rather than an old one
        return JObj(o)
    }

    nonisolated func currentBattery() -> BatteryState { state.value.battery }
    nonisolated func current() -> WorldState { state.value }

    // MARK: lifecycle

    func start() {
        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main
        ) { [weak self] _ in MainActor.assumeIsolated { self?.frontmostChanged() } }
        installBatterySource()
        frontmostChanged()
        refreshBattery()
        pollClipboard()
        let t = Timer(timeInterval: 0.5, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.tick() }
        }
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    private var tickCount = 0
    private func tick() {
        tickCount += 1
        pollClipboard()
        if tickCount % 4 == 0 { refreshWindowOnly() }  // fallback when no AX notifications arrive
        if tickCount % 20 == 0 { refreshBattery() }
    }

    // MARK: sources

    private func frontmostChanged() {
        if let app = NSWorkspace.shared.frontmostApplication { cameForward(app) }
    }

    func cameForward(_ app: NSRunningApplication) {
        // Re-apply AXManualAccessibility for Chromium/Electron on every PID change.
        let chromium = looksChromium(app)
        _ = ax.enableManualAccessibility(for: app)
        let hidden = isHidden(app)
        state.with {
            $0.hidden = hidden
            $0.appName = app.localizedName ?? ""
            $0.bundleId = app.bundleIdentifier ?? ""
            $0.pid = app.processIdentifier
            $0.chromium = chromium
            $0.seq += 1
            $0.updatedMs = nowMs()
        }
        attachObserver(pid: app.processIdentifier)
        refreshWindowOnly()
        changed("frontmost")
        // Chromium builds its tree when it is first asked: ask once per process, so that the first command finds it built.
        // Asked by what the app is, not by whether it took AXManualAccessibility: Chrome refuses that and builds on demand too.
        if chromium, primed.insert(app.processIdentifier).inserted {
            let st = state, walk = build
            axQueue.asyncAfter(deadline: .now() + 0.12) { Self.read(st, walk) }
        }
    }

    /// Only that it changed. What was copied is nobody's business here, and reading a large copy held the main thread up.
    private func pollClipboard() {
        let pb = NSPasteboard.general
        guard pb.changeCount != lastPasteboardCount else { return }
        lastPasteboardCount = pb.changeCount
        state.with {
            $0.clipboardChange = pb.changeCount
            $0.seq += 1; $0.updatedMs = nowMs()
        }
        onChange?("clipboard")
    }

    func refreshBattery() {
        let b = BatteryState.read()
        state.with { $0.battery = b; $0.updatedMs = nowMs() }
        onChange?("battery")
    }

    private func installBatterySource() {
        let ctx = Unmanaged.passUnretained(self).toOpaque()
        let cb: IOPowerSourceCallbackType = { raw in
            guard let raw else { return }
            let me = Unmanaged<WorldStateDaemon>.fromOpaque(raw).takeUnretainedValue()
            MainActor.assumeIsolated { me.refreshBattery() }
        }
        if let src = IOPSNotificationCreateRunLoopSource(cb, ctx)?.takeRetainedValue() {
            CFRunLoopAddSource(CFRunLoopGetMain(), src, .commonModes)
        }
    }

    private func refreshWindowOnly() {
        let pid = state.value.pid
        guard pid != 0 else { return }
        var title = "", bounds: [Double] = []
        if AXTreeBridge.isTrusted(), let w = ax.focusedWindow(pid: pid) {
            title = AXTreeBridge.string(w, "AXTitle") ?? ""
            bounds = AXTreeBridge.frame(w)
        } else if let infos = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] {
            // No Accessibility permission yet: bounds still come from the window server.
            for i in infos where (i[kCGWindowOwnerPID as String] as? Int32) == pid && (i[kCGWindowLayer as String] as? Int) == 0 {
                title = (i[kCGWindowName as String] as? String) ?? ""
                if let b = i[kCGWindowBounds as String] as? [String: Double] {
                    bounds = [b["X"] ?? 0, b["Y"] ?? 0, b["Width"] ?? 0, b["Height"] ?? 0]
                }
                break
            }
        }
        state.with { s in
            if s.windowTitle != title || s.windowBounds != bounds {
                s.windowTitle = title; s.windowBounds = bounds; s.seq += 1; s.updatedMs = nowMs()
            }
        }
    }

    // MARK: AXObserver

    private func attachObserver(pid: pid_t) {
        if observedPid == pid, observer != nil { return }
        detachObserver()
        guard AXTreeBridge.isTrusted() else { return }
        var obs: AXObserver?
        let cb: AXObserverCallback = { _, _, notification, refcon in
            guard let refcon else { return }
            let me = Unmanaged<WorldStateDaemon>.fromOpaque(refcon).takeUnretainedValue()
            let name = notification as String
            MainActor.assumeIsolated { me.axNotification(name) }
        }
        guard AXObserverCreate(pid, cb, &obs) == .success, let obs else { return }
        let app = AXUIElementCreateApplication(pid)
        let ctx = Unmanaged.passUnretained(self).toOpaque()
        for n in ["AXFocusedWindowChanged", "AXFocusedUIElementChanged", "AXTitleChanged",
                  "AXMainWindowChanged", "AXWindowMoved", "AXWindowResized", "AXWindowCreated",
                  "AXUIElementDestroyed"] {
            AXObserverAddNotification(obs, app, n as CFString, ctx)
        }
        CFRunLoopAddSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(obs), .commonModes)
        observer = obs
        observedPid = pid
    }

    private func detachObserver() {
        if let obs = observer {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), AXObserverGetRunLoopSource(obs), .commonModes)
        }
        observer = nil
        observedPid = 0
    }

    func axNotification(_ name: String) {
        refreshWindowOnly()
        changed(name)
    }

    /// A burst of notifications says `world.changed` once, 120 ms after its last one.
    private func changed(_ reason: String) {
        pending?.cancel()
        let st = state, cb = onChange
        st.with { $0.changes += 1 }
        let item = DispatchWorkItem { @Sendable in
            st.with { $0.changes += 1 }             // what was read while the app was still settling is read again
            cb?(reason)
        }
        pending = item
        axQueue.asyncAfter(deadline: .now() + 0.12, execute: item)
    }

    /// Something of our own acted: a press may change the controls without a word from the app.
    func touched() {
        state.with { $0.changes += 1 }
    }

    /// The tree as it is now: walked unless nothing was heard since a walk at most `shortAgeMs` ago. Callers who wait together
    /// share one walk.
    func readTree() async {
        let st = state, walk = build, asked = state.value.walks
        let good: @Sendable (WorldState) -> Bool = { s in
            // Concurrent readers can share a failed (empty) walk, but never outdated controls.
            if s.treeWalk > asked && s.treePid == s.pid && s.treeChanges == 0 { return true }
            return !s.stale && (s.treeWalk > asked || nowMs() - s.treeTs <= Self.shortAgeMs)
        }
        if good(st.value) { return }
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            axQueue.async {
                if !good(st.value) { Self.read(st, walk) }
                c.resume()
            }
        }
    }

    /// Only on the AX queue, so walks come one after another.
    private nonisolated static func read(_ st: Locked<WorldState>, _ walk: Walk) {
        for _ in 0..<2 {                            // retry once if the app or its controls changed during the walk
            let (pid, changes, n, cold) = st.with { s in
                s.walks += 1
                return (s.pid, s.changes, s.walks, s.chromium && (s.treePid != s.pid || nowMs() - s.treeTs > 30_000))
            }
            var got = walk(pid)
            // Chromium may have nothing built for a first reader after a long quiet: a near-empty answer then is asked again.
            if cold, got.nodes.count < 5 { usleep(150_000); got = walk(pid) }
            let kept = st.with { s -> Bool in
                guard s.pid == pid, s.changes == changes else { return false }
                s.tree = got.nodes; s.treeComplete = got.complete; s.treePid = pid; s.treeWalk = n
                s.treeChanges = got.nodes.isEmpty && !got.complete ? 0 : changes      // a failed walk is tried again
                s.treeTs = nowMs(); s.seq += 1; s.updatedMs = nowMs()
                return true
            }
            if kept { return }
        }
    }
}
