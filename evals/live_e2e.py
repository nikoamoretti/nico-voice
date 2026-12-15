"""End to end through the REAL audio path: spoken clips -> signed daemon (VAD, ASR / push-to-talk PCM) -> orchestrator -> tiers.
Every action that would touch an app is recorded, not performed. The screen is a synthetic image, never the user's.
    key run GEMINI_LIVE_API_KEY -- uv run python ../evals/live_e2e.py handsfree|ptt|close [-v]
"""
from __future__ import annotations

import asyncio, base64, io, json, os, shutil, subprocess, sys, tempfile, time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "orchestrator", "src"))
from voice_os import main as M                                   # noqa: E402
from voice_os.config import load_config                          # noqa: E402
from voice_os.ipc_client import DaemonClient                     # noqa: E402

BIN = os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon")
WS = os.path.expanduser("~/.voice-os/workspace/e2e")
DRY = ("jxa.run", "ax.perform", "hid.", "app.", "tts.say", "earcon.play", "hud.update", "cursor.move")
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
    return {**synthetic_frame(), "frame_hash": "browser", "jpeg_b64": base64.b64encode(b.getvalue()).decode()}


def browser_scene(front: str) -> dict:
    tabs = [{"id": f"e{i + 1}", "role": "AXRadioButton", "label": t, "enabled": True, "focused": False, "frame": [80 + i * 240, 6, 230, 34]} for i, t in enumerate(TABS)]
    if front != "Google Chrome":
        return {"front": front, "title": front, "tree": [{"id": "e1", "role": "AXButton", "label": "New chat", "enabled": True, "focused": False, "frame": [10, 60, 100, 30]}]}
    return {"front": front, "title": TABS[3] + " - Google Chrome - Nico", "tree": tabs}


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
        self.acts: list = []; self.heard: list = []; self.t0 = time.time()
        real = self.d.call
        frame = synthetic_frame()

        async def call(method, timeout=10.0, **kw):
            if method == "speech.start": kw["mic"] = False
            if method == "screen.capture_frame": return browser_frame() if SCENE["front"] == "Google Chrome" else dict(frame)
            if method == "world.get_snapshot":
                return {"seq": 1, "frontmost": {"name": SCENE["front"], "pid": 1}, "window": {"title": SCENE["title"]}, "paused": False,
                        "battery": {"percent": 90, "on_ac": True, "bypass_local_gpu": False}, "tree": SCENE["tree"]}
            if method == "app.open" and CHROME: SCENE.update(browser_scene(kw["name"]))
            if method == "jxa.run" and "tabs" in kw["script"]:          # a pretend Chrome: list, or close by id
                if "JSON.stringify" in kw["script"]:
                    return {"ok": True, "output": json.dumps([[{"w": 1, "t": i + 1, "title": x[0], "url": x[1], "active": i == len(CHROME) - 1} for i, x in enumerate(CHROME) if x]])}
                i = int(kw["script"].split("tabs.byId(")[1].split(")")[0]) - 1
                t, CHROME[i] = CHROME[i], None; self.acts.append((0, "CLOSED", t[0])); return {"ok": True, "output": "ok"}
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
        M.build_live(self.o, cfg)
        self.d.on("speech.transcript", lambda p: self.heard.append(p["text"]))
        self.loop = asyncio.ensure_future(M.run_local_voice(self.o, cfg))
        await asyncio.sleep(3)

    async def down(self):
        self.loop.cancel()
        await self.o.live.close("end")
        try: await self.real("system.shutdown")
        except Exception: pass
        self.p.terminate(); shutil.rmtree(self.tmp, ignore_errors=True); shutil.rmtree(WS, ignore_errors=True)

    def real_acts(self):
        return [a for a in self.acts if a[1] not in ("hud.update", "earcon.play")]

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


PTT = ["click the export button", "how much is the quarterly revenue on this screen", "open Safari", "scroll down", "delete the account", "type hello world",
       "open New York Times", "go to the Guardian", "open Le Monde", "search Google for the weather in Bandol", "open Chrome", ""]


async def ptt(r: Rig):
    s = r.o.live
    orig = s._on_message

    async def spy(m):
        sc = m.server_content
        if "-v" in sys.argv and (m.tool_call or m.go_away or (sc and (sc.input_transcription or sc.output_transcription or sc.turn_complete))):
            print("      <-", "TOOL " + str([(f.name, f.args) for f in m.tool_call.function_calls]) if m.tool_call else "",
                  f"in={sc.input_transcription.text!r}" if sc and sc.input_transcription else "", f"out={sc.output_transcription.text!r}" if sc and sc.output_transcription else "",
                  "TURN_COMPLETE" if sc and sc.turn_complete else "", "GO_AWAY" if m.go_away else "")
        await orig(m)
    if getattr(orig, "__name__", "") != "spy": s._on_message = spy
    for t in PTT:
        r.acts.clear(); r.t0 = time.time()
        print(f"- hold+{t!r}", flush=True)
        await r.real("speech.ptt", down=True)
        await r.real("speech.feed_file", path=clip(t or "[[slnc 1200]]"), trailing_silence_ms=200, timeout=60)
        await r.real("speech.ptt", down=False)
        rel = time.time()
        for _ in range(80):
            await asyncio.sleep(0.1)
            h = r.huds()
            if h and h[-1][0] in ("done", "error", "confirm"): break
        if s.task is not None and r.o.confirmer.pending: r.o.confirmer.cancel(); await asyncio.sleep(1.5)
        print(f"    heard {s.task.utterance if s.task else None!r}\n    did   {[(a[1], json.dumps(a[2])[:150]) for a in r.real_acts()]}\n    hud   {r.huds()[-2:]}  {time.time() - rel:.1f}s after release; open={s.is_open} stats={s.stats}", flush=True)


CLOSE = [("Google Chrome", t) for t in ("Close the New York Times tab", "close it", "close this", "close New York Times", "close the Gmail tab")] + [("Claude", t) for t in ("Close the New York Times tab", "close New York Times")]


async def close(r: Rig):
    import shutil as _  # noqa: F401
    global PTT
    for front, text in CLOSE:
        SCENE.clear(); SCENE.update(browser_scene(front)); CHROME[:] = list(zip(TABS, URLS)); print(f"\n== {front} in front")
        PTT = [text]
        await ptt(r)


async def main():
    r = Rig(); await r.up()
    try:
        await {"handsfree": handsfree, "ptt": ptt, "close": close}[sys.argv[1]](r)
    finally:
        log = open(os.path.join(r.tmp, "log")).read().splitlines()[-6:]
        await r.down()
        print("\ndaemon log tail:", *log, sep="\n  ")

asyncio.run(main())
