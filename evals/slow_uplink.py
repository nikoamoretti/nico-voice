"""The voice behind the video on a slow uplink, before and after frames wait for the one ahead of them to be read.

The real google-genai client and the real conversation with its own video loop, against a stand-in for Gemini on this Mac, behind
a relay that lets the uplink through at a set speed. No key, no network, no microphone: numbered chunks of silence every 40 ms,
and frames of random bytes the size of a JPEG. The stand-in does not offer permessage-deflate, and neither does Google's
endpoint (checked 24 Dec 2026).

    cd orchestrator && uv run python ../evals/slow_uplink.py                       # 2 Mbit/s, before then after, about a minute
    uv run python ../evals/slow_uplink.py --mbit 1 --kb 230 --rtt 300 --calm
    uv run python ../evals/slow_uplink.py --freeze 12        # the line stops while a frame is on its way, then comes back
    uv run python ../evals/slow_uplink.py --drop             # the connection is lost while a frame is on its way
    uv run python ../evals/slow_uplink.py --hour             # an hour's worth of frames in fast time: nothing piles up

    uv run python ../evals/slow_uplink.py --answers          # tool answers carry pictures too

"Before" is the same code with the ping behind each picture switched off.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import socket
import statistics
import struct
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent / "orchestrator"
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
os.environ["GEMINI_API_KEY"] = "test-not-real"

from google import genai                                    # noqa: E402
from websockets.asyncio.server import serve                 # noqa: E402
from websockets.exceptions import ConnectionClosed          # noqa: E402

from voice_os.config import load_config                     # noqa: E402
from voice_os.live import uplink as U                       # noqa: E402
from voice_os.main import build, build_live                 # noqa: E402

from fakes import FakeDaemon, frame_meta                    # noqa: E402
from skydive_rig import APPS                                # noqa: E402

CAPTURE_S = 0.1                                             # what a picture takes to make on the Mac
REAL_CLIENT, REAL_PING = genai.Client, U.ping_behind


def numbered(data: str) -> int:
    return struct.unpack("<I", base64.urlsafe_b64decode(data[:8])[:4])[0]


class Line:
    """Gemini's end, and a relay in front of it: the uplink at `mbit`, half the round trip each way, and it can freeze or drop."""

    def __init__(self, mbit: float, rtt_ms: float):
        self.rate, self.delay = mbit * 1e6 / 8, rtt_ms / 2000
        self.audio: dict[int, float] = {}                   # chunk number: when it arrived
        self.video: list[tuple[int, float]] = []
        self.stuck: set[int] = set()
        self.writers: list[asyncio.StreamWriter] = []
        self.made = self.setups = 0

    async def gemini(self, ws):
        await ws.recv()
        self.setups += 1
        await ws.send(json.dumps({"setupComplete": {}}))
        await ws.send(json.dumps({"sessionResumptionUpdate": {"newHandle": f"h{self.setups}", "resumable": True}}))
        try:
            async for m in ws:
                sent = json.loads(m).get("realtime_input", {})
                if "audio" in sent:
                    self.audio[numbered(sent["audio"]["data"])] = time.monotonic()
                elif "video" in sent:
                    self.video.append((numbered(sent["video"]["data"]), time.monotonic()))
        except ConnectionClosed:                            # dropped on purpose
            pass

    async def relay(self, r, w):
        self.made += 1
        me = self.made
        self.writers.append(w)
        r2, w2 = await asyncio.open_connection("127.0.0.1", self.port)

        async def pump(a, b, rate):
            queue: asyncio.Queue = asyncio.Queue()

            async def out():
                while True:
                    due, data = await queue.get()
                    if data is None:
                        break
                    await asyncio.sleep(max(0.0, due - time.monotonic()))
                    while me in self.stuck:
                        await asyncio.sleep(0.01)
                    try:
                        b.write(data)
                        await b.drain()
                    except OSError:
                        break
                b.close()
            writing = asyncio.ensure_future(out())
            free = time.monotonic()
            try:
                while data := await a.read(4096):
                    while me in self.stuck:
                        await asyncio.sleep(0.01)
                    if rate:
                        free = max(free, time.monotonic() - 0.02) + len(data) / rate
                        await asyncio.sleep(max(0.0, free - time.monotonic()))
                    queue.put_nowait((time.monotonic() + self.delay, data))
            except OSError:
                pass
            queue.put_nowait((0.0, None))
            await writing
        await asyncio.gather(pump(r, w2, self.rate), pump(r2, w, 0))

    async def __aenter__(self):
        self.server = await serve(self.gemini, "127.0.0.1", 0, ping_interval=None, close_timeout=0.2, max_size=None, compression=None)
        self.port = self.server.sockets[0].getsockname()[1]
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)     # or the relay itself would swallow the backlog
        sock.bind(("127.0.0.1", 0))
        self.front = await asyncio.start_server(self.relay, sock=sock, limit=32768)
        url = f"ws://127.0.0.1:{sock.getsockname()[1]}"

        def local(**kw):
            c = REAL_CLIENT(**kw)
            c._api_client._websocket_base_url = lambda *a, **k: url
            c._api_client._websocket_ssl_ctx.pop("ssl", None)
            return c
        genai.Client = local
        return self

    async def __aexit__(self, *a):
        self.stuck.clear()
        self.front.close()
        for w in self.writers:
            w.transport.abort()
        self.server.close()


class Screen(FakeDaemon):
    """A screen that has always changed. Each picture carries its number."""

    def __init__(self, kb: int):
        super().__init__()
        self.size, self.taken = kb * 1000, []

    async def call(self, method, timeout=10.0, **params):
        if method != "screen.capture_frame":
            return {"ok": True}
        self.taken.append(time.monotonic())
        n = len(self.taken) - 1
        await asyncio.sleep(CAPTURE_S)
        meta = frame_meta(f"h{n}")
        meta["jpeg_b64"] = base64.b64encode(struct.pack("<I", n) + os.urandom(self.size - 4)).decode()
        return meta


class Mic:
    def __init__(self, mgr):
        self.mgr, self.sent, self.stop = mgr, {}, False

    async def run(self):
        t, i = time.monotonic(), 0
        while not self.stop:
            i += 1
            self.sent[i] = time.monotonic()
            self.mgr.on_mic_chunk({"pcm_b64": base64.b64encode(struct.pack("<I", i) + bytes(1276)).decode(), "rate": 16000})
            t += 0.04
            await asyncio.sleep(max(0.0, t - time.monotonic()))


def conversation(daemon, tmp: Path):
    cfg = load_config()
    orch = build(cfg, daemon, use_llama=False, traces_path=str(tmp / "t.db"), snapshot_dir=str(tmp / "s"), supervised=True)
    mgr = build_live(orch, cfg)
    mgr.apps = APPS
    return mgr


def pct(values, p):
    return sorted(values)[min(len(values) - 1, int(len(values) * p))] if values else float("nan")


async def until(what, limit: float) -> bool:
    end = time.monotonic() + limit
    while not what():
        if time.monotonic() > end:
            return False
        await asyncio.sleep(0.02)
    return True


async def answers(mgr, a) -> None:
    """A tool answer with a picture in it (the numbered one of click_control) every few seconds."""
    for n in range(1, 1000):
        await asyncio.sleep(4)
        await mgr._respond(SimpleNamespace(id=f"a{n}", name="click_control"), {"ok": True}, os.urandom(a.kb * 1000))


async def run(a, after: bool, tmp: Path) -> None:
    U.ping_behind = REAL_PING if after else (lambda session: None)
    async with Line(a.mbit, a.rtt) as line:
        screen = Screen(a.kb)
        mgr = conversation(screen, tmp)
        assert await asyncio.wait_for(mgr.start_session(), 30)
        mic = Mic(mgr)
        talking = asyncio.ensure_future(mic.run())
        await asyncio.sleep(2)
        if not a.calm:
            mgr._burst_until = float("inf")                 # the screen is being worked: 2.5 looks a second
        began = time.monotonic()
        said = ""
        answering = asyncio.ensure_future(answers(mgr, a)) if a.answers else None
        if a.freeze or a.drop:
            await asyncio.sleep(4)
            n = len(screen.taken)
            await until(lambda: len(screen.taken) > n, 5)
            await asyncio.sleep(CAPTURE_S + 0.05)           # a frame is on the wire
            if a.drop:
                for w in line.writers:
                    w.transport.abort()
            else:
                line.stuck.update(range(1, line.made + 1))
                await asyncio.sleep(a.freeze)
                line.stuck.clear()
            back = time.monotonic()
            fresh = await until(lambda: any(screen.taken[i] > back for i, _ in line.video), 25)
            said = f"a picture taken after it arrived {time.monotonic() - back:.1f} s later | " if fresh else "NO PICTURE EVER AGAIN | "
            await asyncio.sleep(4)
        else:
            await asyncio.sleep(a.seconds)
        ended = time.monotonic()
        mic.stop = True
        if answering:
            answering.cancel()
        await talking
        seen = -1
        for _ in range(20):                                 # what is still on its way arrives
            if len(line.audio) == seen:
                break
            seen = len(line.audio)
            await asyncio.sleep(1)
        said_in = [i for i, t in mic.sent.items() if began <= t < ended]
        delays = [(line.audio[i] - mic.sent[i]) * 1000 for i in said_in if i in line.audio]
        frames = [(at - screen.taken[n]) * 1000 for n, at in line.video if began <= at < ended]
        print(f"  {'after ' if after else 'before'} mic ms median {statistics.median(delays):5.0f} p95 {pct(delays, .95):5.0f} max {max(delays):5.0f}"
              f" (n={len(said_in)}, lost {len(said_in) - len(delays)}) | {said}reconnects {mgr.stats.reconnects} |"
              f" pictures delivered {len(frames) * 60 / (ended - began):3.0f}/min, age ms median {pct(frames, .5):5.0f} p95 {pct(frames, .95):5.0f}"
              f" | looks skipped {mgr.stats.frames_held} | alive {mgr.active}", flush=True)
        await mgr.stop_session()


async def hour(a, tmp: Path) -> None:
    """45 frames a minute for 60 minutes, as fast as the local socket takes them."""
    async with Line(0, 0) as line:
        line.rate = 0
        mgr = conversation(Screen(20), tmp)
        assert await mgr.start_session()
        mgr.s.video_max_frames_per_minute = 10_000
        global CAPTURE_S
        CAPTURE_S = 0
        most, start_bytes = 0, 0
        tracemalloc.start()
        for i in range(2700):
            await mgr._send_frame(force=i % 10 == 0)        # every tenth one as a tool's picture would be
            most = max(most, len(mgr.session._ws.pending_pings))
            if i % 3 == 0:
                await asyncio.sleep(0.002)
            if i in (300, 2699):
                await asyncio.sleep(0.3)
                mgr.daemon.taken.clear(), line.video.clear(), mgr.daemon.calls.clear(), mgr._frame_times.clear()
                if i == 300:
                    start_bytes = tracemalloc.get_traced_memory()[0]
        grew = tracemalloc.get_traced_memory()[0] - start_bytes
        print(f"  hour: {mgr.stats.frames_sent} sent, {mgr.stats.frames_held} skipped, pongs waited for: most {most}, at the end "
              f"{len(mgr.session._ws.pending_pings)}; memory from frame 300 to the end {grew / 1024:+.0f} KB", flush=True)
        await mgr.stop_session()


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mbit", type=float, default=2.0, help="uplink speed")
    p.add_argument("--rtt", type=float, default=100.0, help="round trip, ms")
    p.add_argument("--kb", type=int, default=100, help="size of one picture's JPEG")
    p.add_argument("--seconds", type=float, default=20.0)
    p.add_argument("--calm", action="store_true", help="1 look a second instead of the burst rate")
    p.add_argument("--freeze", type=float, default=0.0, help="seconds the line stops for")
    p.add_argument("--drop", action="store_true")
    p.add_argument("--answers", action="store_true", help="a tool answer with a picture in it every 4 s")
    p.add_argument("--hour", action="store_true")
    p.add_argument("--only", choices=("before", "after"))
    a = p.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        if a.hour:
            return await hour(a, Path(tmp))
        print(f"uplink {a.mbit:g} Mbit/s, round trip {a.rtt:g} ms, picture {a.kb} KB, {'calm' if a.calm else 'burst'}"
              f"{f', frozen {a.freeze:g} s' if a.freeze else ''}{', picture answers' if a.answers else ''}{', dropped' if a.drop else ''}, load {os.getloadavg()[0]:.0f}", flush=True)
        for after in (False, True):
            if a.only in (None, "after" if after else "before"):
                await run(a, after, Path(tmp))


if __name__ == "__main__":
    asyncio.run(main())
