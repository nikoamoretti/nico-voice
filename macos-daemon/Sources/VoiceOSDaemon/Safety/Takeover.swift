import Foundation
import CoreGraphics

/// The person's own hand on the mouse outranks the agent. Pure rules here; KillSwitch feeds them from its event tap.
struct TakeoverDetector {
    static let threshold: CGFloat = 90          // deliberate move (logical points), not a casual brush on the trackpad
    private var anchor: CGPoint?

    /// Returns why control goes back to the person, or nil. Our own events, and anything while disarmed, only move the anchor.
    mutating func observe(at p: CGPoint, click: Bool, synthetic: Bool, armed: Bool) -> String? {
        if synthetic || !armed { anchor = p; return nil }
        if click { anchor = p; return "mouse-click" }
        guard let a = anchor else { anchor = p; return nil }
        if hypot(p.x - a.x, p.y - a.y) > Self.threshold { anchor = p; return "mouse-move" }
        return nil
    }
}

/// When the agent is operating the desktop, and for how long after a takeover the pointer stays the person's.
struct ActuationWindow {
    static let tailMs = 600.0
    static let holdMs = 1500.0
    private var inflight = 0
    private var tailUntil = 0.0
    private var heldUntil = 0.0

    mutating func begin() { inflight += 1 }
    mutating func end() { inflight = max(0, inflight - 1) }
    mutating func syntheticInput(at t: Double) { tailUntil = max(tailUntil, t + Self.tailMs) }
    func isActuating(at t: Double) -> Bool { inflight > 0 || t < tailUntil }

    mutating func userTookOver(at t: Double) { tailUntil = 0; heldUntil = t + Self.holdMs }
    /// While they keep moving, it stays theirs.
    mutating func userMoved(at t: Double) { if t < heldUntil { heldUntil = t + Self.holdMs } }
    func userHolds(at t: Double) -> Bool { t < heldUntil }
}

/// The shared, thread-safe state: written by the actuation paths and the event tap.
final class Takeover: @unchecked Sendable {
    private struct State { var window = ActuationWindow(); var detector = TakeoverDetector(); var armedUntil = 0.0 }
    private let s = Locked<State>(State())

    private static var now: Double { ProcessInfo.processInfo.systemUptime * 1000 }

    /// The orchestrator arms this for a whole task, so a hand on the mouse between two actions counts too. It expires by itself.
    func arm(_ on: Bool, ttlSeconds: Double = 120) { s.with { $0.armedUntil = on ? Self.now + min(600, max(1, ttlSeconds)) * 1000 : 0 } }
    var armed: Bool { let v = s.value; return v.window.isActuating(at: Self.now) || Self.now < v.armedUntil }
    var moving: Bool { s.value.window.isActuating(at: Self.now) }

    func begin() { s.with { $0.window.begin() } }
    func end() { s.with { $0.window.end() } }
    func syntheticInput() { s.with { $0.window.syntheticInput(at: Self.now) } }

    /// Refuses new actuation while the person has the pointer. Listening, reading and talking are unaffected.
    func check() throws { if s.value.window.userHolds(at: Self.now) { throw RPCError.takenOver() } }

    /// One mouse event from the tap. A non-nil answer means the person just took over.
    /// `suppressed`: a question is on screen; while nothing is moving, reaching for the mouse then cancels nothing.
    func mouse(at p: CGPoint, click: Bool, synthetic: Bool, suppressed: Bool) -> String? {
        s.with { st in
            let t = Self.now
            if !synthetic { st.window.userMoved(at: t) }
            let moving = st.window.isActuating(at: t)
            let armed = !st.window.userHolds(at: t) && (moving || (!suppressed && t < st.armedUntil))
            guard let why = st.detector.observe(at: p, click: click, synthetic: synthetic, armed: armed) else { return nil }
            st.window.userTookOver(at: t)
            st.armedUntil = 0
            return why
        }
    }
}
