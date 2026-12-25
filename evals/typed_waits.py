"""What `voice-os say` waits for when something is missing, as whole processes: the real CLI against a stand-in daemon and a stand-in
Gemini. Nothing real is reached, clicked or shown. Two source folders take turns, and their answers must be the same.

    uv run python ../evals/typed_waits.py <before>/orchestrator/src <after>/orchestrator/src [repeats] [case ...]
Every case once takes about a minute and a half, most of it the waits of the older code.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATTERY, SCREEN = ["battery"], ["what", "is", "on", "my", "screen"]
# name: words, what the daemon does (None: there is none; "left": only its socket file; a number: it comes up that many seconds late; a method: it dies when
# asked that), whether its process shows, Gemini ("silent", "refused", "nowhere", None: no key)
CASES = {
    "daemon": (BATTERY, "up", True, "silent"),
    "no daemon": (BATTERY, None, False, "silent"),
    "socket left over": (BATTERY, "left", False, "silent"),
    "Gemini silent": (SCREEN, "up", True, "silent"),
    "daemon 0.6 s late": (BATTERY, 0.6, True, "silent"),
    "daemon 2 s late": (BATTERY, 2.0, True, "silent"),
    "daemon 2 s late, no process yet": (BATTERY, 2.0, False, "silent"),
    "dies at hello": (BATTERY, "system.register_orchestrator", True, "silent"),
    "dies at the answer": (BATTERY, "hud.update", True, "silent"),
    "dies at the screen": (SCREEN, "world.get_snapshot", True, None),
    "no key": (SCREEN, "up", True, None),
    "no key, no daemon": (SCREEN, None, False, None),
    "Gemini refuses": (SCREEN, "up", True, "refused"),
    "no network": (SCREEN, "up", True, "nowhere"),
    "google-genai broken": (SCREEN, "up", True, "broken"),
    "google-genai broken, battery": (BATTERY, "up", True, "broken"),
}
SNAP = {"seq": 1, "frontmost": {"name": "Finder", "pid": 1}, "window": {"title": "Example", "bounds": [0, 0, 1440, 900]}, "tree": [],
        "battery": {"percent": 80, "on_ac": True, "bypass_local_gpu": False}, "paused": False}


def on_loop(loop: asyncio.AbstractEventLoop, coro):
    return asyncio.run_coroutine_threadsafe(coro, loop).result()


async def daemon(path: str, how, shown: list[str]):
    async def client(reader, writer):
        while line := await reader.readline():
            m = json.loads(line)
            if m["method"] == how:
                break
            if m["method"] == "hud.update":
                shown.append(m["params"]["title"])
            res = SNAP if m["method"] == "world.get_snapshot" else {"ok": True}
            writer.write((json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": res}) + "\n").encode())
        writer.close()
    if isinstance(how, float):
        await asyncio.sleep(how)
    old = os.umask(0o177)
    try:
        return await asyncio.start_unix_server(client, path=path)
    finally:
        os.umask(old)


def run(src: str, case: str, loop: asyncio.AbstractEventLoop, port: int, box: str) -> tuple[float, dict]:
    words, how, process, gemini = CASES[case]
    d = tempfile.mkdtemp(prefix="tw-")
    sock, shown = os.path.join(d, "s"), []
    os.makedirs(os.path.join(d, "home"))
    env = {"HOME": os.path.join(d, "home"), "PATH": f"{box}/bin:/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8", "PYTHONPATH": src,
           "VOICEOS_SOCKET": sock, "VOICEOS_CONFIG_DIR": f"{box}/config", "DAEMON_SHOWS": "1" if process else ""}
    if gemini:
        env["GEMINI_LIVE_API_KEY"] = "test-not-real"
        env["GOOGLE_GEMINI_BASE_URL"] = {"refused": "https://127.0.0.1:1", "nowhere": "https://nowhere.invalid"}.get(gemini, f"https://127.0.0.1:{port}")
    if gemini == "broken":
        env["PYTHONPATH"] = f"{box}/broken:{src}"
    server = None
    if how == "left":
        gone = socket.socket(socket.AF_UNIX)
        gone.bind(sock)
        gone.close()
        os.chmod(sock, 0o600)
    elif isinstance(how, float):
        server = asyncio.run_coroutine_threadsafe(daemon(sock, how, shown), loop)       # not up yet
    elif how:
        server = on_loop(loop, daemon(sock, how, shown))
    t0 = time.perf_counter()
    p = subprocess.run([sys.executable, "-c", "from voice_os.main import cli; cli()", "say", *words], env=env, cwd=d, capture_output=True, text=True, timeout=90)
    ms = (time.perf_counter() - t0) * 1000
    if server is not None:
        server = server.result() if hasattr(server, "result") else server
        loop.call_soon_threadsafe(server.close)
    err = p.stderr.strip().splitlines()
    out = re.sub(r'"ms": [\d.]+', '"ms": 0', p.stdout)
    log = os.path.join(env["HOME"], ".voice-os/activity.log")
    noted = re.sub(r"^\S+ \S+|\d+ms", "", open(log).read(), flags=re.M) if os.path.exists(log) else ""
    shutil.rmtree(d, ignore_errors=True)
    return ms, {"exit": p.returncode, "out": out, "err": err[:1] + err[-1:], "log": noted, "hud": shown}


def main() -> int:
    before, after = (os.path.abspath(x) for x in sys.argv[1:3])
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    cases = sys.argv[4:] or list(CASES)
    box = tempfile.mkdtemp(prefix="tw-box-")
    shutil.copytree(os.path.join(ROOT, "config"), f"{box}/config")
    models = open(f"{box}/config/models.yaml").read()
    open(f"{box}/config/models.yaml", "w").write(models.replace("127.0.0.1:8089", "127.0.0.1:1"))      # no local model
    os.makedirs(f"{box}/bin")
    os.makedirs(f"{box}/broken/google")
    open(f"{box}/broken/google/__init__.py", "w").write("raise ImportError('google-genai is broken')\n")
    # the real pgrep is run for its time, but another daemon on this Mac must not decide the result
    open(f"{box}/bin/pgrep", "w").write('#!/bin/sh\n/usr/bin/pgrep "$@" >/dev/null\n[ -n "$DAEMON_SHOWS" ]\n')
    os.chmod(f"{box}/bin/pgrep", 0o755)
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    async def silent(_reader, _writer):
        await asyncio.sleep(3600)
    port = on_loop(loop, asyncio.start_server(silent, "127.0.0.1", 0)).sockets[0].getsockname()[1]
    different = 0
    for case in cases:
        times, seen = {before: [], after: []}, {before: [], after: []}
        run(before, case, loop, port, box) if n > 1 else None                                         # not counted: fills the caches
        for i in range(n):
            for src in ((before, after) if i % 2 == 0 else (after, before)):
                ms, answer = run(src, case, loop, port, box)
                times[src].append(ms)
                seen[src].append(answer)
        row = [f"{statistics.median(t):6.0f} (max {max(t):.0f})" for t in times.values()]
        a, b = seen[before][0], seen[after][0]
        diff = [k for k in a if any(x[k] != a[k] for x in seen[before]) or any(x[k] != a[k] for x in seen[after])]
        print(f"{case:32} before {row[0]:20} after {row[1]:20} ms n={n} exit {b['exit']} " + ("same answers" if not diff else f"DIFFERENT: {diff}"), flush=True)
        for k in diff:
            print(f"    {k}: {a[k]!r}\n     -> {b[k]!r}")
        different += bool(diff)
    print(f"load {os.getloadavg()[0]:.0f}")
    shutil.rmtree(box, ignore_errors=True)
    return 1 if different else 0


if __name__ == "__main__":
    sys.exit(main())
