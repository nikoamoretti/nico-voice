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
}

/// Keeps desktop state warm so `world.get_snapshot` is a lock + dictionary build (well under 5 ms).
@MainActor
final class WorldStateDaemon {
    let ax: AXTreeBridge
    private let state = Locked<WorldState>(WorldState())
    private let axQueue = DispatchQueue(label: "voiceos.ax", qos: .userInitiated)
    private var observer: AXObserver?
    private var observedPid: pid_t = 0
    private var pending: DispatchWorkItem?
    private var timer: Timer?
    private var lastPasteboardCount = -1
    var onChange: (@Sendable (_ reason: String) -> Void)?
    var isPaused: @Sendable () -> Bool = { false }
    var isHidden: @Sendable (NSRunningApplication) -> Bool = { _ in false }

    nonisolated init(ax: AXTreeBridge) { self.ax = ax }

    /// Cheap, thread-safe read used by the RPC layer.
    nonisolated func snapshot(includeTree: Bool, paused: Bool) -> JObj {
        let s = state.value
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
            "tree_complete": s.treeComplete,
        ]
        if includeTree { o["tree"] = s.hidden ? [] : s.tree.map(\.json) }
        else { o["tree_count"] = s.hidden ? 0 : s.tree.count }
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
        guard let app = NSWorkspace.shared.frontmostApplication else { return }
        // Re-apply AXManualAccessibility for Chromium/Electron on every PID change.
        let chromium = ax.enableManualAccessibility(for: app)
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
        scheduleTreeRebuild(reason: "frontmost")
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

    private func axNotification(_ name: String) {
        refreshWindowOnly()
        scheduleTreeRebuild(reason: name)
    }

    /// Debounced (120 ms) rebuild on the AX queue so bursts of notifications cost one tree walk.
    private func scheduleTreeRebuild(reason: String) {
        pending?.cancel()
        let pid = state.value.pid
        let bridge = ax
        let st = state
        let cb = onChange
        let item = DispatchWorkItem { @Sendable in
            let read = bridge.buildTree(pid: pid)
            st.with {
                if $0.pid == pid { $0.tree = read.nodes; $0.treeComplete = read.complete; $0.treeTs = nowMs(); $0.seq += 1; $0.updatedMs = nowMs() }
            }
            cb?(reason)
        }
        pending = item
        axQueue.asyncAfter(deadline: .now() + 0.12, execute: item)
    }

    /// Force a synchronous rebuild (used right after an actuation to verify the effect).
    func rebuildNow() async {
        let pid = state.value.pid
        let bridge = ax
        let read = await withCheckedContinuation { (c: CheckedContinuation<(nodes: [AXNode], complete: Bool), Never>) in
            axQueue.async { c.resume(returning: bridge.buildTree(pid: pid)) }
        }
        state.with {                                    // another app may have come to the front while this one was read
            if $0.pid == pid { $0.tree = read.nodes; $0.treeComplete = read.complete; $0.treeTs = nowMs(); $0.seq += 1; $0.updatedMs = nowMs() }
        }
    }

    /// A tree no older than this, for a caller about to act on what it says.
    func freshen(maxAgeMs: Double) async {
        if nowMs() - state.value.treeTs > maxAgeMs { await rebuildNow() }
    }
}
