import Foundation
import AppKit
import ScreenCaptureKit
import Vision

/// xxHash64 with the four accumulators held in one SIMD4 register.
enum XXH64 {
    private static let p1: UInt64 = 0x9E3779B185EBCA87
    private static let p2: UInt64 = 0xC2B2AE3D27D4EB4F
    private static let p3: UInt64 = 0x165667B19E3779F9
    private static let p4: UInt64 = 0x85EBCA77C2B2AE63
    private static let p5: UInt64 = 0x27D4EB2F165667C5

    @inline(__always) private static func rotl(_ x: UInt64, _ r: UInt64) -> UInt64 { (x << r) | (x >> (64 - r)) }
    @inline(__always) private static func rotl4(_ x: SIMD4<UInt64>, _ r: UInt64) -> SIMD4<UInt64> {
        (x &<< SIMD4(repeating: r)) | (x &>> SIMD4(repeating: 64 - r))
    }
    @inline(__always) private static func round(_ acc: UInt64, _ input: UInt64) -> UInt64 {
        rotl(acc &+ input &* p2, 31) &* p1
    }
    @inline(__always) private static func merge(_ acc: UInt64, _ v: UInt64) -> UInt64 {
        (acc ^ round(0, v)) &* p1 &+ p4
    }

    static func hash(_ base: UnsafeRawPointer, _ len: Int, seed: UInt64 = 0) -> UInt64 {
        var p = base
        let end = base + len
        var h: UInt64
        if len >= 32 {
            var acc = SIMD4<UInt64>(seed &+ p1 &+ p2, seed &+ p2, seed, seed &- p1)
            let limit = end - 32
            while p <= limit {
                let lanes = SIMD4<UInt64>(p.loadUnaligned(as: UInt64.self),
                                          (p + 8).loadUnaligned(as: UInt64.self),
                                          (p + 16).loadUnaligned(as: UInt64.self),
                                          (p + 24).loadUnaligned(as: UInt64.self))
                acc = rotl4(acc &+ lanes &* SIMD4(repeating: p2), 31) &* SIMD4(repeating: p1)
                p += 32
            }
            h = rotl(acc[0], 1) &+ rotl(acc[1], 7) &+ rotl(acc[2], 12) &+ rotl(acc[3], 18)
            for i in 0..<4 { h = merge(h, acc[i]) }
        } else {
            h = seed &+ p5
        }
        h = h &+ UInt64(len)
        while p + 8 <= end {
            h ^= round(0, p.loadUnaligned(as: UInt64.self))
            h = rotl(h, 27) &* p1 &+ p4
            p += 8
        }
        if p + 4 <= end {
            h ^= UInt64(p.loadUnaligned(as: UInt32.self)) &* p1
            h = rotl(h, 23) &* p2 &+ p3
            p += 4
        }
        while p < end {
            h ^= UInt64(p.load(as: UInt8.self)) &* p5
            h = rotl(h, 11) &* p1
            p += 1
        }
        h ^= h >> 33; h = h &* p2; h ^= h >> 29; h = h &* p3; h ^= h >> 32
        return h
    }
}

struct OCRLine: Sendable {
    let text: String
    let rect: [Double]  // x, y, w, h in window-image pixels, top-left origin
    /// Where a part of `text` is, like `rect`. nil when the reader cannot say. Asked only of a line that matched.
    var part: @Sendable (Range<String.Index>) -> [Double]? = { _ in nil }
    var json: [String: Any] { ["text": text, "rect": rect] }
}

/// Window capture (ScreenCaptureKit) + 64 px tile hashing + macOS 15 `RecognizeTextRequest`.
/// Unchanged tiles are never re-recognised.
final class LocalOCR: @unchecked Sendable {
    static let tile = 64
    private struct Cache { var hashes: [UInt64] = []; var cols = 0; var rows = 0; var size = CGSize.zero; var lines: [OCRLine] = []; var pid: pid_t = 0 }
    private let cache = Locked<Cache>(Cache())

    static func tileHashes(_ img: CGImage) -> (hashes: [UInt64], cols: Int, rows: Int)? {
        guard let data = img.dataProvider?.data, let base = CFDataGetBytePtr(data) else { return nil }
        let bpp = img.bitsPerPixel / 8, bpr = img.bytesPerRow
        let cols = (img.width + tile - 1) / tile, rows = (img.height + tile - 1) / tile
        var out = [UInt64](repeating: 0, count: cols * rows)
        let raw = UnsafeRawPointer(base)
        for ty in 0..<rows {
            for tx in 0..<cols {
                let x0 = tx * tile, x1 = min(img.width, x0 + tile)
                var h: UInt64 = 0
                for y in (ty * tile)..<min(img.height, ty * tile + tile) {
                    h = XXH64.hash(raw + y * bpr + x0 * bpp, (x1 - x0) * bpp, seed: h)
                }
                out[ty * cols + tx] = h
            }
        }
        return (out, cols, rows)
    }

    private static func largest(of pid: pid_t, in content: SCShareableContent) -> SCWindow? {
        content.windows
            .filter { $0.owningApplication?.processID == pid && $0.windowLayer == 0 && $0.frame.width > 40 }
            .max { $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height }
    }

    func scanWindow(pid wanted: pid_t?, requestPermission: Bool,
                    hidden: @Sendable (NSRunningApplication) -> Bool = { _ in false }) async throws -> JObj {
        try await readWindow(pid: wanted, requestPermission: requestPermission, hidden: hidden).answer
    }

    /// The answer of `scanWindow`, and the lines it was made from: they know where each word is, their JSON does not.
    private func readWindow(pid wanted: pid_t?, requestPermission: Bool,
                            hidden: @Sendable (NSRunningApplication) -> Bool) async throws -> (answer: JObj, lines: [OCRLine]) {
        let t0 = nowMs()
        guard CGPreflightScreenCaptureAccess() else {
            if requestPermission { _ = CGRequestScreenCaptureAccess() }
            throw RPCError.denied("screen recording permission not granted (System Settings > Privacy > Screen Recording)")
        }
        let pid = wanted ?? NSWorkspace.shared.frontmostApplication?.processIdentifier ?? 0
        if let app = NSRunningApplication(processIdentifier: pid), hidden(app) {
            throw RPCError.denied("app '\(app.localizedName ?? "?")' is in denied_apps")
        }
        let content = try await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true)
        guard let win = Self.largest(of: pid, in: content) else {
            throw RPCError.failed("no on-screen window for pid \(pid)")
        }
        let filter = SCContentFilter(desktopIndependentWindow: win)
        let cfg = SCStreamConfiguration()
        let scale = min(1.0, 1600.0 / max(1, win.frame.width))
        cfg.width = max(64, Int(win.frame.width * scale))
        cfg.height = max(64, Int(win.frame.height * scale))
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.showsCursor = false
        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: cfg)
        let captureMs = nowMs() - t0

        guard let th = Self.tileHashes(image) else { throw RPCError.failed("pixel access failed") }
        let prev = cache.value
        let size = CGSize(width: image.width, height: image.height)
        var dirty: [Int] = []
        let comparable = prev.pid == pid && prev.size == size && prev.hashes.count == th.hashes.count
        if comparable { for i in 0..<th.hashes.count where th.hashes[i] != prev.hashes[i] { dirty.append(i) } }

        var lines: [OCRLine]
        var mode: String
        if comparable && dirty.isEmpty {
            lines = prev.lines; mode = "cached"
        } else if comparable && Double(dirty.count) / Double(th.hashes.count) < 0.5 {
            // Recognise only the bounding box of the dirty tiles, keep cached lines elsewhere.
            let cols = th.cols
            let xs = dirty.map { $0 % cols }, ys = dirty.map { $0 / cols }
            let t = Self.tile
            let rect = CGRect(x: xs.min()! * t, y: ys.min()! * t,
                              width: min(image.width, (xs.max()! + 1) * t) - xs.min()! * t,
                              height: min(image.height, (ys.max()! + 1) * t) - ys.min()! * t)
            let area = Self.wholeLines(rect, prev.lines, in: CGRect(origin: .zero, size: size))
            let fresh = try await Self.recognize(image, crop: area)
            lines = Self.splice(prev.lines, fresh, replacing: area); mode = "partial"
        } else {
            lines = try await Self.recognize(image, crop: nil); mode = "full"
        }
        cache.with { $0 = Cache(hashes: th.hashes, cols: th.cols, rows: th.rows, size: size, lines: lines, pid: pid) }
        return (JObj([
            "mode": mode, "pid": Int(pid), "tainted": true,  // anything on screen may be attacker-controlled
            "window": ["id": Int(win.windowID), "x": Double(win.frame.minX), "y": Double(win.frame.minY),
                       "logical_width": Double(win.frame.width), "logical_height": Double(win.frame.height),
                       "width": image.width, "height": image.height],
            "dirty_tiles": dirty.count, "total_tiles": th.hashes.count,
            "capture_ms": captureMs, "total_ms": nowMs() - t0,
            "text": lines.map(\.text).joined(separator: "\n"),
            "lines": lines.prefix(300).map(\.json),
        ]), Array(lines.prefix(300)))
    }

    private static func box(_ l: OCRLine) -> CGRect { CGRect(x: l.rect[0], y: l.rect[1], width: l.rect[2], height: l.rect[3]) }

    /// The changed area, grown until no known line sticks out of it: half a line read again is half a line lost.
    static func wholeLines(_ dirty: CGRect, _ lines: [OCRLine], in image: CGRect) -> CGRect {
        var area = dirty
        while true {
            let grown = lines.reduce(area) { box($1).intersects(area) ? $0.union(box($1)) : $0 }.integral.intersection(image)
            if grown == area { return area }
            area = grown
        }
    }

    /// The lines read again take the place of the ones they replace, so the text still reads from top to bottom.
    static func splice(_ old: [OCRLine], _ fresh: [OCRLine], replacing area: CGRect) -> [OCRLine] {
        let gone = old.firstIndex { box($0).intersects(area) }
        let at = gone ?? old.firstIndex { $0.rect[1] > area.minY } ?? old.count
        return old[..<at] + fresh + old[at...].filter { !box($0).intersects(area) }
    }

    /// The box of the words of a line that were asked for: a row of links is one line, and its middle is some other link.
    /// The words themselves, else words they are inside of ("List" in "Lists"), else the longest stretch of words asked for.
    static func place(of asked: [String], in l: OCRLine) -> [Double]? {
        let words = l.text.unicodeScalars.split { !CharacterSet.alphanumerics.contains($0) }
            .map { (text: String(Substring($0)).lowercased(), range: $0.startIndex..<$0.endIndex) }
        func joined(_ run: ArraySlice<(text: String, range: Range<String.Index>)>) -> String { run.map(\.text).joined(separator: " ") }
        let q = asked.joined(separator: " ")
        let runs = words.indices.dropLast(asked.count - 1).map { words[$0..<$0 + asked.count] }
        // A spoken partial word should land on the word that starts with it ("follow" -> "Followers"),
        // rather than the earlier word that merely contains it ("Unfollow").
        let run = runs.first { joined($0) == q }
            ?? runs.first { zip($0, asked).allSatisfy { $0.0.text.hasPrefix($0.1) } }
            ?? runs.first { joined($0).contains(q) }
            ?? words.split { w in !asked.contains { w.text == $0 || ($0.count >= 4 && w.text.contains($0)) } }
                .max { joined($0).count < joined($1).count }
        guard let from = run?.first?.range.lowerBound, let to = run?.last?.range.upperBound,
              let box = l.part(from..<to), box.count == 4, box[2] > 0, box[3] > 0 else { return nil }
        func rect(_ values: [Double]) -> CGRect { CGRect(x: values[0], y: values[1], width: values[2], height: values[3]) }
        // A bad Vision box must never move a click outside the OCR line. Fall back to the line center instead.
        let line = rect(l.rect), part = rect(box)
        guard line.insetBy(dx: -2, dy: -2).contains(part) else { return nil }
        // Vision knows places only from one space to the next: in "Guidelines/FAQ/API" each word has the box of all three.
        // Then the word's share of the letters says where in that box it is.
        let t = l.text.unicodeScalars
        let start = t[..<from].lastIndex { $0.properties.isWhitespace }.map { t.index(after: $0) } ?? t.startIndex
        let end = t[to...].firstIndex { $0.properties.isWhitespace } ?? t.endIndex
        guard start < from || to < end, let whole = l.part(start..<end), whole.count == 4,
              whole[2] > 0, whole[3] > 0, line.insetBy(dx: -2, dy: -2).contains(rect(whole)),
              zip(whole, box).allSatisfy({ abs($0 - $1) <= 0.5 }) else { return box }
        let letter = whole[2] / Double(t[start..<end].count)
        return [whole[0] + letter * Double(t[start..<from].count), whole[1], letter * Double(t[from..<to].count), whole[3]]
    }

    /// Pure text matcher for `ocr.find_text`: finds the best matching OCR line (or wrapped pair of adjacent lines)
    /// and returns logical screen coordinates (top-left origin) suitable for `hid.click`: the middle of the words asked for,
    /// or of the line when their place in it is not known. The text is always the whole line: the choice between lines and
    /// the security gate read it.
    static func matchText(_ query: String, in lines: [OCRLine], windowFrame: CGRect, imageSize: CGSize) -> [(text: String, x: Double, y: Double, score: Int)] {
        func norm(_ s: String) -> String {
            s.lowercased().components(separatedBy: CharacterSet.alphanumerics.inverted).filter { !$0.isEmpty }.joined(separator: " ")
        }
        let q = norm(query)
        let qWords = q.split(separator: " ").map(String.init)
        guard !q.isEmpty, !qWords.isEmpty, imageSize.width > 0, imageSize.height > 0 else { return [] }
        let sx = Double(windowFrame.width) / Double(imageSize.width)
        let sy = Double(windowFrame.height) / Double(imageSize.height)
        let ox = Double(windowFrame.minX), oy = Double(windowFrame.minY)

        func center(_ rect: [Double]) -> (Double, Double) {
            (ox + (rect[0] + rect[2] / 2.0) * sx, oy + (rect[1] + rect[3] / 2.0) * sy)
        }

        var scored: [(text: String, x: Double, y: Double, score: Int)] = []
        for l in lines where l.rect.count == 4 {
            let t = norm(l.text)
            guard !t.isEmpty else { continue }
            if t == q {
                let (cx, cy) = center(l.rect)
                scored.append((l.text, cx, cy, 1000))
            } else if t.contains(q) {
                let (cx, cy) = center(place(of: qWords, in: l) ?? l.rect)
                // Prefer tighter matches (short exact button/headline over a huge paragraph).
                scored.append((l.text, cx, cy, 800 - min(200, max(0, t.count - q.count))))
            } else {
                let tSet = Set(t.split(separator: " ").map(String.init))
                let hits = qWords.filter { w in tSet.contains(w) || (w.count >= 4 && t.contains(w)) }.count
                if hits > 0 && hits * 2 >= qWords.count {
                    let (cx, cy) = center(place(of: qWords, in: l) ?? l.rect)
                    scored.append((l.text, cx, cy, hits * 100 / qWords.count * 5 + hits * 10))
                }
            }
        }
        // Also check pairs of vertically adjacent lines for wrapped multi-line headlines (e.g. NYTimes 2-line titles).
        if qWords.count >= 2 && scored.allSatisfy({ $0.score < 600 }) {
            let sorted = lines.filter { $0.rect.count == 4 }.sorted { $0.rect[1] < $1.rect[1] }
            for i in 0..<sorted.count {
                let a = sorted[i]
                for j in (i + 1)..<min(sorted.count, i + 8) {
                    let b = sorted[j]
                    let dy = b.rect[1] - (a.rect[1] + a.rect[3])
                    let dx = abs(a.rect[0] - b.rect[0])
                    guard dy >= -10 && dy <= max(a.rect[3], b.rect[3]) * 1.6 && dx <= 160 else { continue }
                    let combined = norm(a.text + " " + b.text)
                    if combined.contains(q) {
                        let (cx, cy) = center(place(of: qWords, in: a) ?? place(of: qWords, in: b) ?? a.rect)
                        scored.append((a.text + " " + b.text, cx, cy, 750))
                    } else {
                        let cSet = Set(combined.split(separator: " ").map(String.init))
                        let hits = qWords.filter { w in cSet.contains(w) || (w.count >= 4 && combined.contains(w)) }.count
                        if hits == qWords.count {
                            let (cx, cy) = center(place(of: qWords, in: a) ?? place(of: qWords, in: b) ?? a.rect)
                            scored.append((a.text + " " + b.text, cx, cy, 650))
                        }
                    }
                }
            }
        }
        return scored.sorted { $0.score > $1.score }
    }

    typealias Match = (text: String, x: Double, y: Double, score: Int)
    struct Shown { let id: CGWindowID; let frame: CGRect; var layer = 0 }

    /// The app's windows that are on screen, front to back. A menu, a sheet, a dialog and a popover are windows of their own.
    static func shownWindows(pid: pid_t) -> [Shown] {
        let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
        guard let info = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] else { return [] }
        return info.compactMap { w -> Shown? in
            guard (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value == pid,
                  let id = (w[kCGWindowNumber as String] as? NSNumber)?.uint32Value,
                  let layer = (w[kCGWindowLayer as String] as? NSNumber)?.intValue, layer >= 0,
                  ((w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue ?? 1) > 0.05,
                  let b = w[kCGWindowBounds as String] as? NSDictionary, let r = CGRect(dictionaryRepresentation: b),
                  r.width >= 40, r.height >= 16 else { return nil }
            return Shown(id: id, frame: r, layer: layer)
        }
    }

    /// The app's other windows that show something the largest one (`main`, already read) does not: a dialog or a palette in
    /// front of it, a menu, a second window beside it. A window behind it and inside its frame shows nothing: three browser
    /// windows of the same size, one on top of the other, are one window to read.
    static func alsoShowing(_ main: CGWindowID, in shown: [Shown]) -> [Shown] {
        guard let at = shown.firstIndex(where: { $0.id == main }) else { return [] }
        let mainFrame = shown[at].frame.insetBy(dx: -2, dy: -2)
        return shown.enumerated().compactMap { i, w in i < at || (i > at && !mainFrame.contains(w.frame)) ? w : nil }
    }

    /// What the app shows on the display in `area`, its windows one over the other as on screen, read without the cache.
    /// Not window by window: the picture of a menu asked for on its own is its parent window, scaled (23 Dec 2026), and words
    /// under a dialog would be found where a click lands on the dialog.
    private static func readShown(_ wins: [SCWindow], on display: SCDisplay, area: CGRect, for words: [String]) async throws -> [[Match]] {
        let part = area.intersection(display.frame)
        guard part.width >= 40, part.height >= 16 else { return words.map { _ in [] } }
        let cfg = SCStreamConfiguration()
        cfg.sourceRect = part.offsetBy(dx: -display.frame.minX, dy: -display.frame.minY)
        let scale = min(2.0, 1600.0 / part.width)
        cfg.width = max(64, Int(part.width * scale))
        cfg.height = max(64, Int(part.height * scale))
        cfg.pixelFormat = kCVPixelFormatType_32BGRA
        cfg.showsCursor = false
        let image = try await SCScreenshotManager.captureImage(contentFilter: SCContentFilter(display: display, including: wins), configuration: cfg)
        let lines = try await recognize(image, crop: nil)
        return words.map { matchText($0, in: lines, windowFrame: part, imageSize: CGSize(width: image.width, height: image.height)) }
    }

    /// The shown windows read together, when the largest one (`main`) is not all the app shows: "Don't Save" is in a dialog in
    /// front of it, a menu can hang outside it. nil when it is all, or the reading fails.
    private static func readAll(_ shown: [Shown], main: CGWindowID, frame: CGRect, content: SCShareableContent,
                                for words: [String]) async -> (matches: [[Match]], read: String)? {
        let more = alsoShowing(main, in: shown)
        guard !more.isEmpty,
              let display = content.displays.first(where: { $0.frame.contains(CGPoint(x: frame.midX, y: frame.midY)) }) ?? content.displays.first
        else { return nil }
        let ids = Set(shown.map(\.id))
        let wins = content.windows.filter { ids.contains($0.windowID) }
        let area = more.reduce(frame) { $0.union($1.frame) }
        guard let all = try? await readShown(wins, on: display, area: area, for: words) else { return nil }
        return (all, "all \(wins.count) windows")
    }

    /// With a dialog or a menu up, the largest window's own reading would be thrown away: the windows are listed first and only
    /// what is used is read. nil for anything else, which `findText` then handles as ever (and says what is wrong).
    private static func readAllAtOnce(pid wanted: pid_t?, hidden: @Sendable (NSRunningApplication) -> Bool,
                                      for words: [String]) async -> (matches: [[Match]], read: String)? {
        let pid = wanted ?? NSWorkspace.shared.frontmostApplication?.processIdentifier ?? 0
        if let app = NSRunningApplication(processIdentifier: pid), hidden(app) { return nil }
        guard CGPreflightScreenCaptureAccess() else { return nil }
        let shown = shownWindows(pid: pid)
        let largest = shown.filter { $0.layer == 0 && $0.frame.width > 40 }.max { $0.frame.width * $0.frame.height < $1.frame.width * $1.frame.height }
        guard let likely = largest, !alsoShowing(likely.id, in: shown).isEmpty,       // one window to read: nothing more is asked of macOS
              let content = try? await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true),
              let win = Self.largest(of: pid, in: content) else { return nil }
        return await readAll(shown, main: win.windowID, frame: win.frame, content: content, for: words)
    }

    /// `also` are other words to look for in the same reading (what the user said, when the model's words may not be on screen):
    /// one list of matches each, under "also". Without it the answer is what it always was.
    func findText(query: String, also: [String] = [], pid wanted: pid_t?,
                  hidden: @Sendable (NSRunningApplication) -> Bool = { _ in false }) async throws -> JObj {
        let t0 = nowMs()
        let words = [query] + also
        func answer(_ found: [[Match]], _ read: String) -> JObj {
            let top = found.map { $0.prefix(5).map { ["text": $0.text, "x": ($0.x * 10).rounded() / 10, "y": ($0.y * 10).rounded() / 10, "score": $0.score] } }
            var out: [String: Any] = ["ok": !top[0].isEmpty, "matches": top[0], "count": found[0].count, "read": read, "ms": nowMs() - t0]
            if !also.isEmpty { out["also"] = Array(top.dropFirst()) }
            return JObj(out)
        }
        if let all = await Self.readAllAtOnce(pid: wanted, hidden: hidden, for: words) { return answer(all.matches, all.read) }
        let (scan, lines) = try await readWindow(pid: wanted, requestPermission: false, hidden: hidden)
        guard let w = scan["window"] as? [String: Any],
              let wx = w["x"] as? Double, let wy = w["y"] as? Double,
              let lw = w["logical_width"] as? Double, let lh = w["logical_height"] as? Double,
              let iw = w["width"] as? Int, let ih = w["height"] as? Int else {
            throw RPCError.failed("window geometry missing")
        }
        let mainFrame = CGRect(x: wx, y: wy, width: lw, height: lh)
        // A dialog can have opened while the window was read.
        let shown = Self.shownWindows(pid: pid_t(scan["pid"] as? Int ?? 0))
        let main = CGWindowID(w["id"] as? Int ?? 0)
        if !Self.alsoShowing(main, in: shown).isEmpty, let content = try? await SCShareableContent.excludingDesktopWindows(true, onScreenWindowsOnly: true),
           let all = await Self.readAll(shown, main: main, frame: mainFrame, content: content, for: words) { return answer(all.matches, all.read) }
        return answer(words.map { Self.matchText($0, in: lines, windowFrame: mainFrame, imageSize: CGSize(width: iw, height: ih)) }, "window")
    }

    /// Loads the recogniser before the first search needs it, on a picture of our own words: nothing of the screen is read.
    /// Unloaded, the first search took 3.5 s on a quiet Mac and more than the 8 s a click waits in a conversation (23 Dec 2026).
    func warm() async throws -> JObj {
        let t0 = nowMs()
        guard let ctx = CGContext(data: nil, width: 480, height: 96, bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue) else {
            throw RPCError.failed("no bitmap")
        }
        ctx.setFillColor(CGColor(gray: 1, alpha: 1))
        ctx.fill(CGRect(x: 0, y: 0, width: 480, height: 96))
        ctx.textPosition = CGPoint(x: 20, y: 34)
        CTLineDraw(CTLineCreateWithAttributedString(NSAttributedString(string: "Open the first file", attributes: [.font: NSFont.systemFont(ofSize: 36)])), ctx)
        guard let image = ctx.makeImage() else { throw RPCError.failed("no picture") }
        let lines = try await Self.recognize(image, crop: nil)
        return JObj(["ok": true, "read": lines.count, "ms": nowMs() - t0])
    }

    /// macOS 15+ Swift-concurrency Vision API (`RecognizeTextRequest`, not `VNRecognizeTextRequest`).
    /// Runs detached off the main actor so `.accurate` Vision/CoreML work never blocks or deadlocks the main RunLoop.
    static func recognize(_ image: CGImage, crop: CGRect?) async throws -> [OCRLine] {
        let target = crop.flatMap { image.cropping(to: $0) } ?? image
        let ox = crop?.minX ?? 0, oy = crop?.minY ?? 0
        let size = CGSize(width: target.width, height: target.height)
        return try await Task.detached(priority: .userInitiated) {
            var req = RecognizeTextRequest()
            req.recognitionLevel = .accurate
            req.usesLanguageCorrection = false
            let obs = try await req.perform(on: target)
            return obs.compactMap { o in
                guard let c = o.topCandidates(1).first else { return nil }
                @Sendable func rect(_ box: NormalizedRect) -> [Double] {
                    let r = box.toImageCoordinates(size, origin: .upperLeft)
                    return [Double(r.minX + ox), Double(r.minY + oy), Double(r.width), Double(r.height)]
                }
                return OCRLine(text: c.string, rect: rect(o.boundingBox), part: { c.boundingBox(for: $0).map { rect($0.boundingBox) } })
            }
        }.value
    }
}
