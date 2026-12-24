// The window of `evals/click_test.py --buttons`: real buttons that show no words, one of them blue. Seven stand apart, twelve
// are a toolbar with 8 points between them (the palette of `live_e2e.py aim`, on the real screen). A click on the blue one
// lights the next. Every hit and miss goes to the log given as the first argument. Not run by itself.
import AppKit

let logPath = CommandLine.arguments[1]
let seconds = Double(CommandLine.arguments[2]) ?? 60
let order = [3, 6, 9, 0, 16, 5, 12, 1, 18, 4, 7, 2]
let names = ["Brush", "Pencil", "Eraser", "Fill", "Line", "Curve", "Shape", "Crop", "Rotate", "Flip", "Mirror", "Blur", "Sharpen",
             "Smudge", "Clone", "Heal", "Dodge", "Burn", "Sponge"]
let grey = NSColor(srgbRed: 0.73, green: 0.74, blue: 0.78, alpha: 1).cgColor
let blue = NSColor(srgbRed: 0.12, green: 0.44, blue: 0.92, alpha: 1).cgColor
FileManager.default.createFile(atPath: logPath, contents: nil)
let out = FileHandle(forWritingAtPath: logPath)!
out.seekToEndOfFile()

func log(_ d: [String: Any]) {
    var e = d
    e["t"] = Date().timeIntervalSince1970
    out.write(try! JSONSerialization.data(withJSONObject: e))
    out.write("\n".data(using: .utf8)!)
}

final class Board: NSView {
    var buttons: [NSButton] = []
    var n = 0
    var shownAt = Date()
    var lit: Int { order[n % order.count] }
    override var isFlipped: Bool { true }

    func build() {
        wantsLayer = true
        layer?.backgroundColor = NSColor(srgbRed: 0.96, green: 0.96, blue: 0.97, alpha: 1).cgColor
        let boxes = (0..<7).map { CGRect(x: 90 + $0 * 150, y: 110, width: 44, height: 44) }
                  + (0..<12).map { CGRect(x: 310 + $0 * 52, y: 360, width: 44, height: 44) }
        for (i, f) in boxes.enumerated() {
            let b = NSButton(frame: f)
            b.title = ""; b.isBordered = false; b.wantsLayer = true
            b.layer?.cornerRadius = 22
            b.tag = i; b.target = self; b.action = #selector(pressed(_:))
            b.setAccessibilityLabel(names[i])
            addSubview(b); buttons.append(b)
        }
        show()
    }

    func middle(_ i: Int) -> [Double] {
        let r = window!.convertToScreen(buttons[i].convert(buttons[i].bounds, to: nil))
        let top = NSScreen.screens[0].frame.height
        return [Double(r.midX), Double(top - r.midY)]
    }

    func show() {
        for (i, b) in buttons.enumerated() { b.layer?.backgroundColor = i == lit ? blue : grey }
        shownAt = Date()
        if window != nil { log(["kind": "shown", "button": lit, "at": middle(lit)]) }
    }

    @objc func pressed(_ b: NSButton) {
        if b.tag == lit {
            log(["kind": "hit", "button": b.tag, "reaction": Date().timeIntervalSince(shownAt)])
            n += 1; show()
        } else {
            log(["kind": "miss", "on": "another button", "button": b.tag, "want": lit])
        }
    }

    override func mouseDown(with e: NSEvent) { log(["kind": "miss", "on": "nothing", "want": lit]) }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let win = NSWindow(contentRect: NSRect(x: 300, y: 330, width: 1100, height: 500), styleMask: [.titled], backing: .buffered, defer: false)
win.title = "voice-os click test"
win.level = .floating
let board = Board(frame: NSRect(x: 0, y: 0, width: 1100, height: 500))
win.contentView = board
board.build()
win.makeKeyAndOrderFront(nil)
app.activate(ignoringOtherApps: true)
DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) {
    app.activate(ignoringOtherApps: true)       // once more: a window opened while another app is being typed in stays behind
    win.makeKeyAndOrderFront(nil)
    let r = win.convertToScreen(board.convert(board.bounds, to: nil)), top = NSScreen.screens[0].frame.height
    log(["kind": "window", "x": Double(r.minX), "y": Double(top - r.maxY), "w": Double(r.width), "h": Double(r.height),
         "buttons": (0..<board.buttons.count).map { board.middle($0) }])
    board.show()
}
DispatchQueue.main.asyncAfter(deadline: .now() + seconds) { app.terminate(nil) }
app.run()
