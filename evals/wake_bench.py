"""What waking the recogniser is worth: a quick command said after a long pause, with and without the wake-up.

The real conversation manager and a real private daemon reading real audio (made with `say -o`, never played); Gemini and the
actions are pretend. The clip goes into the microphone path 40 ms at a time, at the speed of speech. Timed: from the last
sound to the action being done, and the daemon's read of the clip. No microphone, no key, nothing on screen.

    cd orchestrator && uv run python ../evals/wake_bench.py            # one run, about a minute: 2 samples each way
    VOICEOS_DAEMON_BIN=... for another build. Each run appends to --out, and --report sums it up.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "orchestrator" / "src"), str(ROOT / "orchestrator" / "tests")]

from skydive_rig import APPS, frame_meta, make_rig  # noqa: E402
from fakes import FakeDaemon  # noqa: E402
from voice_os.brain.tier0_aliases import Tier0  # noqa: E402
from voice_os.config import load_config  # noqa: E402
from voice_os.ipc_client import DaemonClient  # noqa: E402

CHUNK = 1280                                                    # 40 ms of 16 kHz, 16-bit


class Env:
    def setenv(self, k, v):
        os.environ[k] = v


class Ears(FakeDaemon):
    """Pretend actions, real recogniser."""
    def __init__(self, real, **kw):
        super().__init__(**kw)
        self.real, self.reads, self.done = real, [], asyncio.Event()

    async def call(self, method, timeout=10.0, **kw):
        if method == "speech.transcribe_pcm":
            t = time.monotonic()
            wake = not any(base64.b64decode(kw["pcm_b64"]))
            try:
                return await self.real.call(method, timeout=timeout, **kw)
            finally:
                self.reads.append(("wake" if wake else "clip", (time.monotonic() - t) * 1000))
        out = await super().call(method, timeout=timeout, **kw)
        if method == "hid.scroll":
            self.done.set()
        return out


def speech(folder: str, path: str | None) -> bytes:
    if not path:
        path = os.path.join(folder, "c.wav")       # `say` has hung on a busy Mac: give up, or pass a clip made before
        subprocess.run(["say", "-o", path, "--data-format=LEI16@16000", "Scroll down."], check=True, timeout=30)
    with wave.open(path) as w:
        return w.readframes(w.getnframes())


async def one(mgr, daemon, pcm: bytes) -> dict:
    """Say it into the microphone path in real time and wait for the scroll."""
    daemon.reads.clear()
    daemon.done.clear()
    done_before = mgr.stats.quick
    audio = bytes(CHUNK * 10) + pcm + bytes(CHUNK * 75)
    start = time.monotonic()
    for i in range(0, len(audio) - CHUNK + 1, CHUNK):
        await asyncio.sleep(max(0.0, start + (i // CHUNK) * 0.04 - time.monotonic()))
        mgr.on_mic_chunk({"pcm_b64": base64.b64encode(audio[i:i + CHUNK]).decode()})
        if daemon.done.is_set() and mgr.stats.quick > done_before:
            break
    ran = mgr.stats.quick > done_before
    return {"total_ms": mgr.stats.quick_ms if ran else None, "clip_ms": dict((k, v) for k, v in daemon.reads).get("clip"),
            "wake_ms": dict((k, v) for k, v in daemon.reads).get("wake")}


async def run(args) -> None:
    binary = os.environ.get("VOICEOS_DAEMON_BIN") or str(ROOT / "macos-daemon/.build/out/Products/Release/voiceos-daemon")
    if subprocess.run(["pgrep", "-x", "voiceos-daemon"], capture_output=True).returncode == 0:
        sys.exit("a daemon is running: this starts a private one and will not run beside it")
    folder = tempfile.mkdtemp(prefix="vo-wake-", dir="/tmp")
    sock = os.path.join(folder, "d.sock")
    proc = subprocess.Popen([binary], env={**os.environ, "VOICEOS_SOCKET": sock, "VOICEOS_OFFLINE": "1"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        real = DaemonClient(sock)
        await real.connect(retries=200, delay=0.1)
        await real.call("speech.start", model="v3", offline=True, mic=False, timeout=120)
        pcm = speech(folder, args.clip)
        cfg = load_config()
        daemon = Ears(real, frames=[frame_meta("a")])
        rig = make_rig(cfg, Path(folder), Env(), daemon=daemon)
        rig.orch.tier0 = Tier0(cfg.aliases, apps=APPS)
        rig.orch.activity_log = None
        mgr = rig.mgr
        mgr.clock = time.monotonic
        mgr.router.phonetic = rig.orch.tier0.phonetic
        assert await mgr.start_session()
        for _ in range(3):
            await real.call("speech.transcribe_pcm", pcm_b64=base64.b64encode(pcm).decode())
        wake = mgr._wake_ear
        arms = ["before", "after"] * args.pairs
        if random.random() < 0.5:
            arms.reverse()
        for arm in arms:
            mgr._wake_ear = wake if arm == "after" else lambda probe=False: None
            for _ in range(round(args.pause)):              # the pause, with the watchdog's look once a second
                await asyncio.sleep(1)
                mgr._probe_ear()
            slow = mgr._wake_slow
            mgr._quick_errors = 0                           # each sample on its own: one miss does not decide the next
            got = await one(mgr, daemon, pcm)
            got.update(arm=arm, slow=slow and arm == "after", load=round(os.getloadavg()[0], 1))
            print(json.dumps(got), flush=True)
            if args.out:
                with open(args.out, "a") as f:
                    f.write(json.dumps(got) + "\n")
        await mgr.stop_session()
        await real.close()
    finally:
        proc.terminate()
        proc.wait(5)
        shutil.rmtree(folder, ignore_errors=True)


def report(path: str) -> None:
    rows = [json.loads(line) for line in open(path)]
    for arm in ("before", "after"):
        mine = [r for r in rows if r["arm"] == arm]
        for key in ("clip_ms", "total_ms", "wake_ms"):
            v = sorted(r[key] for r in mine if r[key] is not None)
            if v:
                p95 = v[min(len(v) - 1, int(round(0.95 * (len(v) - 1))))]
                print(f"{arm:6} {key:8} median {statistics.median(v):4.0f}  p95 {p95:4.0f}  max {v[-1]:4.0f}  n {len(v)}")
        print(f"{arm:6} not run by the Mac: {sum(r['total_ms'] is None for r in mine)} of {len(mine)}"
              f", no wake-up after a slow one: {sum(r.get('slow', False) for r in mine)}")
    print("load", min(r["load"] for r in rows), "to", max(r["load"] for r in rows))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--pairs", type=int, default=2)
    p.add_argument("--pause", type=float, default=12.0)
    p.add_argument("--clip", help="a 16 kHz mono wav of \"Scroll down.\" made earlier")
    p.add_argument("--out")
    p.add_argument("--report")
    a = p.parse_args()
    if a.report:
        report(a.report)
    else:
        asyncio.run(run(a))
