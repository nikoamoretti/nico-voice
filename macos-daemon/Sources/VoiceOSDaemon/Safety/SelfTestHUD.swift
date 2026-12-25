import AppKit

extension SelfTest {
    /// The status panel as Auto Layout really lays it out. It is never put on a screen here.
    @MainActor static func hudChecks(_ check: (String, Bool, String) -> Void) {
        let hud = HUDPanel()
        let screens = [NSRect(x: 0, y: 0, width: 1800, height: 1130), NSRect(x: -1024, y: 300, width: 1024, height: 740), NSRect(x: 0, y: 0, width: 400, height: 700)]
        let long = String(repeating: "the harbour stays closed until Friday ", count: 11)
        let texts = ["", "Listening…", long, String(repeating: "x", count: 400), String(repeating: "👩‍👩‍👧‍👦🇫🇷", count: 80),
                     String(repeating: "الميناء مغلق حتى يوم الجمعة ", count: 14), "one line\nand another\n" + long]
        let badges = ["", "LIVE", "SPEAKING", "ACTING", "TEXT", "CONFIRM", "STOPPED", "LOCAL", "GEMINI"]

        var wide: [String] = [], off: [String] = [], hidden: [String] = []
        for vf in screens {
            for style in [HUDStyle.info, .running, .done, .error, .confirm, .kill] {
                for badge in badges {
                    for (i, text) in texts.enumerated() {
                        for detail in ["", "read the page"] {
                            hud.lay(title: text, detail: detail, style: style, badge: badge, in: vf)
                            let at = hud.laidOut, what = "\(style.rawValue) \(badge) text \(i) on \(Int(vf.width)): \(Int(at.panel.width)) wide"
                            let asked = min(vf.width, i > 1 && style != .kill ? 440 : HUDPanel.width(badge: badge, detail: detail, style: style))
                            // a question and the stop banner may take what their words need, the others never
                            if style != .confirm && style != .kill && abs(at.panel.width - asked) > 0.5 { wide.append(what) }
                            if !vf.insetBy(dx: -0.5, dy: -0.5).contains(at.panel) { off.append(what) }
                            let inside = NSRect(origin: .zero, size: at.panel.size)
                            if !badge.isEmpty && (at.badge.width < 60 || !inside.contains(at.badge) || at.title.maxX > at.badge.minX) { hidden.append(what) }
                        }
                    }
                }
            }
        }
        check("HUD: no text makes the panel wider than asked", wide.isEmpty, "\(wide.count), first: \(wide.first ?? "-")")
        check("HUD: never past the edge of the screen", off.isEmpty, "\(off.count), first: \(off.first ?? "-")")
        check("HUD: the badge is always whole and beside the text", hidden.isEmpty, "\(hidden.count), first: \(hidden.first ?? "-")")

        hud.lay(title: long, detail: "", style: .running, badge: "SPEAKING", in: screens[0])
        let spoken = hud.laidOut
        hud.lay(title: long, detail: "", style: .running, badge: "LIVE", in: screens[0])
        check("HUD: a spoken reply shows its newest words, any other title its first", spoken.cutsStart && spoken.panel.width == 440 && !hud.laidOut.cutsStart, "")

        hud.lay(title: "“scroll down”", detail: "", style: .running, badge: "LIVE", in: screens[0])
        let short = hud.laidOut
        hud.lay(title: "“open the harbour timetable and read it”", detail: "", style: .running, badge: "LIVE", in: screens[0])
        check("HUD: a few words keep the compact pill, a sentence gets the room it needs",
              short.panel.width == 260 && short.wholeTitle && hud.laidOut.panel.width == 440 && hud.laidOut.wholeTitle, "")

        // The longest question the orchestrator writes: 40 characters of a label, 50 of a command.
        var cut: [String] = []
        for q in ["Confirm: Press \"\(String(repeating: "W", count: 40))\" in Google Chrome?", "Confirm: Run \(String(repeating: "m", count: 50))?"] {
            for vf in screens.prefix(2) {
                hud.lay(title: q, detail: "Say \"confirm\" or press Return.", style: .confirm, badge: "CONFIRM", in: vf)
                if vf.width > 1500 && !hud.laidOut.wholeTitle { cut.append("\(q.prefix(20))… on \(Int(vf.width))") }
            }
        }
        hud.lay(title: "STOPPED: kill switch (ctrl-opt-cmd-k)", detail: "Everything stopped.", style: .kill, badge: "", in: screens[1])
        check("HUD: a question and the stop banner are not cut", cut.isEmpty && hud.laidOut.wholeTitle && hud.laidOut.panel.width == 640, cut.joined(separator: ", "))
    }
}
