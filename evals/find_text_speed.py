"""`ocr.find_text`, old against new: the same answers, and how many times the screen is read for them. One to two minutes.

The real `LocalOCR.swift` of both versions is built against a pretend screen: windows drawn in memory, a pretend window list
and pretend captures. Nothing of the real screen is read and no permission is needed. Vision is the real one for the times
and left out for the answers, so that hundreds of window layouts can be tried.

    cd orchestrator && uv run python ../evals/find_text_speed.py [--base c2d4770] [--layouts 800] [--reps 5] [--still]

The times are reading and matching only: a capture cannot be taken here (hunt of 24 Dec 2026: 130 to 210 ms each on the real
screen), so the captures are counted instead. `--still` leaves each picture exactly as the one before, so that the old second
reading comes out of the cache; on the real screen that never happened (0 of 7 repeat searches).
"""
import argparse
import json
import os
import random
import statistics
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = "macos-daemon/Sources/VoiceOSDaemon"
HALF = 300                                               # a line with less than half the words is not a match (tools.py)

SCREEN = r'''
import AppKit
import CoreVideo

struct Win { let id: CGWindowID; let frame: CGRect; let layer: Int; let alpha: Double; let pid: pid_t; let lines: [(String, Double, Double, Double)] }

enum Fake {
    nonisolated(unsafe) static var wins: [Win] = []          // front to back
    nonisolated(unsafe) static var display = CGRect(x: 0, y: 0, width: 1512, height: 982)
    nonisolated(unsafe) static var stub = false, still = false, failShown = false, permitted = true
    nonisolated(unsafe) static var readings = 0, captures = 0, shots = 0, drawMs = 0.0
    nonisolated(unsafe) static var seen: [OCRLine] = []
    static func stubbed(_ crop: CGRect?) -> [OCRLine] {
        seen.filter { l in crop.map { $0.intersects(CGRect(x: l.rect[0], y: l.rect[1], width: l.rect[2], height: l.rect[3])) } ?? true }
    }

    static func draw(_ parts: [Win], of area: CGRect, width: Int, height: Int) -> CGImage {
        let t0 = nowMs()
        let ctx = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: width * 4, space: CGColorSpaceCreateDeviceRGB(),
                            bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue)!
        ctx.setFillColor(CGColor(gray: 0.3, alpha: 1)); ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
        let sx = Double(width) / area.width, sy = Double(height) / area.height
        func box(_ r: CGRect) -> CGRect { CGRect(x: (r.minX - area.minX) * sx, y: (r.minY - area.minY) * sy, width: r.width * sx, height: r.height * sy) }
        func up(_ r: CGRect) -> CGRect { CGRect(x: r.minX, y: Double(height) - r.maxY, width: r.width, height: r.height) }
        seen = []
        for w in parts.reversed() where w.alpha > 0.05 {
            let b = box(w.frame)
            ctx.saveGState(); ctx.clip(to: up(b))
            ctx.setFillColor(CGColor(gray: 0.98, alpha: 1)); ctx.fill(up(b))
            ctx.setStrokeColor(CGColor(gray: 0.5, alpha: 1)); ctx.stroke(up(b))
            seen.removeAll { b.contains(CGPoint(x: $0.rect[0] + $0.rect[2] / 2, y: $0.rect[1] + $0.rect[3] / 2)) }     // covered
            for (text, x, y, size) in w.lines {
                let r = box(CGRect(x: w.frame.minX + x, y: w.frame.minY + y, width: Double(text.count) * size * 0.55, height: size * 1.25))
                if !b.contains(CGPoint(x: r.midX, y: r.midY)) || r.midX < 0 || r.midX > Double(width) || r.midY < 0 || r.midY > Double(height) { continue }
                seen.append(OCRLine(text: text, rect: [r.minX, r.minY, r.width, r.height]))
                if stub {
                    let h = text.utf8.reduce(UInt32(7)) { $0 &* 31 &+ UInt32($1) }
                    ctx.setFillColor(CGColor(srgbRed: Double(h & 255) / 255, green: Double((h >> 8) & 255) / 255, blue: Double((h >> 16) & 255) / 255, alpha: 1))
                    ctx.fill(up(r))
                } else {
                    let font = NSFont.systemFont(ofSize: size * sy)
                    ctx.textPosition = CGPoint(x: r.minX, y: Double(height) - r.minY - size * sy)
                    CTLineDraw(CTLineCreateWithAttributedString(NSAttributedString(string: text, attributes: [.font: font])), ctx)
                }
            }
            ctx.restoreGState()
        }
        seen.sort { $0.rect[1] != $1.rect[1] ? $0.rect[1] < $1.rect[1] : $0.rect[0] < $1.rect[0] }
        shots += 1
        if !still {                                           // as on the real screen, no two pictures are exactly alike
            let p = ctx.data!.assumingMemoryBound(to: UInt8.self)
            for y in stride(from: 1, to: height, by: 64) { for x in stride(from: 1, to: width, by: 64) { p[(y * width + x) * 4] = UInt8(200 + shots % 50) } }
        }
        let img = ctx.makeImage()!
        drawMs += nowMs() - t0
        return img
    }
}

final class SCRunningApplication: @unchecked Sendable { let processID: pid_t; init(_ p: pid_t) { processID = p } }
final class SCWindow: @unchecked Sendable {
    let win: Win
    init(_ w: Win) { win = w }
    var windowID: CGWindowID { win.id }
    var frame: CGRect { win.frame }
    var windowLayer: Int { win.layer }
    var owningApplication: SCRunningApplication? { SCRunningApplication(win.pid) }
}
final class SCDisplay: @unchecked Sendable { let frame: CGRect; init(_ f: CGRect) { frame = f } }
final class SCContentFilter: @unchecked Sendable {
    let one: SCWindow?, many: [SCWindow]
    init(desktopIndependentWindow w: SCWindow) { one = w; many = [] }
    init(display: SCDisplay, including: [SCWindow]) { one = nil; many = including }
}
final class SCStreamConfiguration: @unchecked Sendable { var width = 0, height = 0; var pixelFormat: OSType = 0; var showsCursor = true; var sourceRect = CGRect.zero }
final class SCShareableContent: @unchecked Sendable {
    let windows = Fake.wins.map(SCWindow.init), displays = [SCDisplay(Fake.display)]
    static func excludingDesktopWindows(_: Bool, onScreenWindowsOnly: Bool) async throws -> SCShareableContent { SCShareableContent() }
}
enum SCScreenshotManager {
    static func captureImage(contentFilter f: SCContentFilter, configuration c: SCStreamConfiguration) async throws -> CGImage {
        Fake.captures += 1
        if let w = f.one { return Fake.draw([w.win], of: w.frame, width: c.width, height: c.height) }
        if Fake.failShown { throw RPCError.failed("no picture of the display") }
        let ids = Set(f.many.map(\.windowID))
        return Fake.draw(Fake.wins.filter { ids.contains($0.id) }, of: c.sourceRect.offsetBy(dx: Fake.display.minX, dy: Fake.display.minY), width: c.width, height: c.height)
    }
}
func CGPreflightScreenCaptureAccess() -> Bool { Fake.permitted }
func CGRequestScreenCaptureAccess() -> Bool { false }
func CGWindowListCopyWindowInfo(_: CGWindowListOption, _: CGWindowID) -> CFArray? {
    Fake.wins.map { w in [kCGWindowOwnerPID as String: NSNumber(value: w.pid), kCGWindowNumber as String: NSNumber(value: w.id), kCGWindowLayer as String: NSNumber(value: w.layer),
                          kCGWindowAlpha as String: NSNumber(value: w.alpha), kCGWindowBounds as String: w.frame.dictionaryRepresentation] as [String: Any] } as CFArray
}
'''

MAIN = r'''
import AppKit

let ocr = LocalOCR()
_ = try? await ocr.warm()
while let line = readLine() {
    let s = try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
    func rect(_ a: Any?) -> CGRect { let v = a as! [NSNumber]; return CGRect(x: v[0].doubleValue, y: v[1].doubleValue, width: v[2].doubleValue, height: v[3].doubleValue) }
    let denied = s["denied"] as? Bool ?? false
    let pid: pid_t = denied ? NSWorkspace.shared.runningApplications[0].processIdentifier : 4242
    Fake.wins = (s["windows"] as! [[String: Any]]).map { w in
        Win(id: CGWindowID(w["id"] as! Int), frame: rect(w["frame"]), layer: w["layer"] as? Int ?? 0, alpha: w["alpha"] as? Double ?? 1, pid: (w["other"] as? Bool ?? false) ? 7 : pid,
            lines: (w["lines"] as! [[Any]]).map { ($0[0] as! String, ($0[1] as! NSNumber).doubleValue, ($0[2] as! NSNumber).doubleValue, ($0[3] as! NSNumber).doubleValue) })
    }
    Fake.stub = s["stub"] as? Bool ?? false
    Fake.still = s["still"] as? Bool ?? false
    Fake.failShown = s["fail_shown"] as? Bool ?? false
    Fake.permitted = !(s["no_permission"] as? Bool ?? false)
    let words = s["words"] as! [String]
    func ask(_ q: String, _ also: [String]) async -> [String: Any] {
        do {
            #if NEW
            var d = try await ocr.findText(query: q, also: also, pid: pid, hidden: { _ in denied }).d
            #else
            var d = try await ocr.findText(query: q, pid: pid, hidden: { _ in denied }).d
            #endif
            d["ms"] = nil
            return d
        } catch let e as RPCError { return ["error": e.message.hasPrefix("app '") ? "denied" : e.message] } catch { return ["error": "\(error)"] }
    }
    Fake.readings = 0; Fake.captures = 0; Fake.drawMs = 0
    var out: [String: Any] = [:]
    let t0 = nowMs()
    if s["plain"] as? Bool ?? false {
        out["a"] = await ask(words[0], [])
    } else {
        #if NEW
        out["a"] = await ask(words[0], Array(words.dropFirst()))
        #else
        let a = await ask(words[0], [])
        out["a"] = a
        // The orchestrator looked a second time only when the first words were not there; `both` asks anyway, to compare.
        let found = (a["matches"] as? [[String: Any]] ?? []).contains { ($0["score"] as? Int ?? 0) >= HALF }
        if words.count > 1, a["error"] == nil, s["both"] as? Bool ?? false || !found { out["b"] = await ask(words[1], []) }
        #endif
    }
    out["ms"] = nowMs() - t0 - Fake.drawMs
    out["readings"] = Fake.readings; out["captures"] = Fake.captures
    print(String(data: try! JSONSerialization.data(withJSONObject: out), encoding: .utf8)!)
    fflush(stdout)
}
'''.replace("HALF", str(HALF))


def build(tmp: Path, name: str, ocr: str) -> subprocess.Popen:
    d = tmp / name
    d.mkdir()
    hook = "static func recognize(_ image: CGImage, crop: CGRect?) async throws -> [OCRLine] {\n"
    assert "import ScreenCaptureKit\n" in ocr and hook in ocr, "LocalOCR.swift has changed its shape"
    ocr = ocr.replace("import ScreenCaptureKit\n", "import CoreVideo\n").replace(hook, hook + "        Fake.readings += 1; if Fake.stub { return Fake.stubbed(crop) }\n")
    for file, text in (("LocalOCR.swift", ocr), ("Screen.swift", SCREEN), ("main.swift", MAIN), ("RPC.swift", (ROOT / SOURCES / "IPC/RPC.swift").read_text())):
        (d / file).write_text(text)
    subprocess.run(["swiftc", "-O", "-swift-version", "5", *(["-D", "NEW"] if name == "new" else []), "-o", "run",
                    "RPC.swift", "LocalOCR.swift", "Screen.swift", "main.swift"], cwd=d, check=True)
    return subprocess.Popen([str(d / "run")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)


def ask(p: subprocess.Popen, scene: dict) -> dict:
    p.stdin.write(json.dumps(scene) + "\n")
    p.stdin.flush()
    return json.loads(p.stdout.readline())


# -- many layouts -----------------------------------------------------------------------------------------
WORDS = "save cancel don't open the first file new tab search settings export report window share delete draft price chip ban".split()


def phrase(r: random.Random, n: int) -> str:
    return " ".join(r.choice(WORDS) for _ in range(n)).capitalize()


def some_lines(r: random.Random, w: float, h: float) -> list:
    n = 330 if r.random() < 0.03 else r.randint(0, 14)         # past 300 lines the window's own reading is cut short
    return [[phrase(r, r.randint(1, 4)), r.uniform(0, max(1, w - 60)), r.uniform(0, max(1, h - 16)), r.choice((11, 13, 20))] for _ in range(n)]


def layout(seed: int) -> dict:
    r = random.Random(seed)
    mw, mh = (r.uniform(50, 220), r.uniform(40, 120)) if r.random() < 0.1 else (r.uniform(500, 1400), r.uniform(350, 900))
    mx, my = r.uniform(-200, 500), r.uniform(0, 300)
    windows = [{"frame": [mx, my, mw, mh]}]
    for _ in range(r.choice((0, 0, 1, 1, 2, 3))):
        kind = r.choice(("dialog", "menu", "beside", "stacked", "behind", "tiny", "unseen", "off", "other"))
        w, h, x, y = r.uniform(150, 500), r.uniform(80, 300), mx + r.uniform(0, mw / 2), my + r.uniform(0, mh / 2)
        win = {"frame": [x, y, min(w, mw), min(h, mh)]}
        if kind == "menu":
            win = {"frame": [mx + r.uniform(0, mw), my + mh - 40, 220, 300], "layer": 101}
        elif kind == "beside":
            win = {"frame": [mx + mw + r.uniform(-50, 100), my, w, h]}
        elif kind == "stacked":
            win = {"frame": [mx, my, mw, mh]}
        elif kind == "tiny":
            win = {"frame": [x, y, 39 if r.random() < 0.5 else 60, 20]}
        elif kind == "unseen":
            win["alpha"] = 0.0
        elif kind == "off":
            win = {"frame": [1600, 1000, w, h]}
        elif kind == "other":
            win["other"] = True                                   # another app's: never read
        at = len(windows) if kind == "behind" else r.randint(0, len(windows))     # front to back
        windows.insert(at, win)
    for i, w in enumerate(windows):
        w["id"] = i + 1
        w["lines"] = some_lines(r, w["frame"][2], w["frame"][3])
    on_screen = [line[0] for w in windows for line in w["lines"]]
    words = [r.choice(on_screen).lower() if on_screen and r.random() < 0.5 else phrase(r, r.randint(1, 3)).lower() for _ in range(2)]
    if r.random() < 0.2:
        words[0] = "nowhere at all"
    return {"windows": windows, "words": words, "stub": True, "still": r.random() < 0.3, "fail_shown": r.random() < 0.08,
            "denied": r.random() < 0.02, "no_permission": r.random() < 0.02}


def compare(old: subprocess.Popen, new: subprocess.Popen, n: int) -> None:
    differ, tally = [], {"shown read together": 0, "errors": 0, "found": 0, "old readings": 0, "new readings": 0}
    for seed in range(n):
        scene = layout(seed)
        o, x = ask(old, {**scene, "both": True}), ask(new, scene)
        a, got = o["a"], dict(x["a"])
        also = got.pop("also", None)
        bad = a != got or ("error" not in a and also != [o["b"]["matches"]])
        plain = {**scene, "words": scene["words"][:1], "plain": True}           # an older orchestrator: the same answer as before
        bad = bad or ask(old, plain)["a"] != ask(new, plain)["a"]
        if bad:
            differ.append(seed)
        tally["errors"] += "error" in a
        tally["found"] += bool(a.get("matches"))
        tally["shown read together"] += str(a.get("read", "")).startswith("all")
        tally["old readings"] += o["readings"]
        tally["new readings"] += x["readings"]
    print(f"{n} layouts, answers that differ: {len(differ)} {differ[:10]}; {tally}")


# -- times, with the real reader -----------------------------------------------------------------------------
def page(width: int, height: int) -> dict:
    r = random.Random(1)
    nouns = "market summit council harvest orbit museum transit reactor orchard glacier senate vaccine tariff stadium archive".split()
    lines = [[f"{r.choice(nouns).capitalize()} {r.choice(nouns)} {r.choice(nouns)} report number {c * 100 + i}", 20 + c * 700, 14 + i * 19.5, 13]
             for c in (0, 1) for i in range(int((height - 30) / 19.5))]
    lines[30] = ["Semiconductor export ban widens", 20, lines[30][2], 13]
    return {"id": 1, "frame": [36, 40, width, height], "lines": lines}


DIALOG = {"id": 2, "frame": [520, 380, 460, 180], "lines": [["Do you want to keep this draft?", 40, 30, 15], ["Delete draft", 40, 120, 14],
                                                           ["Cancel", 200, 120, 14], ["Keep draft", 320, 120, 14]]}
TINY = {"id": 1, "frame": [600, 400, 220, 90], "lines": [["Delete draft", 16, 20, 14], ["Cancel", 140, 55, 14]]}
NOWHERE = ["purple elephant", "purple elephant parade"]


def same(a: list, b: list) -> bool:
    """The same lines in the same order, within 2 points: the reader does not put a box on exactly the same pixel twice."""
    return len(a) == len(b) and all(m["text"] == n["text"] and m["score"] == n["score"] and abs(m["x"] - n["x"]) <= 2 and abs(m["y"] - n["y"]) <= 2
                                    for m, n in zip(a, b))


def times(old: subprocess.Popen, new: subprocess.Popen, reps: int, still: bool) -> None:
    main = page(1440, 900)
    cases = []
    for name, windows, there in (("dense page", [main], "semiconductor export ban"), ("page + dialog", [DIALOG, main], "keep draft"),
                                 ("tiny window", [TINY], "delete draft")):
        for how, words in (("found first", [there, NOWHERE[0]]), ("by the user's words", [NOWHERE[0], there]), ("not found", NOWHERE)):
            cases.append((f"{name}, {how}", {"windows": windows, "words": words, "still": still}))
    print(f"\n{'':38}{'old: readings captures   ms median (worst)':44}new: readings captures   ms median (worst)    n={reps} load {os.getloadavg()[0]:.0f}")
    for name, scene in cases:
        got: dict[str, list] = {"old": [], "new": []}
        for i in range(reps + 1):
            for key, p in (("old", old), ("new", new))[:: 1 if i % 2 else -1]:
                got[key].append(ask(p, scene))
        cells = []
        for key in ("old", "new"):
            rows = got[key][1:]                                      # the first round only warms
            ms = [r["ms"] for r in rows]
            cells.append(f"{rows[-1]['readings']:>9}{rows[-1]['captures']:>9}{statistics.median(ms):>10.0f} ({max(ms):.0f})")
        o, x = got["old"][-1], got["new"][-1]
        chosen = [[m for m in first if m["score"] >= HALF] or [m for m in second if m["score"] >= HALF] for first, second in
                  ((o["a"]["matches"], o.get("b", {}).get("matches", [])), (x["a"]["matches"], (x["a"].get("also") or [[]])[0]))]
        print(f"{name:38}{cells[0]:44}{cells[1]}   {len(chosen[1])} found" + ("" if same(*chosen) else f"   ANSWERS DIFFER {chosen}"))


def main() -> None:
    args = argparse.ArgumentParser()
    args.add_argument("--base", default="c2d4770")
    args.add_argument("--layouts", type=int, default=800)
    args.add_argument("--reps", type=int, default=5)
    args.add_argument("--still", action="store_true")
    a = args.parse_args()
    base = subprocess.run(["git", "show", f"{a.base}:{SOURCES}/Vision/LocalOCR.swift"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    with tempfile.TemporaryDirectory() as tmp:
        old = build(Path(tmp), "old", base)
        new = build(Path(tmp), "new", (ROOT / SOURCES / "Vision/LocalOCR.swift").read_text())
        compare(old, new, a.layouts)
        times(old, new, a.reps, a.still)
        for p in (old, new):
            p.stdin.close()
            p.wait()


if __name__ == "__main__":
    main()
