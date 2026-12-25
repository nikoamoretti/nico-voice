"""How many pictures of the screen a conversation sends, and how old the newest one is when the user starts a sentence and when
they end it. The real session manager with a pretend screen, microphone and Gemini, on a clock that jumps: a few minutes of each
row take under a second. No network, no daemon, nothing of the real screen.

  uv run python ../evals/idle_pictures.py                            this code
  uv run python ../evals/idle_pictures.py --src <other checkout>/orchestrator/src     the same rows on another version

Counting starts 3 s after a first sentence was answered, except where the row says nothing has been said yet.
Age: the time since the newest picture that has arrived was taken; 0 while the screen still looks as it does in it.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import bisect
import os
import random
import selectors
import statistics
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "orchestrator"
CAPTURE_S = 0.09                                    # one screen.capture_frame round trip, measured 24 Dec 2026
PICTURE_KB = 200
CHUNK_S = 0.04
WORDS_AFTER_S = 0.7                                 # Gemini's transcript and answer, after the last sound
MINUTES = 4                                         # a silent conversation is ended after 5


class Jump(selectors.DefaultSelector):              # type: ignore[misc, valid-type]
    """Never waits: when the loop would sleep, its clock jumps instead."""
    now, asked = 0.0, 0

    def select(self, timeout=None):
        self.asked += 1
        got = super().select(0) if timeout is None or self.asked % 50 == 0 else []     # nothing real is waited for
        if not got and timeout:
            self.now += timeout
        return got


class JumpLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self.jump = Jump()
        super().__init__(self.jump)

    def time(self):
        return 1000.0 + self.jump.now


# -- what the screen shows: the times at which it changes, and to what --------------------------------------
def every(gap, end):
    return [i * gap for i in range(int(end / gap))]


def screen(kind, end, sentences, rng):
    """(times, looks): from times[i] on the screen looks like looks[i]."""
    if kind == "still":
        times = [0.0]
    elif kind == "caret":
        times = every(0.6, end)
        return times, [i % 2 for i in range(len(times))]
    elif kind == "clock":
        times = every(60.0, end)
    elif kind == "spinner":
        times = every(0.1, end)
    elif kind == "video":
        times = every(1 / 30, end)
    elif kind == "log":
        times, t = [], 0.0
        while t < end:
            times.append(t)
            t += rng.uniform(0.1, 2.5)
    elif kind == "before":                          # still, but for the 2.5 s before each sentence
        times = [0.0] + [s - 2.5 + 0.1 * i for s, _ in sentences for i in range(25)]
    return times, list(range(len(times)))


# -- what the microphone hears: (start, length) of each sound ---------------------------------------------------
def talk(gap, end, rng):
    out, t = [], 5.0 + rng.uniform(0, gap)
    while t < end - 6:
        out.append((t, rng.uniform(0.8, 3.0)))
        t += gap * rng.uniform(0.8, 1.2)
    return out


def clatter(end, rng):
    out, t = [], 1.0
    while t < end:
        out.append((t, rng.uniform(0.08, 0.32)))
        t += rng.uniform(0.6, 3.0)
    return out


def music(end, rng):
    out, t = [], 1.0
    while t < end:
        out.append((t, rng.uniform(1.0, 4.0)))
        t += out[-1][1] + rng.uniform(0.3, 1.5)
    return out


ROWS = [  # name, screen, a sentence every N s, room, how loud the sentences are, whether one was said before the row begins
    ("still screen, silence", "still", 0, None, (3000,), True),
    ("clock changes once a minute, silence", "clock", 0, None, (3000,), True),
    ("blinking caret, silence", "caret", 0, None, (3000,), True),
    ("spinner, silence", "spinner", 0, None, (3000,), True),
    ("video playing, silence", "video", 0, None, (3000,), True),
    ("scrolling log, silence", "log", 0, None, (3000,), True),
    ("spinner, silence, nothing said yet", "spinner", 0, None, (3000,), False),
    ("still, a sentence every 8 s", "still", 8, None, (3000,), True),
    ("spinner, a sentence every 8 s", "spinner", 8, None, (3000,), True),
    ("spinner, a sentence every 20 s", "spinner", 20, None, (3000,), True),
    ("spinner, a sentence every 60 s", "spinner", 60, None, (3000,), True),
    ("log, a sentence every 60 s", "log", 60, None, (3000,), True),
    ("2.5 s of change before each, every 20 s", "before", 20, None, (3000,), True),
    ("spinner, clatter in the room", "spinner", 0, clatter, (3000,), True),
    ("spinner, clatter, a sentence every 20 s", "spinner", 20, clatter, (3000,), True),
    ("spinner, music without words", "spinner", 0, music, (3000,), True),
    ("spinner, all too quiet, every 20 s", "spinner", 20, None, (200,), True),
    ("spinner, one in 3 too quiet, every 20 s", "spinner", 20, None, (3000, 3000, 200), True),
]


async def run(row, seed, tmp):
    from fakes import FakeDaemon, frame_meta
    from live_fakes import FakeConnector, server
    from voice_os.config import load_config
    from voice_os.main import build, build_live
    _, kind, gap, room, levels, spoken = row
    loop, rng, end = asyncio.get_running_loop(), random.Random(seed), MINUTES * 60.0
    sentences = talk(gap, end, rng) if gap else []
    times, looks = screen(kind, end, sentences, rng)
    noise = room(end, rng) if room else []
    zero = loop.time() + 7.0
    said = [(-4.7, 1.0)] * spoken + sentences       # counting begins at `zero`, 3 s after its words: nobody speaks or acts from there
    looks_at = lambda t: looks[max(0, bisect.bisect_right(times, t - zero) - 1)]
    pixels = base64.b64encode(bytes(64)).decode()
    captures, arrived = [], []                      # when each was asked for; (arrived, taken, what it shows)

    class Daemon(FakeDaemon):
        async def call(self, method, timeout=10.0, **p):
            if method != "screen.capture_frame":
                return {"ok": True}
            captures.append(loop.time())
            self.taken, self.shows = loop.time(), looks_at(loop.time())
            await asyncio.sleep(CAPTURE_S)
            changed = not p.get("only_if_changed") or p.get("since_hash") != str(self.shows)
            meta = frame_meta(str(self.shows), changed=changed)
            if changed:
                meta["jpeg_b64"] = pixels
            return meta

    async def no(_):
        return False

    cfg = load_config()
    daemon, conn = Daemon(), FakeConnector()
    o = build(cfg, daemon, confirm_decider=no, use_llama=False, traces_path=f"{tmp}/{rng.random()}.db", snapshot_dir=tmp, supervised=True)
    m = build_live(o, cfg, connector=conn, clock=loop.time, sleep=asyncio.sleep, ticker=asyncio.sleep)
    m.s.quick_commands = False                      # what the Mac's own recogniser would do is not measured here
    assert await m.start_session()
    s = conn.sessions[-1]
    send = s.send_realtime_input

    async def sent(**kw):
        if "video" in kw:
            arrived.append((loop.time(), daemon.taken, daemon.shows))
        else:
            await send(**kw)
            s.sent.clear()
    s.send_realtime_input = sent
    arrived.append((loop.time(), loop.time(), looks_at(loop.time())))

    def age(t):
        _, taken, shows = next(a for a in reversed(arrived) if a[0] <= t)
        return 0.0 if shows == looks_at(t) else t - taken

    async def gemini():
        for start, length in said:
            await asyncio.sleep(zero + start + length + WORDS_AFTER_S - loop.time())
            s.push(server(input_text="and what about this one"))
            s.push(server(output_text="It is blue.", turn_complete=True, status="IDLE"))

    gem = asyncio.ensure_future(gemini())
    sounds = sorted([(a, a + n, levels[i % len(levels)]) for i, (a, n) in enumerate(said)] + [(a, a + n, 1500) for a, n in noise])
    first = 0
    clip = {v: base64.b64encode(b"".join((v * (1 if (k // 8) % 2 else -1)).to_bytes(2, "little", signed=True) for k in range(640))).decode()
            for v in (30, 200, 1500, 3000)}
    while loop.time() - zero < end:
        t = loop.time() - zero
        while first < len(sounds) and sounds[first][1] < t - 5:
            first += 1
        near = [v for a, b, v in sounds[first:first + 12] if a <= t < b]
        m.on_mic_chunk({"pcm_b64": clip[max(near, default=30)]})
        await asyncio.sleep(CHUNK_S)
    n = sum(1 for a in arrived if a[0] >= zero)
    asked = sum(1 for c in captures if c >= zero)
    gem.cancel()
    await m.stop_session()
    at = lambda f: [age(zero + f(a, n)) for a, n in sentences]
    return n, asked, at(lambda a, n: a), at(lambda a, n: a + 0.3), at(lambda a, n: a + n)


def spread(xs):
    if not xs:
        return "-"
    xs = sorted(xs)
    return f"{statistics.median(xs):.2f} / {xs[min(len(xs) - 1, int(len(xs) * 0.95))]:.2f}"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--src", default=str(ROOT / "src"))
    p.add_argument("--seeds", type=int, default=8)
    a = p.parse_args()
    sys.path[:0] = [a.src, str(ROOT / "tests")]
    os.environ["GEMINI_API_KEY"] = "test-not-real"
    print(f"{MINUTES} minutes a row, {a.seeds} runs. Age of the newest picture in seconds, median / p95.")
    print(f"{'':42}{'pictures':>9}{'MB':>6}{'looks':>7}   {'as a sentence':>14}{'0.3 s into it':>15}{'as it ends':>14}{'n':>5}")
    print(f"{'':42}{'a min':>9}{'a min':>6}{'a min':>7}   {'starts':>14}")
    with tempfile.TemporaryDirectory() as tmp:
        for row in ROWS:
            pics, asked, ages = 0, 0, ([], [], [])
            for seed in range(a.seeds):
                loop = JumpLoop()
                got = loop.run_until_complete(run(row, seed, tmp))
                pics, asked = pics + got[0], asked + got[1]
                for into, xs in zip(ages, got[2:]):
                    into += xs
                loop.close()
            per = pics / a.seeds / MINUTES
            print(f"{row[0]:42}{per:9.1f}{per * PICTURE_KB / 1000:6.1f}{asked / a.seeds / MINUTES:7.1f}   "
                  f"{spread(ages[0]):>14}{spread(ages[1]):>15}{spread(ages[2]):>14}{len(ages[0]):5}", flush=True)


if __name__ == "__main__":
    main()
