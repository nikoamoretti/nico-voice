import Foundation
import AppKit
import ScreenCaptureKit
import ImageIO
import UniformTypeIdentifiers

/// One-shot screen frames for the visual Tier-2 session. Never a stream: every call is a single JPEG,
/// and with `only_if_changed` an unchanged screen costs no upload (tile hashes decide).
final class ScreenCapture: @unchecked Sendable {
    private static let requestedOnce = Locked<Bool>(false)
    private struct Last { var hashes: [UInt64] = []; var size = CGSize.zero; var displayID: CGDirectDisplayID = 0 }
    private let last = Locked<Last>(Last())

    /// Pure helper for the self-test: how many tiles differ.
    static var displayAwake: Bool { CGDisplayIsAsleep(CGMainDisplayID()) == 0 && CGDisplayIsActive(CGMainDisplayID()) != 0 }

    /// The display to look at: where the focused window is, else where the pointer is, else the main one.
    static func chooseDisplay(windowCenter: CGPoint?, cursor: CGPoint?, displays: [(id: UInt32, frame: CGRect)], main: UInt32) -> UInt32 {
        for point in [windowCenter, cursor] {
            if let point, let d = displays.first(where: { $0.frame.contains(point) }) { return d.id }
        }
        return main
    }

    static func dirtyTiles(_ a: [UInt64], _ b: [UInt64]) -> Int {
        guard a.count == b.count else { return max(a.count, b.count) }
        return zip(a, b).reduce(0) { $0 + ($1.0 == $1.1 ? 0 : 1) }
    }

    static func jpeg(_ image: CGImage, quality: Double) -> Data? {
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
        CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        return CGImageDestinationFinalize(dest) ? data as Data : nil
    }

    func capture(maxWidth: Int, quality: Double, onlyIfChanged: Bool, minDirtyTiles: Int, showsCursor: Bool = true,
                 hide: @Sendable (_ name: String, _ bundleId: String) -> Bool = { _, _ in false }) async throws -> JObj {
        let t0 = nowMs()
        guard CGPreflightScreenCaptureAccess() else {
            if !Self.requestedOnce.with({ r -> Bool in let was = r; r = true; return was }) { _ = CGRequestScreenCaptureAccess() }   // lists the daemon in Settings and prompts once
            throw RPCError.denied("screen recording permission not granted (System Settings > Privacy > Screen Recording)")
        }
        // ScreenCaptureKit may hang instead of failing while the display sleeps; say so at once.
        guard Self.displayAwake else { throw RPCError.failed("the display is asleep") }
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        // The window list is read on every frame (nothing is cached): a password manager that has just opened must be in it.
        let pointer = CGEvent(source: nil)?.location                     // top-left global points, the space clicks use
        let wanted = Self.chooseDisplay(windowCenter: ActionExecutor.frontWindowCenter(), cursor: pointer,
                                        displays: content.displays.map { (id: $0.displayID, frame: $0.frame) }, main: CGMainDisplayID())
        guard let display = content.displays.first(where: { $0.displayID == wanted }) ?? content.displays.first else {
            throw RPCError.failed("no display")
        }
        // Keep our own HUD / cursor overlay, and every window of a denied app, out of the frame the model sees.
        let own = content.applications.filter { $0.processID == getpid() || hide($0.applicationName, $0.bundleIdentifier) }
        let filter = SCContentFilter(display: display, excludingApplications: own, exceptingWindows: [])
        let pointsW = Double(display.frame.width), pointsH = Double(display.frame.height)
        let scale = min(1.0, Double(maxWidth) / pointsW)
        let cfg = SCStreamConfiguration()
        cfg.width = max(64, Int(pointsW * scale)); cfg.height = max(64, Int(pointsH * scale))
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.showsCursor = showsCursor
        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)

        guard let th = LocalOCR.tileHashes(image) else { throw RPCError.failed("pixel access failed") }
        let size = CGSize(width: image.width, height: image.height)
        let prev = last.value
        // Another display is a new picture even if the tiles happen to match: never suppress the switch.
        let comparable = prev.displayID == display.displayID && prev.size == size && prev.hashes.count == th.hashes.count
        let dirty = comparable ? Self.dirtyTiles(prev.hashes, th.hashes) : th.hashes.count
        let changed = !comparable || dirty >= max(1, minDirtyTiles)
        var out: [String: Any] = [
            "changed": changed, "dirty_tiles": dirty, "total_tiles": th.hashes.count,
            "frame_hash": String(th.hashes.reduce(UInt64(1469598103934665603)) { ($0 ^ $1) &* 1099511628211 }, radix: 16),
            "width": image.width, "height": image.height, "mime": "image/jpeg",
            // Logical (point) geometry of the captured display: the coordinate space CGEvent clicks use.
            "display": ["id": Int(display.displayID), "x": Double(display.frame.minX), "y": Double(display.frame.minY),
                        "width": pointsW, "height": pointsH,
                        "scale": CGDisplayCopyDisplayMode(display.displayID).map { Double($0.pixelWidth) / Double(max(1, $0.width)) } ?? 2],
            "capture_ms": nowMs() - t0,
        ]
        if let pointer { out["cursor"] = ["x": Double(pointer.x), "y": Double(pointer.y)] }
        if changed || !onlyIfChanged {
            guard let jpg = Self.jpeg(image, quality: quality) else { throw RPCError.failed("jpeg encode failed") }
            out["jpeg_b64"] = jpg.base64EncodedString()
            out["bytes"] = jpg.count
            last.with { $0 = Last(hashes: th.hashes, size: size, displayID: display.displayID) }
        }
        out["total_ms"] = nowMs() - t0
        return JObj(out)
    }
}
