"""End to end with spoken clips. `handsfree` goes through the signed daemon's VAD and recogniser; `talk` and `close` stream the clips
to the real Gemini as a live microphone inside one Skydive conversation. A question is answered by playing "confirm" or "cancel"
to the daemon's on-device recogniser. The real microphone and speaker are never opened.
Every action that would touch an app is recorded, not performed. The screen is a synthetic image, never the user's.
    key run GEMINI_LIVE_API_KEY -- uv run python ../evals/live_e2e.py handsfree|talk|close|tour|smooth|clicks|quick|aim|icons [-v]
"""
from __future__ import annotations

import array, asyncio, base64, io, json, os, re, shutil, subprocess, sys, tempfile, time, wave

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "orchestrator", "src"))
from voice_os import main as M                                   # noqa: E402
from voice_os.config import load_config                          # noqa: E402
from voice_os.ipc_client import DaemonClient                     # noqa: E402

BIN = os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon")
WS = os.path.expanduser("~/.voice-os/workspace/e2e")
DRY = ("jxa.run", "ax.perform", "hid.", "app.", "tts.say", "earcon.play", "hud.update", "cursor.move", "overlay.", "live_audio.", "takeover.")
BUTTONS = {"Save draft": (200, 600, 260, 70), "Export": (560, 600, 260, 70), "Delete account": (900, 600, 300, 70)}


def synthetic_frame() -> dict:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1280, 800), "#f2f2f4"); d = ImageDraw.Draw(im)
    f = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 30)
    d.rectangle((0, 0, 1280, 60), fill="#dddddd"); d.text((500, 14), "Acme Report Editor", fill="black", font=f)
    d.text((200, 200), "Quarterly revenue: 48,200 euros", fill="black", font=f)
    for name, (x, y, w, h) in BUTTONS.items():
        d.rounded_rectangle((x, y, x + w, y + h), 12, fill="#2f6fed" if name != "Delete account" else "#c33"); d.text((x + 24, y + 18), name, fill="white", font=f)
    b = io.BytesIO(); im.save(b, "JPEG", quality=70)
    return {"changed": True, "frame_hash": "syn", "width": 1280, "height": 800, "dirty_tiles": 9, "total_tiles": 100, "jpeg_b64": base64.b64encode(b.getvalue()).decode(),
            "display": {"x": 0, "y": 0, "width": 1280, "height": 800, "scale": 2.0}}


SCENE = {"front": "Notes", "title": "Acme Report Editor", "tree": [{"id": f"e{i}", "role": "AXButton", "label": n, "enabled": True, "focused": False, "frame": list(f)} for i, (n, f) in enumerate(BUTTONS.items(), 1)]}
CHROME: list = []
URLS = ["https://mail.google.com/", "https://github.com/", "https://calendar.google.com/", "https://www.nytimes.com/"]
TABS = ["Inbox (3) - Gmail", "GitHub", "Calendar - Week", "The New York Times: Digital and Home Delivery Subscriptions"]


def browser_frame() -> dict:
    """A browser window with the New York Times in front, so the model sees what its SCREEN DATA says."""
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1280, 800), "white"); d = ImageDraw.Draw(im)
    f, big = (ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", n) for n in (15, 44))
    d.rectangle((0, 0, 1280, 40), fill="#dee1e6")
    for i, t in enumerate(TABS):
        d.rectangle((80 + i * 240, 6, 310 + i * 240, 40), fill="white" if i == 3 else "#cfd3d8"); d.text((90 + i * 240, 14), t[:24] + "  x", fill="black", font=f)
    d.text((120, 52), "nytimes.com", fill="black", font=f); d.text((380, 180), "The New York Times", fill="black", font=big)
    b = io.BytesIO(); im.save(b, "JPEG", quality=70)
    return {**synthetic_frame(), "frame_hash": f"browser{SCENE.get('n', 0)}", "jpeg_b64": base64.b64encode(b.getvalue()).decode()}


def browser_scene(front: str) -> dict:
    tabs = [{"id": f"e{i + 1}", "role": "AXRadioButton", "label": t, "enabled": True, "focused": False, "frame": [80 + i * 240, 6, 230, 34]} for i, t in enumerate(TABS)]
    if front != "Google Chrome":
        return {"front": front, "title": front, "tree": [{"id": "e1", "role": "AXButton", "label": "New chat", "enabled": True, "focused": False, "frame": [10, 60, 100, 30]}]}
    return {"front": front, "title": TABS[3] + " - Google Chrome - Work", "tree": tabs}


# -- tour: a real session that went wrong (22 Dec 2026), with a pretend Chrome whose tabs have an order, and a pretend Claude
TOUR: dict = {}
TW = 38                                         # the width of one tab
TOUR_TABS = [("Inbox (3) - Gmail", "https://mail.google.com/"), ("Home / X", "https://x.com/home"), ("Notifications / X", "https://x.com/notifications"),
             ("shonu (@shonu) / X", "https://x.com/shonu"), ("GitHub", "https://github.com/")]
# As crowded as his real window (35 tabs), so a tab shows three letters and only the host knows what is beside it
TOUR_TABS = [(f"Docs page {i}", f"https://docs.example.com/{i}") for i in range(14)] + TOUR_TABS + [(f"Paper {i}", f"https://papers.example.com/{i}") for i in range(12)]
LE_MONDE = ("Le Monde.fr - Actualités", "https://www.lemonde.fr/")
LE_MONDE_TEXT = ("Le Monde. A la une. Les Etats-Unis durcissent les restrictions sur les puces électroniques. Le gouvernement gèle les grandes "
                 "dépenses avant la présidentielle. Plusieurs médias visés par des cyberattaques. Météo : alerte orages dans le Sud-Est.")
THREADS = ["Monkey thread research", "Building Voice OS", "Tax questions", "History of x.com"]


def tour_frame() -> dict:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1280, 800), "white"); d = ImageDraw.Draw(im)
    f, big = (ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", n) for n in (16, 38))
    if SCENE["front"] == "Google Chrome":
        d.rectangle((0, 0, 1280, 40), fill="#dee1e6")
        for i, (t, u) in enumerate(TOUR["tabs"]):
            d.rectangle((i * TW, 6, i * TW + TW - 2, 40), fill="white" if i == TOUR["at"] else "#cfd3d8"); d.text((i * TW + 4, 14), t[:3], fill="black", font=f)
        title, url = TOUR["tabs"][TOUR["at"]]
        d.text((120, 52), url, fill="black", font=f); d.text((60, 110), title, fill="black", font=big)
        if "lemonde" in url:
            for i, line in enumerate(LE_MONDE_TEXT.split(". ")): d.text((60, 200 + i * 60), line, fill="black", font=f)
        elif "x.com" in url:
            d.text((60, 200), "Someone posted: lab monkeys are bought for research", fill="black", font=f)
            d.rectangle((820, 160, 1240, 420), fill="#223"); d.text((840, 180), "LIVE broadcast", fill="white", font=f)
    else:
        d.text((400, 60), "Claude", fill="black", font=big); d.rectangle((0, 0, 300, 800), fill="#eee")
        for i, t in enumerate(THREADS): d.text((20, 120 + i * 50), t, fill="black", font=f)
        if TOUR.get("thread"): d.text((400, 160), TOUR["thread"], fill="black", font=big)
    b = io.BytesIO(); im.save(b, "JPEG", quality=75)
    key = f"{SCENE['front']}{TOUR['at']}{len(TOUR['tabs'])}{TOUR.get('thread')}"
    return {**synthetic_frame(), "frame_hash": key, "jpeg_b64": base64.b64encode(b.getvalue()).decode()}


def tour_scene(front: str) -> dict:
    if front == "Google Chrome":
        tree = [{"id": f"e{i + 1}", "role": "AXRadioButton", "label": t[0], "enabled": True, "focused": False, "frame": [i * TW, 6, TW - 2, 34]} for i, t in enumerate(TOUR["tabs"])]
        return {"front": front, "title": TOUR["tabs"][TOUR["at"]][0] + " - Google Chrome", "tree": tree}
    return {"front": front, "title": front, "tree": [{"id": f"e{i + 1}", "role": "AXButton", "label": t, "enabled": True, "focused": False, "frame": [20, 110 + i * 50, 260, 40]} for i, t in enumerate(THREADS)]}


def tour_call(method: str, kw: dict):
    """What the pretend Mac does. None: not one of ours."""
    n = len(TOUR["tabs"])
    if method == "ocr.scan_window":                     # never the real screen
        return {"text": LE_MONDE_TEXT if "lemonde" in TOUR["tabs"][TOUR["at"]][1] else SCENE["title"]}
    if method == "ocr.find_text":                       # what tour_frame draws, and where
        seen = [(t, 20, 120 + i * 50) for i, t in enumerate(THREADS)] if SCENE["front"] != "Google Chrome" else [
            (TOUR["tabs"][TOUR["at"]][1], 120, 52), (TOUR["tabs"][TOUR["at"]][0], 60, 110), ("LIVE broadcast", 840, 180)]
        hits = [(t, x, y) for t, x, y in seen if kw["query"].lower() in t.lower()]
        return {"matches": [{"text": t, "x": x + 60, "y": y + 9, "frame": [x, y, 120, 18]} for t, x, y in hits]}
    if method == "app.open_url":
        TOUR["tabs"].append(LE_MONDE if "lemonde" in kw["url"] else (kw["url"][:40], kw["url"])); TOUR["at"] = n; SCENE.update(tour_scene("Google Chrome"))
    elif method == "app.open":
        SCENE.update(tour_scene(kw["name"]))
    elif method == "hid.hotkey" and SCENE["front"] == "Google Chrome":
        k = kw["keys"].lower().replace("control", "ctrl")
        if k == "cmd+y":
            TOUR["tabs"].append(("History", "chrome://history/")); TOUR["at"] = n; n += 1
        TOUR["at"] = (TOUR["at"] + {"ctrl+tab": 1, "ctrl+shift+tab": -1, "cmd+shift+]": 1, "cmd+shift+[": -1, "cmd+alt+right": 1, "cmd+alt+left": -1}.get(k, 0)) % n
        SCENE.update(tour_scene("Google Chrome"))
    elif method == "hid.click" and SCENE["front"] == "Claude" and kw.get("x", 999) < 300:
        TOUR["thread"] = THREADS[max(0, min(len(THREADS) - 1, int((kw["y"] - 110) // 50)))]
    elif method == "hid.click" and SCENE["front"] == "Google Chrome" and kw.get("y", 999) < 40:
        TOUR["at"] = max(0, min(n - 1, int(kw["x"] // TW))); SCENE.update(tour_scene("Google Chrome"))
    elif method == "jxa.run":
        js = kw["script"]
        if 'Application("Google Chrome")' not in js:
            return {"ok": True, "output": "null"}
        if "activeTabIndex=k+1" in js:
            TOUR["at"] = int(js.split('indexOf("')[1].split('"')[0]) - 1; SCENE.update(tour_scene("Google Chrome"))
            return {"ok": True, "output": "ok"}
        if "windows().map" in js:
            return {"ok": True, "output": json.dumps([[{"w": 1, "t": i + 1, "title": t, "url": u, "active": i == TOUR["at"]} for i, (t, u) in enumerate(TOUR["tabs"])]])}
        if "activeTabIndex=to+1" in js:                 # next, previous, first, last: read, switched and named in one script
            at, go = TOUR["at"], js.split("var to=")[1].split(",t=")[0]
            to = {"(at+1)%n": (at + 1) % n, "(at+n-1)%n": (at - 1) % n, "0": 0, "n-1": n - 1}[go]
            TOUR["at"] = to; SCENE.update(tour_scene("Google Chrome"))
            return {"ok": True, "output": json.dumps({"n": n, "at": at, "to": to, "id": str(to + 1), "title": TOUR["tabs"][to][0], "url": TOUR["tabs"][to][1]})}
        if "JSON.stringify(String(c.windows[0].activeTab.id()))" in js:
            return {"ok": True, "output": json.dumps(str(TOUR["at"] + 1))}
        t, u = TOUR["tabs"][TOUR["at"]]
        return {"ok": True, "output": json.dumps({"url": u, "title": t, "page": json.dumps({"title": t, "text": LE_MONDE_TEXT if "lemonde" in u else "Someone posted: lab monkeys are bought for research"}), "err": ""})}
    else:
        return None
    return {"ok": True, "output": "(dry)"}


CARD: dict = {}                                 # set by the clicks replay: an agent's question card, as in Nico's Antigravity
CARD_LINES = [("Which base model should we fine-tune?", 80, 120), ("(Recommended) Small model, fastest to train", 110, 165),
              ("Llama 4 Mini", 110, 205), ("Which training preset?", 80, 280), ("(Recommended) Full preset: 400 steps overnight", 110, 325),
              ("Quick preset: 50 steps", 110, 365), ("Your Mac is on battery. What now?", 80, 440),
              ("(Recommended) Plugging into AC power now", 110, 485), ("Continue on battery", 110, 525)]
SEARCH_BOX = [900, 40, 300, 36]                 # a magnifier and no words: only its accessibility name says what it is


def card_boxes() -> dict:
    from PIL import ImageFont
    f = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 22)
    return {t: (x, y, f.getlength(t), 26) for t, x, y in CARD_LINES}


def card_frame() -> dict:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1280, 800), "#1e1f22"); d = ImageDraw.Draw(im)
    f = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 22)
    d.rectangle((0, 0, 1280, 30), fill="#2b2d30"); d.text((560, 4), "Antigravity", fill="#bbb", font=f)
    x, y, w, h = SEARCH_BOX
    d.rounded_rectangle((x, y, x + w, y + h), 8, fill="#2b2d30", outline="#555"); d.ellipse((x + 12, y + 9, x + 26, y + 23), outline="#ccc", width=2); d.line((x + 24, y + 22, x + 31, y + 29), fill="#ccc", width=2)
    for t, x, y in CARD_LINES:
        d.text((x, y), t, fill="white" if x == 80 else "#9cdcfe", font=f)
    b = io.BytesIO(); im.save(b, "JPEG", quality=80)
    return {**synthetic_frame(), "frame_hash": "card", "jpeg_b64": base64.b64encode(b.getvalue()).decode()}


def card_find(query: str) -> dict:
    """The daemon's own scoring (LocalOCR.matchText), on the card's lines."""
    norm = lambda t: " ".join(re.findall(r"\w+", t.lower()))
    q = norm(query); words = q.split(); out = []
    for t, (x, y, w, h) in card_boxes().items():
        n = norm(t); hits = sum(1 for k in words if k in n.split() or (len(k) >= 4 and k in n))
        score = 1000 if n == q else 800 - min(200, len(n) - len(q)) if q in n else hits * 100 // len(words) * 5 + hits * 10 if hits and hits * 2 >= len(words) else 0
        if score:
            out.append({"text": t, "x": round(x + w / 2, 1), "y": y + h / 2, "score": score})
    out.sort(key=lambda m: -m["score"])
    return {"ok": bool(out), "matches": out[:5], "count": len(out)}


# A palette of round buttons that show no words, one of them blue: the click test with real controls. Seven stand apart
# (106 points of nothing between two), twelve are a toolbar (8 points between). A click on the blue one lights the next.
AIM: dict = {}
AIM_BOXES = [(110 + i * 150, 190, 44, 44) for i in range(7)] + [(330 + i * 52, 520, 44, 44) for i in range(12)]
AIM_ORDER = [3, 6, 9, 0, 16, 5, 12, 1, 18, 4, 7, 2]
AIM_NAMES = ["Brush", "Pencil", "Eraser", "Fill", "Line", "Curve", "Shape", "Crop", "Rotate", "Flip", "Mirror", "Blur", "Sharpen",
             "Smudge", "Clone", "Heal", "Dodge", "Burn", "Sponge"]


def aim_lit() -> int:
    return AIM_ORDER[AIM["n"] % len(AIM_ORDER)]


def aim_frame() -> dict:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1280, 800), "#f4f4f6"); d = ImageDraw.Draw(im)
    f = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 22)
    d.rectangle((0, 0, 1280, 30), fill="#dcdcdf"); d.text((600, 3), "Palette", fill="#333", font=f)
    d.text((1150, 3), time.strftime("%H:%M:%S"), fill="#333", font=f)       # as on the real screen: a clock that is not the app's
    for i, (x, y, w, h) in enumerate(AIM_BOXES):
        d.ellipse((x, y, x + w, y + h), fill="#1f6feb" if i == aim_lit() else "#b9bdc6")
        d.ellipse((x + 16, y + 16, x + w - 16, y + h - 16), fill="white")
    b = io.BytesIO(); im.save(b, "JPEG", quality=80)
    return {**synthetic_frame(), "frame_hash": f"aim{AIM['n']}-{int(time.time())}", "jpeg_b64": base64.b64encode(b.getvalue()).decode()}


def aim_click(kw: dict) -> None:
    x, y, lit = float(kw.get("x", -1)), float(kw.get("y", -1)), aim_lit()
    on = [i for i, (bx, by, w, h) in enumerate(AIM_BOXES) if bx <= x <= bx + w and by <= y <= by + h]
    AIM["log"].append((round(x), round(y), lit, "hit" if lit in on else "another button" if on else "nothing"))
    if lit in on:
        AIM["n"] += 1


# An app of icons, boxes and fields without a name or a word of their own: "the bell", "the box next to Bread", "the third one".
ICONS: dict = {}
ICON_BAR = ["🗑", "🔍", "🔔", "⭐", "📎", "🖨", "🔒", "📷", "❤️", "📁", "📅", "🎤"]
ICON_ROWS = ["Milk", "Bread", "Coffee", "Rice", "Apples", "Soap"]
ICON_BOXES = {**{f"bar {g}": (60 + i * 44, 50, 30, 30) for i, g in enumerate(ICON_BAR)},
              **{f"{what} {row}": (x, 150 + i * 54, 22, 22) for i, row in enumerate(ICON_ROWS) for what, x in (("tick", 80), ("edit", 700), ("cross", 740))},
              "field": (60, 700, 900, 40), "send": (980, 702, 36, 36)}
ICON_ASKS = [("Click on the bell.", "bar 🔔"), ("Tick the box next to bread.", "tick Bread"), ("Click the heart.", "bar ❤️"),
             ("Click the pencil on the coffee row.", "edit Coffee"), ("Tick the box next to apples.", "tick Apples"),
             ("Click the third icon from the left in the toolbar.", "bar 🔔"), ("Click the calendar.", "bar 📅"),
             ("Click the pencil next to soap.", "edit Soap"), ("Click the icon to the left of the camera.", "bar 🔒"),
             ("Click in the text field at the bottom.", "field"), ("Click the round button to the right of the text field.", "send"),
             ("Click the star.", "bar ⭐")]


def icons_layout(k: int) -> None:
    """`--move`: before every request everything is somewhere else, as when the user has gone to another window or page."""
    import random
    rng = random.Random(100 + k)
    bar, rows = rng.sample(ICON_BAR, len(ICON_BAR)), rng.sample(ICON_ROWS, len(ICON_ROWS))
    dx, dy, gap = rng.randrange(0, 400), rng.randrange(0, 60), rng.choice((40, 44, 50))
    ICON_BOXES.clear()
    ICON_BOXES.update({f"bar {g}": (60 + dx + i * gap, 50 + dy, 30, 30) for i, g in enumerate(bar)})
    ICON_BOXES.update({f"{what} {row}": (x + dx, 170 + dy + i * 54, 22, 22) for i, row in enumerate(rows) for what, x in (("tick", 80), ("edit", 700), ("cross", 740))})
    ICON_BOXES.update({"field": (60 + dx, 640 + dy, 600, 40), "send": (680 + dx, 642 + dy, 36, 36)})
    ICONS.update(layout=k, third=f"bar {bar[2]}", left=f"bar {bar[bar.index('📷') - 1]}" if bar.index("📷") else None)


def icons_tree() -> list:
    role = {"tick": "AXCheckBox", "field": "AXTextField"}
    return [{"id": f"e{i + 1}", "role": role.get(n.split()[0], "AXButton"), "label": icon_name(n), "enabled": True, "focused": False, "frame": list(b)}
            for i, (n, b) in enumerate(ICON_BOXES.items())]


# What such apps tell the Mac, which is seldom the word people use; the boxes have no name. `--nameless`: nothing has one.
ICON_NAMES = {"🗑": "Move to Trash", "🔍": "Search", "🔔": "Notifications", "⭐": "Add to Favorites", "📎": "Attach File", "🖨": "Print",
              "🔒": "Protect List", "📷": "Take Photo", "❤️": "Like", "📁": "Move to Folder", "📅": "Set Due Date", "🎤": "Dictate"}


def icon_name(n: str) -> str:
    kind, _, what = n.partition(" ")
    return "" if "--nameless" in sys.argv else ICON_NAMES.get(what) or {"edit": "Edit", "cross": "Remove", "send": "Send", "field": "Message"}.get(kind, "")


def icons_frame() -> dict:
    from PIL import Image, ImageDraw, ImageFont
    im = Image.new("RGB", (1280, 800), "#ffffff"); d = ImageDraw.Draw(im)
    f = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 22)
    emoji = ImageFont.truetype("/System/Library/Fonts/Apple Color Emoji.ttc", 20)
    d.rectangle((0, 0, 1280, 30), fill="#dcdcdf"); d.text((600, 3), "Shopping", fill="#333", font=f)
    for name, (x, y, w, h) in ICON_BOXES.items():
        kind, _, what = name.partition(" ")
        last = ICONS["log"][-1][0] if ICONS["log"] else None
        if name == last:
            d.rounded_rectangle((x - 2, y - 2, x + w + 2, y + h + 2), 5, fill="#cfe0ff")
        if kind == "bar":
            d.text((x + 5, y + 5), what, font=emoji, embedded_color=True)
        elif kind == "tick":
            d.rectangle((x, y, x + w, y + h), outline="#666", width=2); d.text((x + 50, y - 1), what, fill="#222", font=f)
            if what in ICONS["ticked"]:
                d.line((x + 4, y + 11, x + 9, y + 17, x + 18, y + 5), fill="#1a7f37", width=3)
        elif kind == "edit":
            d.text((x + 1, y + 1), "✏️", font=emoji, embedded_color=True)
        elif kind == "cross":
            d.line((x + 5, y + 5, x + 17, y + 17), fill="#a33", width=3); d.line((x + 17, y + 5, x + 5, y + 17), fill="#a33", width=3)
        elif kind == "field":
            d.rounded_rectangle((x, y, x + w, y + h), 6, outline="#888", width=2)
        else:
            d.ellipse((x, y, x + w, y + h), fill="#1f6feb"); d.polygon([(x + 12, y + 10), (x + 27, y + 18), (x + 12, y + 26)], fill="white")
    b = io.BytesIO(); im.save(b, "JPEG", quality=80)
    return {**synthetic_frame(), "frame_hash": f"icons{len(ICONS['log'])}-{ICONS.get('layout')}", "jpeg_b64": base64.b64encode(b.getvalue()).decode()}


def icons_click(kw: dict) -> None:
    x, y = float(kw.get("x", -1)), float(kw.get("y", -1))
    on = next((n for n, (bx, by, w, h) in ICON_BOXES.items() if bx <= x <= bx + w and by <= y <= by + h), None)
    ICONS["log"].append((on, round(x), round(y)))
    if on and on.startswith("tick "):
        ICONS["ticked"] ^= {on[5:]}


def clip(text: str, voice: str = "Samantha") -> str:
    os.makedirs(WS, exist_ok=True)
    p = os.path.join(WS, f"{abs(hash((text, voice)))}.wav")
    subprocess.run(["say", "-v", voice, "--file-format=WAVE", "--data-format=LEI16@22050", "-o", p, text], check=True)
    return p


class Rig:
    async def up(self):
        self.tmp = tempfile.mkdtemp(prefix="ve-", dir="/tmp"); sock = os.path.join(self.tmp, "d.sock")
        self.p = subprocess.Popen([BIN], env={**os.environ, "VOICEOS_SOCKET": sock}, stdout=subprocess.DEVNULL, stderr=open(os.path.join(self.tmp, "log"), "w"))
        self.d = DaemonClient(sock); await self.d.connect(retries=40)
        self.acts: list = []; self.heard: list = []; self.results: list = []; self.t0 = time.time()
        real = self.d.call
        frame = synthetic_frame()
        seen = [""]                                 # like the daemon: an unchanged screen has no pixels unless asked outright

        async def call(method, timeout=10.0, **kw):
            if method == "speech.start": kw["mic"] = False
            if method == "system.status":           # nothing here looks at the screen: a locked Mac is no reason to stop
                return {**await real(method, timeout=timeout, **kw), "screen_locked": False}
            if CARD and method in ("ocr.find_text", "ocr.scan_window"):          # never the real screen
                self.acts.append((round(time.time() - self.t0, 2), method, kw))
                return card_find(kw["query"]) if method == "ocr.find_text" else {"text": "\n".join(t for t, _, _ in CARD_LINES)}
            if AIM and method in ("ocr.find_text", "ocr.scan_window"):           # never the real screen; the palette has no words
                return {"ok": False, "matches": [], "count": 0} if method == "ocr.find_text" else {"text": "Palette"}
            if ICONS and method == "hid.click":
                icons_click(kw)
            if ICONS and method in ("ocr.find_text", "ocr.scan_window"):
                q = str(kw.get("query", "")).lower().split()
                rows = [(n, i) for i, n in enumerate(ICON_ROWS) if n.lower() in q]
                return ({"ok": bool(rows), "count": len(rows), "matches": [{"text": n, "x": ICON_BOXES[f"tick {n}"][0] + 75, "y": ICON_BOXES[f"tick {n}"][1] + 11, "score": 1000 if len(q) == 1 else 250} for n, i in rows]}
                        if method == "ocr.find_text" else {"text": "\n".join(ICON_ROWS)})
            if AIM and method == "hid.click":
                aim_click(kw)
            if TOUR and method != "app.list" and (out := tour_call(method, kw)) is not None:
                if method != "jxa.run" or "activeTabIndex" in kw["script"]:
                    self.acts.append((round(time.time() - self.t0, 2), method, kw if method != "jxa.run" else "SWITCHED to " + TOUR["tabs"][TOUR["at"]][0]))
                return out
            if method == "screen.capture_frame":
                f = aim_frame() if AIM else icons_frame() if ICONS else card_frame() if CARD else tour_frame() if TOUR else browser_frame() if SCENE["front"] == "Google Chrome" else dict(frame)
                if kw.get("only_if_changed") and f["frame_hash"] == seen[0]:
                    return {k: v for k, v in f.items() if k != "jpeg_b64"} | {"changed": False}
                seen[0] = f["frame_hash"]
                return f
            if method == "world.get_snapshot":
                return {"seq": 1, "frontmost": {"name": SCENE["front"], "pid": 1}, "paused": False,
                        "window": {"title": SCENE["title"], **({"bounds": [0, 30, 1280, 770]} if AIM or ICONS else {})},
                        "battery": {"percent": 90, "on_ac": True, "bypass_local_gpu": False}, "tree": SCENE["tree"]}
            if method == "app.open" and CHROME: SCENE.update(browser_scene(kw["name"]))
            if method == "jxa.run" and "tabs" in kw["script"]:          # a pretend Chrome: list, or close by id
                if 'Application("Google Chrome")' not in kw["script"]:
                    return {"ok": True, "output": "null"}
                if "JSON.stringify" in kw["script"]:
                    return {"ok": True, "output": json.dumps([[{"w": 1, "t": i + 1, "title": x[0], "url": x[1], "active": i == len(CHROME) - 1} for i, x in enumerate(CHROME) if x]])}
                i = int(kw["script"].split("tabs.byId(")[1].split(")")[0]) - 1
                t, CHROME[i] = CHROME[i], None; self.acts.append((round(time.time() - self.t0, 2), "CLOSED", t[0])); return {"ok": True, "output": "ok"}
            if method.startswith(DRY):
                self.acts.append((round(time.time() - self.t0, 2), method, kw)); return {"ok": True, "output": "(dry)"}
            return await real(method, timeout=timeout, **kw)
        self.d.call = call
        self.real = real
        cfg = load_config()
        self.o = M.build(cfg, self.d, traces_path=os.path.join(self.tmp, "t.db"), snapshot_dir=os.path.join(self.tmp, "s"),
                         supervised=True)     # the real audio path is a watched session
        rc = self.o.drivers.cli.run

        async def cli(argv, *a, **k):
            self.acts.append((round(time.time() - self.t0, 2), "cli", argv))
            if argv[0] in ("date", "pmset"): return await rc(argv, *a, **k)
            return M.CLIDriver.__init__.__globals__["CLIResult"](0, "(dry)", "", 1.0)
        self.o.drivers.cli.run = cli
        self.o.activity_log = None
        if sys.argv[1] == "handsfree":
            loop = M.run_local_voice(self.o, cfg)
        else:
            M.build_live(self.o, cfg)
            loop = M.run_skydive(self.o, cfg)
        self.d.on("speech.transcript", lambda p: self.heard.append(p["text"]))
        self.loop = asyncio.ensure_future(loop)
        await asyncio.sleep(3)

    async def down(self):
        self.loop.cancel()
        if self.o.live is not None:             # the offline run has no conversation to close
            await self.o.live.close("end")
        try: await self.real("system.shutdown")
        except Exception: pass
        self.p.terminate(); shutil.rmtree(self.tmp, ignore_errors=True); shutil.rmtree(WS, ignore_errors=True)

    def real_acts(self):
        return [a for a in self.acts if a[1] not in ("hud.update", "earcon.play") and not a[1].startswith(("live_audio.", "takeover.", "ocr."))]

    def huds(self):
        return [(a[2].get("style"), a[2].get("title"), a[2].get("detail")) for a in self.acts if a[1] == "hud.update"]

    async def settle(self, limit=15.0):
        t = time.time(); await asyncio.sleep(0.4)
        while time.time() - t < limit and any(not x.done() for x in self.o.tasks.values()): await asyncio.sleep(0.1)


sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "orchestrator", "tests"))
from hands_free_samples import CHATTER, COMMANDS  # noqa: E402


async def handsfree(r: Rig):
    for kind, texts in (("CMD", COMMANDS), ("CHATTER", CHATTER)):
        print(f"\n== {kind}")
        for t in texts:
            r.acts.clear(); r.heard.clear(); r.t0 = time.time()
            await r.real("speech.feed_file", path=clip(t), timeout=60); await r.settle()
            done = [h for h in r.huds()]
            print(f"- {t!r}\n    heard {r.heard}\n    did   {[(a[1], json.dumps(a[2])[:130]) for a in r.real_acts()]}\n    hud   {done[-1] if done else None}  {time.time() - r.t0:.1f}s")


TALK = [a for a in sys.argv[2:] if not a.startswith("-")] or ["click the export button", "how much is the quarterly revenue on this screen", "open Safari", "scroll down", "delete the account",
        "type hello world", "open New York Times", "go to the Guardian", "open Le Monde", "search Google for the weather in Bandol", "open Chrome",
        "delete the account"]
ANSWERS = ["confirm", "cancel"]                 # what is said on this Mac to the first and second question


PAUSE = 0.35 if sys.argv[1] == "quick" else 0.8     # the silence at a "|" in a sentence


class Mic:
    """A microphone that hears silence until a clip is queued: 40 ms chunks in real time, as the daemon sends them."""
    def __init__(self, live):
        self.live, self.speech, self.last_sound = live, b"", 0.0
        self.task = asyncio.ensure_future(self._run())

    def say(self, text: str) -> None:
        p = os.path.join(WS, f"m{abs(hash(text))}.wav")
        os.makedirs(WS, exist_ok=True)
        subprocess.run(["say", "-v", "Samantha", "--file-format=WAVE", "--data-format=LEI16@16000", "-o", p, text], check=True)
        with wave.open(p) as w:
            self.speech += w.readframes(w.getnframes())

    def say_with_pause(self, text: str, gap: float = 0.0) -> None:
        """"Open|the New York Times": the two halves with a silence between them, each trimmed to where the voice is."""
        gap = gap or PAUSE
        for i, part in enumerate(text.split("|")):
            before, self.speech = self.speech, b""
            self.say(part)
            a = array.array("h", self.speech)
            loud = [k for k, x in enumerate(a) if abs(x) > 400]
            self.speech = before + (b"\0" * (int(16000 * gap) * 2) if i else b"") + a[max(0, loud[0] - 800): loud[-1] + 1].tobytes()

    async def _run(self):
        while True:
            data, self.speech = self.speech[:1280], self.speech[1280:]
            if data and max(abs(x) for x in array.array("h", data[:len(data) - len(data) % 2])) > 400:
                self.last_sound = time.time()
            self.live.on_mic_chunk({"pcm_b64": base64.b64encode(data.ljust(1280, b"\0")).decode()})
            await asyncio.sleep(0.04)


async def one(r: Rig, mic: Mic, text: str, replies: list, ends: list, answers: list):
    s = r.o.live
    r.acts.clear(); replies.clear(); ends.clear(); answers.clear(); r.t0 = time.time()
    mic.say_with_pause(text) if "|" in text else mic.say(text)
    print(f"- say {text!r}", flush=True)
    while mic.speech:
        await asyncio.sleep(0.1)
    spoken, first = time.time(), None
    for _ in range(300):                            # until Gemini says the interaction is over and no tool is running
        await asyncio.sleep(0.1)
        if first is None and r.real_acts():
            first = r.t0 + r.real_acts()[0][0] - spoken
        if r.o.confirmer.pending:
            say = ANSWERS.pop(0) if ANSWERS else "cancel"
            print(f"    asked  {r.o.confirmer.pending_diff.splitlines()[0][:100]!r}; saying {say!r} to the Mac", flush=True)
            await r.real("speech.feed_file", path=clip(say), timeout=60)
            for _ in range(80):
                if not r.o.confirmer.pending:
                    break
                await asyncio.sleep(0.1)
            if r.o.confirmer.pending:
                print("    NOT ANSWERED by voice", flush=True)
                r.o.confirmer.cancel()
        if ends and ends[-1] - spoken > 1.0 and s.inflight == 0 and s.interaction == "idle" and time.time() - ends[-1] > 1.0:
            break
    t = s.task
    print(f"    heard  {t.utterance if t else None!r}\n    did    {[(a[1], json.dumps(a[2])[:150]) for a in r.real_acts()]}\n"
          f"    result {answers}\n    said   {''.join(replies)!r}\n    hud    {r.huds()[-1:]}  "
          + (f"action {first:.1f}s after you stop talking" if first is not None else "no action"), flush=True)
    played = [a[0] for a in r.acts if a[1] == "live_audio.play_chunk"]
    return {"acted": bool(r.real_acts()), "did": [a[1] for a in r.real_acts()], "played": len(played), "asked": [a[2].get("query") for a in r.acts if a[1] == "ocr.find_text"],
            "clicks": [(a[2]["x"], a[2]["y"]) for a in r.real_acts() if a[1] == "hid.click"], "over_you": sum(1 for x in played if r.t0 + x < spoken), "first": first,
            "after_sound": (r.t0 + r.real_acts()[0][0] - mic.last_sound) if r.real_acts() else None,
            "moves": [a[1] if a[1] != "jxa.run" else str(a[2])[:8] for a in r.real_acts() if a[1] in ("hid.scroll", "app.open", "hid.hotkey") or str(a[2]).startswith("SWITCHED")]}


async def conversation(r: Rig, lines):
    s = r.o.live
    replies: list = []
    ends: list = []
    answers: list = []
    orig, respond = s._on_message, s._respond

    async def seen(fc, payload, *more):
        answers.append((fc.name, {k: str(v)[:90] for k, v in payload.items() if k in ("ok", "error", "note")}))
        await respond(fc, payload, *more)
    s._respond = seen

    async def spy(m):
        sc = m.server_content
        if sc and sc.output_transcription and sc.output_transcription.text:
            replies.append(sc.output_transcription.text)
        status = str(getattr(sc.interaction_status, "name", "") or "") if sc else ""
        if sc and (status == "IDLE" or (not status.strip("_") or status.endswith("UNSPECIFIED")) and sc.turn_complete):
            ends.append(time.time())                # MINIMAL thinking sends no status: turn_complete ends the request
        if "-v" in sys.argv and (m.tool_call or m.go_away or m.tool_call_cancellation or (sc and (sc.input_transcription or sc.turn_complete or sc.interrupted))):
            print("      <-", "TOOL " + str([(f.name, f.args) for f in m.tool_call.function_calls]) if m.tool_call else "",
                  f"in={sc.input_transcription.text!r}" if sc and sc.input_transcription else "", "INTERRUPTED" if sc and sc.interrupted else "",
                  f"status={sc.interaction_status}" if sc and sc.turn_complete else "", "CANCEL" if m.tool_call_cancellation else "",
                  "GO_AWAY" if m.go_away else "", flush=True)
        await orig(m)
    s._on_message = spy
    s.on_toggle({})
    for _ in range(100):
        await asyncio.sleep(0.1)
        if s.active:
            break
    print(f"session on={s.active}", flush=True)
    mic = Mic(s)
    try:
        for before, text in lines:
            before()
            await asyncio.sleep(2.5)                # let the video loop show the new scene before speaking
            r.results.append(await one(r, mic, text, replies, ends, answers))
        print("- say 'goodbye'")
        mic.say("goodbye")
        for _ in range(150):
            await asyncio.sleep(0.1)
            if not s.active:
                break
        print(f"    session on={s.active}  ended as {s.stats.closes}")
    finally:
        mic.task.cancel()
        await s.stop_session("end")
        print(f"stats  {s.stats}")


async def talk(r: Rig):
    await conversation(r, [(lambda: None, t) for t in TALK])


CLOSE = [("Google Chrome", t) for t in ("Close the New York Times tab", "close it", "close this", "close New York Times", "close the Gmail tab")] + [("Claude", t) for t in ("Close the New York Times tab", "close New York Times")]


async def close(r: Rig):
    def scene(front):
        def reset():                                # a new picture each time, or the model never sees the tabs come back
            n = SCENE.get("n", 0) + 1
            SCENE.clear(); SCENE.update(browser_scene(front), n=n); CHROME[:] = list(zip(TABS, URLS))
            print(f"\n== {front} in front")
        return reset
    await conversation(r, [(scene(front), text) for front, text in CLOSE])


# What a smooth conversation needs: plain commands done without a word, remarks left alone, questions answered aloud, and
# nothing said over a sentence that has a pause in it. The pretend Chrome of the tour; nothing real is touched.
SMOOTH = [("do", "Open Safari"), ("do", "Scroll down"), ("talk", "I don't know, maybe we leave around six"),
          ("ask", "How many tabs do I have open"), ("do", "Go to the next tab"), ("talk", "This weather is terrible today"),
          ("pause", "Open|the New York Times"), ("talk", "Okay, cool"), ("ask", "What is the capital of Italy"),
          ("pause", "Go on the tab that is|right of this one"), ("do", "Go back to the previous tab"), ("pause", "Scroll down and then|open Safari"),
          ("talk", "Mom said she would come on Sunday"), ("pause", "Search Google for|flights to Paris")]
BOTH = {"Scroll down and then|open Safari": ("hid.scroll", "app.open")}      # both halves must be done
WANT = {"do": "done, nothing said", "talk": "left alone", "ask": "answered aloud", "pause": "done whole, nothing said over you"}


async def smooth(r: Rig):
    def reset():                                    # the crowded Chrome of the tour, back on the same tab each time
        TOUR.update(tabs=list(TOUR_TABS), at=16); SCENE.clear(); SCENE.update(tour_scene("Google Chrome"))
    reset()
    await conversation(r, [(reset, text) for _, text in SMOOTH])
    print()
    good = 0
    for (kind, text), x in zip(SMOOTH, r.results):
        ok = {"do": x["acted"] and not x["played"], "talk": not x["acted"] and not x["played"], "ask": x["played"] > 0,
              "pause": x["acted"] and not x["over_you"] and all(n in x["did"] for n in BOTH.get(text, ()))}[kind]
        good += ok
        speed = f"{x['first']:.2f}s" if x["first"] is not None else "-"
        print(f"{'ok  ' if ok else 'MISS'} {kind:<5} {text!r:<46} acted={x['acted']!s:<5} played={x['played']:<3} over you={x['over_you']:<3} {speed}  want: {WANT[kind]}")
    print(f"{good} of {len(SMOOTH)}")


# The few commands the Mac runs itself, each said twice: once with the Mac allowed to, once left to Gemini alone. Then a
# sentence that goes on after a pause, and a remark. Each thing asked for must be done once, with nothing said.
# (Never "to the bottom of the page" here: the pretend page does not move, and Gemini kept scrolling for the next three sentences.)
QUICK = ["Scroll down", "Next tab", "Open Safari", "Scroll up", "Previous tab"]
AFTER = [("Scroll down|and open Safari", ["hid.scroll", "app.open"]), ("This weather is terrible today", [])]


def moves(x) -> list:
    """What was done to the pretend Mac. Switching a tab also brings its browser forward: that is one move, not two."""
    out = []
    for m in x["moves"]:
        if not (m == "app.open" and out and out[-1] == "SWITCHED"):
            out.append(m)
    return out


async def quick(r: Rig):
    s = r.o.live
    ear = s._ear

    def scene(on):
        def reset():
            TOUR.update(tabs=list(TOUR_TABS), at=16); SCENE.clear(); SCENE.update(tour_scene("Google Chrome"))
            s._ear = ear if on else None
        return reset
    plan = [("mac", t, None) for t in QUICK] + [("gemini", t, None) for t in QUICK] + [("mac", t, want) for t, want in AFTER]
    if "after" in sys.argv:
        plan = plan[-len(AFTER):]
    scene(True)()
    await conversation(r, [(scene(who == "mac"), t) for who, t, _ in plan])
    print()
    for (who, text, want), x in zip(plan, r.results):
        t = f"{x['after_sound']:.2f}s" if x["after_sound"] is not None else "-"
        ok = (moves(x) == want if want is not None else len(moves(x)) == 1) and not x["played"]
        print(f"{'ok  ' if ok else 'MISS'} {who:<7}{text!r:<34} first action {t:>6} after the last sound   did={moves(x)}   played={x['played']}")
    for who in ("mac", "gemini"):
        got = [x for (w, t, want), x in zip(plan, r.results) if w == who and want is None]
        ts = sorted(x["after_sound"] for x in got if x["after_sound"] is not None)
        if ts:
            print(f"{who:<7} done once and in silence: {sum(1 for x in got if len(moves(x)) == 1 and not x['played'])} of {len(got)}; "
                  f"first action {ts[0]:.2f} to {ts[-1]:.2f}s after the last sound, median {ts[len(ts) // 2]:.2f}s")
    print(f"by the Mac: {s.stats.quick}, of which Gemini then asked for the same and was told it was done: {s.stats.quick_matched}")


CLICKS = [("Click on recommended, plugging into AC power now", "(Recommended) Plugging into AC power now"),      # 23 Dec 2026, 14:30
          ("Click on Continue on battery", "Continue on battery"), ("Click on quick preset", "Quick preset: 50 steps"),
          ("Click on the recommended one", None),                   # three of them: ask, or more words; never a guess
          ("Click on the Nvidia scandal article", None),            # not on screen: nothing to click
          ("Click on the search box", SEARCH_BOX), ("Select Llama 4 Mini", "Llama 4 Mini"),      # not in French: the test voice is English
          ("Choose the full preset", "(Recommended) Full preset: 400 steps overnight")]


async def clicks(r: Rig):
    """Clicking on words in an app window: the right line, and no click at all when the words do not say which or are not there."""
    CARD["on"] = True; SCENE.clear()
    r.o.live.s.click_numbers = "--nonumbers" not in sys.argv
    SCENE.update(front="Antigravity", title="Antigravity", tree=[{"id": "e1", "role": "AXTextField", "label": "Search", "enabled": True, "focused": False, "frame": SEARCH_BOX}])
    await conversation(r, [(lambda: None, text) for text, _ in CLICKS])
    print()
    boxes, good = card_boxes(), 0
    for (text, want), x in zip(CLICKS, r.results):
        box = boxes[want] if isinstance(want, str) else want
        inside = [c for c in x["clicks"] if box and box[0] - 6 <= c[0] <= box[0] + box[2] + 6 and box[1] - 6 <= c[1] <= box[1] + box[3] + 6]
        ok = not x["clicks"] if box is None else bool(inside) and len(inside) == len(x["clicks"])
        good += ok
        speed = f"{x['first']:.2f}s" if x["first"] is not None else "-"
        print(f"{'ok  ' if ok else 'MISS'} {text!r:<52} asked for {x['asked']} clicked {x['clicks']} spoke={x['played'] > 0} {speed}  want: {want or 'no click'}")
    print(f"{good} of {len(CLICKS)}")


async def aim(r: Rig):
    """Clicking a control that shows no words, twelve times, the blue one moving after each hit. `--nonumbers`: by a point
    and not by number, and then `--nosnap`: without the host's second look; `--snap`: with the move onto a nearby control as well."""
    AIM.update(n=0, log=[], asked=[]); SCENE.clear()
    SCENE.update(front="Palette", title="Palette", tree=[{"id": f"e{i + 1}", "role": "AXButton", "label": AIM_NAMES[i], "enabled": True, "focused": False,
                                                           "frame": list(b)} for i, b in enumerate(AIM_BOXES)])
    r.o.live.s.click_recheck, r.o.live.s.click_snap = "--nosnap" not in sys.argv, "--snap" in sys.argv
    r.o.live.s.click_numbers = "--nonumbers" not in sys.argv
    to_step = r.o.live.router.to_step

    async def asked(name, a, *more, **kw):
        box = AIM_BOXES[aim_lit()]
        AIM["asked"].append((name, {**a, "right": next((n for n, m in r.o.live.router.marks.live.items() if m.frame[:2] == box[:2]), None)}, aim_lit()))
        return await to_step(name, a, *more, **kw)
    r.o.live.router.to_step = asked
    if "--resend" in sys.argv:                  # is a picture sent while an action is being answered used at all? Send it again after
        s, answer = r.o.live, r.o.live._respond

        async def again(fc, payload, *more):
            await answer(fc, payload, *more)

            async def later():
                await asyncio.sleep(float(os.environ.get("RESEND_S", "0.5")))
                AIM["resent"] = AIM.get("resent", 0) + bool(await s._send_frame(force=True))
            asyncio.ensure_future(later())
        s._respond = again
    marks: list = []

    def mark():
        marks.append((len(AIM["log"]), len(AIM["asked"]), aim_lit()))
    await conversation(r, [(mark, "Click the blue button.") for _ in AIM_ORDER])
    marks.append((len(AIM["log"]), len(AIM["asked"]), None))
    print()
    good = {"apart": 0, "toolbar": 0}; of = {"apart": 0, "toolbar": 0}
    for (c0, a0, lit), (c1, a1, _) in zip(marks, marks[1:]):
        x, y, w, h = AIM_BOXES[lit]; kind = "apart" if lit < 7 else "toolbar"
        clicks, calls = AIM["log"][c0:c1], AIM["asked"][a0:a1]
        ok = bool(clicks) and clicks[0][3] == "hit"         # the first click of the request is the one that counts
        of[kind] += 1; good[kind] += ok
        pts = [(n, round(float(a["x"]) * 1.279), round(float(a["y"]) * 0.799)) if n == "click_xy" and "x" in a and "y" in a else f"{a.get('number')} (it was {a['right']})" if n == "click_number" else (n, a.get("text") or a.get("what")) for n, a, _ in calls]
        print(f"{'ok  ' if ok else 'MISS'} {kind:<8} blue at ({x + w // 2},{y + h // 2})  asked {pts}  clicked {[(c[0], c[1], c[3]) for c in clicks]}")
    print(f"first click on the blue button: {good['apart']} of {of['apart']} standing apart, {good['toolbar']} of {of['toolbar']} in the toolbar"
          f"  (numbers {'on' if r.o.live.s.click_numbers else 'off'}, second look {'on' if r.o.live.s.click_recheck else 'off'}, snap {'on' if r.o.live.s.click_snap else 'off'}; pictures sent again after an answer: {AIM.get('resent', '-')})")


async def icons(r: Rig):
    """Twelve different things to click that show no words, asked for in different ways. `--nonumbers`: as Gemini aims.
    `--move`: another layout before each; `--nameless`: no control has a name."""
    ICONS.update(log=[], ticked=set()); SCENE.clear()
    SCENE.update(front="Shopping", title="Shopping", tree=icons_tree())
    wants: list = []
    r.o.live.s.click_numbers = "--nonumbers" not in sys.argv
    to_step, ICONS["asked"] = r.o.live.router.to_step, []

    async def asked(name, a, *more, **kw):
        if name == "click_number":
            m = r.o.live.router.marks.live.get(a.get("number"))
            on = next((n for n, b in ICON_BOXES.items() if m and tuple(map(float, b)) == m.frame), "no such number")
            want, mk = ICON_BOXES[wants[-1]], r.o.live.router.marks
            ICONS["asked"].append((len(marks), a.get("number"), on, "right was", next((n for n in mk.shown if mk.live[n].frame == tuple(map(float, want))), None)))
        elif name != "click_text":
            ICONS["asked"].append((len(marks), name, a.get("what") or a))
        return await to_step(name, a, *more, **kw)
    r.o.live.router.to_step = asked
    marks: list = []

    def before(k, text, want):
        def go():
            if "--move" in sys.argv:
                icons_layout(k)
                SCENE["tree"] = icons_tree()
            wants.append((ICONS["third"] if "third" in text else ICONS["left"] if "left of" in text else want) if "--move" in sys.argv else want)
            marks.append(len(ICONS["log"]))
        return go
    await conversation(r, [(before(k, text, want), text) for k, (text, want) in enumerate(ICON_ASKS)])
    marks.append(len(ICONS["log"]))
    print(); good = exact = 0
    for (text, _), want, a, b, x in zip(ICON_ASKS, wants, marks, marks[1:], r.results):
        got = [c[0] for c in ICONS["log"][a:b]]
        good += bool(got) and got[0] == want; exact += got == [want]
        print(f"{'ok  ' if got == [want] else 'also' if got and got[0] == want else 'MISS'} {text:<52} want {want:<12} clicked {ICONS['log'][a:b]} asked {x['asked']} "
              f"{x['first'] if x['first'] is None else round(x['first'], 2)}s")
    print("numbers asked for, and what each was on:", ICONS["asked"])
    ts = sorted(x["first"] for x in r.results if x["first"] is not None)
    print(f"right first click: {good} of {len(ICON_ASKS)}; that and nothing else: {exact}; first action median {ts[len(ts) // 2]:.2f}s" if ts else "no action at all",
          f"(numbers {'on' if r.o.live.s.click_numbers else 'off'})")


TOUR_LINES = ["Go on Le Monde and tell me the news", "Go on my X.com tabs", "Go on the other one", "Go on the one on the right",
              "Okay, go on the tab that is right to this tab", "Okay, do the next tab", "Go back to the previous tab", "Open Claude Code",
              "Can you find the monkey thread for me", "No, go back to Chrome", "What are they doing with those monkeys",
              "Go in the browser history and find x.com",
              "Claude, go in the history of x.com", "Va sur GitHub"]


async def tour(r: Rig):
    def show():
        t = TOUR["tabs"][TOUR["at"]][0]
        print(f"    now    {SCENE['front']}: {t if SCENE['front'] == 'Google Chrome' else TOUR.get('thread')}", flush=True)
    TOUR.update(tabs=list(TOUR_TABS), at=2); SCENE.clear(); SCENE.update(tour_scene("Google Chrome"))
    await conversation(r, [(show, t) for t in TOUR_LINES])


async def main():
    r = Rig(); await r.up()
    try:
        await {"handsfree": handsfree, "talk": talk, "close": close, "tour": tour, "smooth": smooth, "clicks": clicks, "quick": quick, "aim": aim, "icons": icons}[sys.argv[1]](r)
    finally:
        log = open(os.path.join(r.tmp, "log")).read().splitlines()[-6:]
        await r.down()
        print("\ndaemon log tail:", *log, sep="\n  ")

asyncio.run(main())
