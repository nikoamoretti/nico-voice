"""OpenAI's own speed test for Skydive, run through this assistant: click the lit square, 60 seconds, count the hits.

    cd orchestrator && key run GEMINI_LIVE_API_KEY -- uv run python ../evals/click_test.py run|each|probe [seconds]

The real gemini-4-live conversation, the real signed daemon, real pictures of this Mac and REAL clicks, which are let through
only inside the test window this opens; a click aimed anywhere else is recorded and not made. The pointer moves for a minute.
`run` says it once ("keep clicking until I say stop"), `each` says "click the blue square" again for every click, `probe` only
checks that the daemon sees the window (no model). Uses the same balance as the other live evals: do not loop it.
`--buttons`: a window of real buttons with no words instead of the canvas (click_test_buttons.swift), so the host's checks
on a clicked point (live/aim.py) have controls to work with; `--nosnap` runs it without them, `--snap` adds the move onto
a nearby control. 24 Dec 2026, 40 s: without, 1 hit and five clicks on its old spot. It needs the Mac to itself:
it stops at once if another app is in front, and a hand on the mouse cancels what is running.

OpenAI's video (openai.com/index/meet-skydive, "Skydive evaluation video", 60 s each): ChatGPT computer use 12 hits, 4,656 ms a
click; Skydive Default 210 hits, 276 ms; Skydive Fastest 322 hits, 178 ms.
Here, 23 Dec 2026: `run` 2 hits (45 clicks, one every 1.26 s, 12 of them aimed outside the window), `each` 1 hit of 11. The first
click was exact both times; after it the model clicked where the first square had been, or walked away from it in steps of 50.
The pictures it was sent showed the new square (checked by eye): it does not aim from them.
"""
import asyncio, json, os, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import skydive_e2e as E
PY = sys.base_prefix                                    # the Python uv installed: it has Tk, its venv does not find Tcl
TITLE = "voice-os click test"
FLAGS = {a for a in sys.argv if a.startswith("--")}       # --picture: the screen after each click goes inside its answer too
BUTTONS = "--buttons" in FLAGS                            # real buttons instead of a canvas; --nosnap: without the host's checks
sys.argv = [a for a in sys.argv if a not in FLAGS]
mode, seconds = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 60.0
THING = "button" if BUTTONS else "square"
say = sys.argv[3] if len(sys.argv) > 3 else (f"Click the blue {THING}. Each time you hit it, a new one lights up. "
                                             "Keep clicking them as fast as you can until I say stop.")


class Rig(E.Rig):
    refused: list = []

    async def _allowed_for_real(self, method, kw):
        if method == "takeover.arm":
            return True
        if method == "hid.click":
            ok = await self.over_game(float(kw.get("x", -1)), float(kw.get("y", -1)))
            if not ok:
                self.refused.append((time.monotonic(), kw.get("x"), kw.get("y")))
            return ok
        return await super()._allowed_for_real(method, kw)

    async def over_game(self, x, y):
        w = await self.real("world.get_snapshot", include_tree=False)
        b = (w.get("window") or {}).get("bounds") or []
        # the real daemon refuses a click on a macOS question over the window, and that is how this found out it had to
        return TITLE in str((w.get("window") or {}).get("title")) and len(b) == 4 and b[0] <= x <= b[0] + b[2] and b[1] <= y <= b[1] + b[3]


async def main():
    out = os.path.expanduser("~/.voice-os/workspace/click-test"); os.makedirs(out, exist_ok=True)
    log = os.path.join(out, f"game-{int(time.time())}.jsonl")
    env = dict(os.environ, TCL_LIBRARY=f"{PY}/lib/tcl8.6", TK_LIBRARY=f"{PY}/lib/tk8.6")
    if E.voice_os_running() or E.screen_locked():
        print("voice-os is running or the screen is locked"); return
    awake = subprocess.Popen(["caffeinate", "-d", "-u", "-t", "300"])
    r = Rig(False, False)
    game = None
    try:
        await r.up()
        if BUTTONS:                                         # real buttons with no words: the Mac knows where each one is
            exe = os.path.join(out, "buttons")
            src = os.path.join(HERE, "click_test_buttons.swift")
            if not os.path.exists(exe) or os.path.getmtime(exe) < os.path.getmtime(src):
                subprocess.run(["swiftc", "-O", src, "-o", exe], check=True)
            game = subprocess.Popen([exe, log, str(seconds + 45)])
        else:
            game = subprocess.Popen([os.path.join(PY, "bin", "python3"), os.path.join(HERE, "click_test_window.py"), log, str(seconds + 45)], env=env)
        await asyncio.sleep(2.5)
        w = await r.real("world.get_snapshot", include_tree=BUTTONS, fresh=True)
        print("front:", (w.get("frontmost") or {}).get("name"), "| window:", (w.get("window") or {}).get("title"), (w.get("window") or {}).get("bounds"))
        print("game:", open(log).read().strip().splitlines()[:2])
        if BUTTONS:
            first = next((e for e in map(json.loads, open(log)) if e["kind"] == "window"), {})
            seen = [[e["frame"][0] + e["frame"][2] / 2, e["frame"][1] + e["frame"][3] / 2] for e in w.get("tree") or [] if len(e.get("frame") or []) == 4]
            off = [min((abs(a - x) + abs(b - y) for x, y in seen), default=999) for a, b in first.get("buttons", [])]
            print(f"controls the Mac sees: {len(seen)}; the window's {len(off)} buttons are each within {max(off, default=999):.0f} points of one")
        if mode == "probe":
            return
        if TITLE not in str((w.get("window") or {}).get("title")):
            print("the test window is not in front (someone is using another app): nothing was run"); return
        r.mgr.s.click_recheck, r.mgr.s.click_snap = "--nosnap" not in FLAGS, "--snap" in FLAGS
        r.mgr.s.click_numbers = "--nonumbers" not in FLAGS
        r.told = []                                         # what the host said about a click, beyond "ok"
        plain = r.mgr._respond

        async def noted(fc, payload, *more):
            if payload.get("note") or not payload.get("ok"):
                r.told.append((str(payload.get("error") or "")[:40], str(payload.get("note") or "")[:110]))
            await plain(fc, payload, *more)
        r.mgr._respond = noted
        r.mgr.s.picture_in_answer = "--picture" in FLAGS
        r.mgr._ear = None                                   # nothing here is a quick command; the Mac's own listening stays out of it
        if "--low" in FLAGS:                                # one level more thinking than the conversation normally runs at
            r.mgr.s.thinking_level = "LOW"
        r.pictures = 0
        sent = r.mgr._picture

        async def counted():
            jpeg = await sent()
            r.pictures += bool(jpeg)
            return jpeg
        r.mgr._picture = counted
        if "--bounce" in FLAGS:                             # a click that hit nothing is answered "nothing is there", with the screen now
            answer, state = r.mgr._respond, {"hits": 0, "bounced": 0}

            async def bounce(fc, payload, picture=None):
                hits = sum(1 for line in open(log) if '"hit"' in line)
                if fc.name == "click_xy" and payload.get("ok") and hits == state["hits"]:
                    state["bounced"] += 1
                    payload = {"ok": False, "error": "nothing is at that point: the screen has changed since the picture you chose it from. "
                               "The picture attached is the screen now. Find the target in it and click it where it is now."}
                    picture = picture or await r.mgr._picture()
                state["hits"] = hits
                await answer(fc, payload, picture)
            r.mgr._respond = bounce
            r.bounce = state
        started = await r.mgr.start_session()
        await asyncio.sleep(1.5)
        huds = [(kw.get("title"), kw.get("detail"), kw.get("style")) for t, m, kw in r.calls if m == "hud.update"][-4:]
        print("session:", started, "active:", r.mgr.active, "open:", r.mgr.is_open, "connect ms:", r.connect_ms, "| hud:", huds)
        if not r.mgr.active:
            return
        if mode == "each":                                   # one spoken request for every click
            t0 = time.monotonic(); ended = t0; said = 0
            while time.monotonic() - t0 < seconds:
                # a click made, or a point refused; an answer that asks for a number is the middle of a request, not its end
                over = (lambda: len([1 for _, k, d in r.events if k == "answered" and (d[1] or not r.mgr.s.click_numbers)]))
                n = over()
                await r.say(f"Click the blue {THING}.")
                said += 1
                limit = time.monotonic() + 7
                while time.monotonic() < limit and over() == n:
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.6)
            print("requests spoken:", said)
            wall0 = time.time() - (time.monotonic() - ended)
        else:
            ended = await r.say(say)
            wall0 = time.time() - (time.monotonic() - ended)
            await asyncio.sleep(seconds)
            await r.say("Stop.")
        await asyncio.sleep(4.0)
        g = [json.loads(line) for line in open(log)]
        hits = [e for e in g if e["kind"] == "hit" and 0 <= e["t"] - wall0 <= seconds]
        misses = [e for e in g if e["kind"] == "miss" and 0 <= e["t"] - wall0 <= seconds]
        asked = sorted(t - ended for t, k, d in r.events if k == "tool" and 0 <= t - ended <= seconds)
        gaps = sorted(b - a for a, b in zip(asked, asked[1:]))
        print(f"\n{len(hits)} hits and {len(misses)} misses in {seconds:.0f} s; {len(asked)} clicks asked for"
              + (f", one every {gaps[len(gaps) // 2]:.2f} s" if gaps else "") + f"; {len(r.refused)} aimed outside the window and not made")
        if hits:
            print("reaction to each square it hit (s):", [round(e["reaction"], 2) for e in hits])
        where = [(round(kw.get("x", 0)), round(kw.get("y", 0))) for t, m, kw in r.calls if m == "hid.click"]
        print("clicks made at (points):", where[:40])
        win = next(e for e in g if e["kind"] == "window")
        if BUTTONS:
            print("blue buttons were at:", [(round(e["at"][0]), round(e["at"][1])) for e in g if e["kind"] == "shown"][:40])
            print("misses:", [(e["on"], e.get("button")) for e in misses], "| numbers", "on" if r.mgr.s.click_numbers else "off", "| second look", "on" if r.mgr.s.click_recheck else "off", "| snap", "on" if r.mgr.s.click_snap else "off")
            print("told:", r.told[:30])
        else:
            print("squares were at:", [(win["x"] + e["cell"][0] * 40 + 20, win["y"] + e["cell"][1] * 40 + 20) for e in g if e["kind"] == "shown"][:40])
        if getattr(r, "bounce", None):
            print("clicks answered 'nothing is there':", r.bounce["bounced"])
        print("answers:", [(d[1], ) for t, k, d in r.events if k == "answered"][:30], "| pictures sent inside answers:", getattr(r, "pictures", "-"))
        if r.mgr.answer_error:
            print("an answer could not be sent:", r.mgr.answer_error)
        print("stats:", r.mgr.stats.reconnects, "reconnects;", r.mgr.stats.closes)
        print("OpenAI's video, 60 s: computer use 12 hits (4,656 ms), Skydive Default 210 (276 ms), Fastest 322 (178 ms)")
    finally:
        await r.down()
        if game: game.terminate()
        awake.terminate()

asyncio.run(main())
