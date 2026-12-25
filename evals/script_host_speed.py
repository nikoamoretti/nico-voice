"""What one `jxa.run` costs through the daemon: a new osascript (`warm` off, as before) against the kept-running host.

Starts a private daemon on its own socket; the scripts are pure JavaScript, so no app is asked anything.
Run from `orchestrator/`: `uv run python ../evals/script_host_speed.py [daemon binary]`
"""
import asyncio
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from voice_os.ipc_client import DaemonClient

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BIN = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon")
CASES = {"a small answer": "'ok'", "300 tabs as JSON": "JSON.stringify(Array.from({length:300},function(_,k){return {t:'page '+k,u:'https://e'+k+'.test/a/b'}}))"}


async def main() -> None:
    d = tempfile.mkdtemp(prefix="vo-", dir="/tmp")
    path = os.path.join(d, "d.sock")
    p = subprocess.Popen([BIN], env={**os.environ, "VOICEOS_SOCKET": path, "VOICEOS_OFFLINE": "1"}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        while not os.path.exists(path):
            await asyncio.sleep(0.1)
        c = DaemonClient(path)
        await c.connect()

        async def one(script: str, warm: bool) -> float:
            t = time.perf_counter()
            await c.call("jxa.run", script=script, isolated=True, warm=warm)
            return (time.perf_counter() - t) * 1000

        await one("1", True)                       # starts the host
        await asyncio.sleep(2)
        print(f"load {os.getloadavg()[0]:.1f}, ms: median / p95 (n)")
        for name, script in CASES.items():
            got: dict[bool, list[float]] = {False: [], True: []}
            for _ in range(40):
                for warm in (False, True):         # alternating
                    got[warm].append(await one(script, warm))
            for warm, v in got.items():
                v.sort()
                print(f"{name:18} {'warm host  ' if warm else 'new process'} {statistics.median(v):7.1f} / {v[int(len(v) * .95) - 1]:7.1f} ({len(v)})")
        await c.call("system.shutdown")
        await c.close()
    finally:
        p.terminate()
        p.wait(5)
        shutil.rmtree(d, ignore_errors=True)


asyncio.run(main())
