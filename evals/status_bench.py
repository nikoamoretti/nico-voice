"""What the once-a-second lock look costs the daemon: `system.status` asked in full against `only: ["screen_locked"]`.
A private daemon on a temporary socket; nothing is clicked, typed, recorded or sent anywhere. About a minute a run.
    uv run python ../evals/status_bench.py full|only|idle [seconds]   VOICEOS_DAEMON_BIN=<other build> for another binary
An older binary ignores `only` and answers in full. `idle` asks only pings: the CPU the daemon and tccd use anyway."""
import asyncio
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "orchestrator/src"))
from voice_os.ipc_client import DaemonClient                     # noqa: E402

BIN = os.environ.get("VOICEOS_DAEMON_BIN") or os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon")


def cpu_s(pids):
    """CPU seconds so far (ps prints [h:]m:ss.cc)."""
    out = subprocess.run(["ps", "-o", "time=", "-p", ",".join(map(str, pids))], capture_output=True, text=True).stdout.split()
    return sum(sum(float(x) * 60 ** i for i, x in enumerate(reversed(t.split(":")))) for t in out)


def spread(ms):
    ms = sorted(ms)
    return f"median {statistics.median(ms):6.2f}  p95 {ms[int(0.95 * (len(ms) - 1))]:6.2f}  n {len(ms)}"


async def main(mode, seconds):
    d = tempfile.mkdtemp(prefix="vo-", dir="/tmp")
    path = os.path.join(d, "d.sock")
    p = subprocess.Popen([BIN], env={**os.environ, "VOICEOS_SOCKET": path, "VOICEOS_OFFLINE": "1"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    c = DaemonClient(path)
    kw = {"only": ["screen_locked"]} if mode == "only" else {}

    async def timed(method, **params):
        t = time.perf_counter()
        r = await c.call(method, **params)
        return (time.perf_counter() - t) * 1000, r
    try:
        await c.connect(retries=80)
        await asyncio.sleep(3)                                   # the start-up work and its pill are over
        tccd = [int(x) for x in subprocess.run(["pgrep", "-x", "tccd"], capture_output=True, text=True).stdout.split()]
        status, behind, alone, keys = [], [], [], 0
        d0, t0, start = cpu_s([p.pid]), cpu_s(tccd), time.monotonic()
        for i in range(seconds):                                 # one look a second, as the watchdog does
            alone.append((await timed("system.ping"))[0])
            first = asyncio.ensure_future(timed("system.ping" if mode == "idle" else "system.status", **kw))
            second = asyncio.ensure_future(timed("system.ping"))         # handled on the main thread after the status
            (ms, r), (ms2, _) = await asyncio.gather(first, second)
            status.append(ms); behind.append(ms2); keys = len(r)
            await asyncio.sleep(max(0.0, start + i + 1 - time.monotonic()))
        minute = 60 / (time.monotonic() - start)
        d_cpu, t_cpu = (cpu_s([p.pid]) - d0) * minute * 1000, (cpu_s(tccd) - t0) * minute * 1000
        held = max(0.0, statistics.median(behind) - statistics.median(alone)) * 60
        print(f"{mode}: {keys} fields, load {os.getloadavg()[0]:.1f}, screen_locked={r.get('screen_locked')}")
        print(f"  status ms          {spread(status)}")
        print(f"  ping behind it ms  {spread(behind)}")
        print(f"  ping alone ms      {spread(alone)}")
        print(f"  per minute at 1/s: main thread held {held:.0f} ms, daemon CPU {d_cpu:.0f} ms, tccd CPU {t_cpu:.0f} ms (all of tccd)")
        await c.call("system.shutdown")
    finally:
        await c.close()
        p.terminate()
        p.wait(5)
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "only", int(sys.argv[2]) if len(sys.argv) > 2 else 50))
