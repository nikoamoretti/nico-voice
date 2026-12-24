import Foundation
import AppKit
import ScreenCaptureKit

/// Pictures being taken. macOS checks who asked for one after it is taken: a process that is gone by then cannot be recognised,
/// and the user is asked whether to allow it to record the screen (24 Dec 2026). So the daemon leaves only when none is under way.
enum Capturing {
    private static let state = Locked<(busy: Int, leaving: Bool)>((0, false))
    static func begin() throws {
        let ok = state.with { s -> Bool in if s.leaving { return false }; s.busy += 1; return true }
        if !ok { throw RPCError.failed("the daemon is stopping") }
    }
    static func end() { state.with { $0.busy -= 1 } }
    /// No new picture from here on, and at most 1.5 s for the last one.
    static func finish() async {
        let had = state.with { s -> Bool in s.leaving = true; return s.busy > 0 }
        for _ in 0..<60 where state.value.busy > 0 { try? await Task.sleep(nanoseconds: 25_000_000) }
        if had { try? await Task.sleep(nanoseconds: 100_000_000) }      // its check comes just after the picture
    }
}
import ImageIO
import UniformTypeIdentifiers

/// One-shot screen frames for the visual Tier-2 session. Never a stream: every call is a single JPEG,
/// and with `only_if_changed` an unchanged screen costs no upload (tile hashes decide).
final class ScreenCapture: @unchecked Sendable {
    private static let requestedOnce = Locked<Bool>(false)
    /// A picture somebody was given, newest first. A few are kept: the live model and the desktop agent look in turn.
    struct Shown: Sendable { var hash: String; var tiles: [UInt64]; var size: CGSize; var displayID: CGDirectDisplayID; var pixels: Data; var bytesPerRow: Int }
    private let shown = Locked<[Shown]>([])
    private static let keepShown = 3

    /// Scaling the screen to the size asked for is not exact: the same still screen came back up to 7 of 255 different (Dec 2026).
    static let noise = 10

    static var displayAwake: Bool { CGDisplayIsAsleep(CGMainDisplayID()) == 0 && CGDisplayIsActive(CGMainDisplayID()) != 0 }

    /// The display to look at: where the focused window is, else where the pointer is, else the main one.
    static func chooseDisplay(windowCenter: CGPoint?, cursor: CGPoint?, displays: [(id: UInt32, frame: CGRect)], main: UInt32) -> UInt32 {
        for point in [windowCenter, cursor] {
            if let point, let d = displays.first(where: { $0.frame.contains(point) }) { return d.id }
        }
        return main
    }

    /// Tiles in which some pixel really moved. Hashes say which tiles to look at; most match and are never read again.
    static func movedTiles(_ old: Shown, _ tiles: [UInt64], _ pixels: Data, bytesPerRow: Int, width: Int, height: Int) -> Int {
        guard old.tiles.count == tiles.count, old.size == CGSize(width: width, height: height),
              old.pixels.count >= old.bytesPerRow * (height - 1) + width * 4, pixels.count >= bytesPerRow * (height - 1) + width * 4
        else { return max(old.tiles.count, tiles.count) }
        let side = LocalOCR.tile, cols = (width + side - 1) / side
        return old.pixels.withUnsafeBytes { a in
            pixels.withUnsafeBytes { b in
                tiles.indices.reduce(0) { n, i in
                    guard tiles[i] != old.tiles[i] else { return n }
                    let x0 = (i % cols) * side * 4, x1 = min(width * 4, x0 + side * 4), y0 = (i / cols) * side
                    for y in y0..<min(height, y0 + side) {
                        let p = y * old.bytesPerRow, q = y * bytesPerRow
                        for x in x0..<x1 where abs(Int(a[p + x]) - Int(b[q + x])) > noise { return n + 1 }
                    }
                    return n
                }
            }
        }
    }

    static func jpeg(_ image: CGImage, quality: Double) -> Data? {
        let data = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else { return nil }
        CGImageDestinationAddImage(dest, image, [kCGImageDestinationLossyCompressionQuality: quality] as CFDictionary)
        return CGImageDestinationFinalize(dest) ? data as Data : nil
    }

    /// One name for one picture. The display is part of it: two screens showing the same thing are not the same picture.
    static func frameHash(_ tiles: [UInt64], display: CGDirectDisplayID) -> String {
        String(tiles.reduce(UInt64(1469598103934665603) ^ UInt64(display)) { ($0 ^ $1) &* 1099511628211 }, radix: 16)
    }

    /// `sinceHash` is the last frame this caller showed anyone ("" for none). Without it, "changed" means since the last capture
    /// by whoever asked, and the live model would never be shown what the desktop agent has already looked at.
    func capture(maxWidth: Int, quality: Double, onlyIfChanged: Bool, minDirtyTiles: Int, showsCursor: Bool = true, sinceHash: String? = nil,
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
        guard let pixels = image.dataProvider?.data as Data? else { throw RPCError.failed("pixel access failed") }
        // Another display is a new picture even if the tiles happen to match: never suppress the switch.
        let before = shown.value.first { s in sinceHash.map { $0 == s.hash } ?? true }
        let comparable = before?.displayID == display.displayID && before?.size == size
        let dirty = comparable ? Self.movedTiles(before!, th.hashes, pixels, bytesPerRow: image.bytesPerRow, width: image.width, height: image.height)
                               : th.hashes.count
        let changed = !comparable || dirty >= max(1, minDirtyTiles)
        // An unchanged screen keeps the name of the picture already shown, and is compared with that one again next time: a slow
        // change adds up instead of slipping by.
        let hash = changed ? Self.frameHash(th.hashes, display: display.displayID) : before!.hash
        var out: [String: Any] = [
            "changed": changed, "dirty_tiles": dirty, "total_tiles": th.hashes.count,
            "frame_hash": hash,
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
            if changed {
                let now = Shown(hash: hash, tiles: th.hashes, size: size, displayID: display.displayID, pixels: pixels, bytesPerRow: image.bytesPerRow)
                shown.with { $0 = Array(([now] + $0.filter { $0.hash != hash }).prefix(Self.keepShown)) }
            }
        }
        out["total_ms"] = nowMs() - t0
        return JObj(out)
    }
}
