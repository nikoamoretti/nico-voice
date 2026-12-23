"""OpenAI's own speed test for Skydive, run through this assistant: click the lit square, 60 seconds, count the hits.

    cd orchestrator && key run GEMINI_LIVE_API_KEY -- uv run python ../evals/click_test.py run|each|probe [seconds]

The real gemini-4-live conversation, the real signed daemon, real pictures of this Mac and REAL clicks, which are let through
only inside the test window this opens; a click aimed anywhere else is recorded and not made. The pointer moves for a minute.
`run` says it once ("keep clicking until I say stop"), `each` says "click the blue square" again for every click, `probe` only
checks that the daemon sees the window (no model). Uses the same balance as the other live evals: do not loop it.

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
mode, seconds = sys.argv[1], float(sys.argv[2]) if len(sys.argv) > 2 else 60.0
say = sys.argv[3] if len(sys.argv) > 3 else ("Click the blue square. Each time you hit it, a new one lights up. "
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
        game = subprocess.Popen([os.path.join(PY, "bin", "python3"), os.path.join(HERE, "click_test_window.py"), log, str(seconds + 45)], env=env)
        await asyncio.sleep(2.5)
        w = await r.real("world.get_snapshot", include_tree=False)
        print("front:", (w.get("frontmost") or {}).get("name"), "| window:", (w.get("window") or {}).get("title"), (w.get("window") or {}).get("bounds"))
        print("game:", open(log).read().strip().splitlines()[:2])
        if mode == "probe":
            return
        started = await r.mgr.start_session()
        await asyncio.sleep(1.5)
        huds = [(kw.get("title"), kw.get("detail"), kw.get("style")) for t, m, kw in r.calls if m == "hud.update"][-4:]
        print("session:", started, "active:", r.mgr.active, "open:", r.mgr.is_open, "connect ms:", r.connect_ms, "| hud:", huds)
        if not r.mgr.active:
            return
        if mode == "each":                                   # one spoken request for every click
            t0 = time.monotonic(); ended = t0; said = 0
            while time.monotonic() - t0 < seconds:
                n = len([1 for _, k, _ in r.events if k == "answered"])
                await r.say("Click the blue square.")
                said += 1
                limit = time.monotonic() + 6
                while time.monotonic() < limit and len([1 for _, k, _ in r.events if k == "answered"]) == n:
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
        print("OpenAI's video, 60 s: computer use 12 hits (4,656 ms), Skydive Default 210 (276 ms), Fastest 322 (178 ms)")
    finally:
        await r.down()
        if game: game.terminate()
        awake.terminate()

asyncio.run(main())
