"""What the daemon costs while nobody is asking it anything, before and after: `python evals/world_idle.py OLD NEW` (two daemon
binaries, runs alternating; `--reads OLD NEW` counts walks and times each kind of read). Leave the Mac alone while it runs, with the same app in front. Private daemons on temp sockets, offline;
nothing is clicked, typed, opened or heard. Prints counts and times only, never a window title or a label."""
import ctypes
import json
import os
import select
import socket
import statistics
import subprocess
import sys
import tempfile
import time

SECONDS, PAIRS = 40, 3
libc = ctypes.CDLL("/usr/lib/libproc.dylib")


class Usage(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16), ("user", ctypes.c_uint64), ("system", ctypes.c_uint64), ("rest", ctypes.c_uint64 * 60)]


def cpu_s(pid):
    r = Usage()
    if libc.proc_pid_rusage(pid, 2, ctypes.byref(r)):
        return 0.0                                          # not ours to read
    return (r.user + r.system) * 125 / 3 / 1e9              # Apple Silicon ticks


class Daemon:
    def __init__(self, binary):
        path = os.path.join(tempfile.mkdtemp(prefix="vo-", dir="/tmp"), "d.sock")
        self.p = subprocess.Popen([binary], env={**os.environ, "VOICEOS_SOCKET": path, "VOICEOS_OFFLINE": "1"},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if os.path.exists(path):
                break
            time.sleep(0.05)
        time.sleep(3)
        self.s = socket.socket(socket.AF_UNIX)
        self.s.connect(path)
        self.buf, self.n, self.events = b"", 0, 0
        if self.call("system.status").get("screen_locked"):        # a locked screen sends no notification: nothing to measure
            self.stop()
            raise SystemExit("the screen is locked: unlock it and run again")

    def line(self, wait=10.0):
        while b"\n" not in self.buf:
            if not select.select([self.s], [], [], wait)[0]:
                return None
            self.buf += self.s.recv(1 << 20)
        got, self.buf = self.buf.split(b"\n", 1)
        return json.loads(got)

    def call(self, method, **params):
        self.n += 1
        self.s.sendall(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}).encode() + b"\n")
        while True:
            got = self.line()
            if got.get("id") == self.n:
                return got["result"]
            self.events += 1

    def timed(self, **params):
        t = time.perf_counter()
        r = self.call("world.get_snapshot", **params)
        return (time.perf_counter() - t) * 1000, r

    def stop(self):
        self.p.terminate()
        self.p.wait(5)


def spread(ms):
    ms = sorted(ms)
    return f"median {statistics.median(ms):.2f} p95 {ms[int(0.95 * (len(ms) - 1))]:.2f} ms (n={len(ms)})" if ms else "none"


def idle(binary):
    """A world.changed subscriber and nothing else, which is what a waiting conversation looks like."""
    d = Daemon(binary)
    try:
        front = d.call("world.get_snapshot", include_tree=False)["frontmost"]["pid"]
        d.call("events.subscribe", topics=["world.changed"])
        d.events = 0
        a, fa, t = cpu_s(d.p.pid), cpu_s(front), time.monotonic()
        while (left := t + SECONDS - time.monotonic()) > 0:
            d.events += d.line(left) is not None
        dt = time.monotonic() - t
        out = {"daemon": (cpu_s(d.p.pid) - a) / dt * 60, "front": (cpu_s(front) - fa) / dt * 60, "changes": d.events / dt * 60}
        out["same"] = d.call("world.get_snapshot", include_tree=False)["frontmost"]["pid"] == front
        return out
    finally:
        d.stop()


def reads(binary):
    """Walks counted by watching tree_ts_ms (a read without the tree never walks), then the time each kind of read takes."""
    d = Daemon(binary)
    try:
        seen, t = set(), time.monotonic()
        while time.monotonic() - t < 20:
            seen.add(d.call("world.get_snapshot", include_tree=False)["tree_ts_ms"])
            time.sleep(0.05)
        print(f"  walks nobody asked for: {(len(seen) - 1) * 3}/min (20 s)")
        first, after = d.timed(include_tree=True), d.timed(include_tree=True)
        print(f"  first read after 20 s unread: {first[0]:.1f} ms, {len(first[1]['tree'])} controls; "
              f"next {after[0]:.1f} ms, {len(after[1]['tree'])}; complete {first[1]['tree_complete']}")
        print("  no tree:", spread([d.timed(include_tree=False)[0] for _ in range(100)]))
        print("  tree, back to back:", spread([d.timed(include_tree=True)[0] for _ in range(100)]))
        d.call("events.subscribe", topics=["world.changed"])
        changed, end = [], time.monotonic() + 15
        while time.monotonic() < end:                      # the price: the first read after a change
            if d.line(max(0.0, end - time.monotonic())) is not None:
                changed.append(d.timed(include_tree=True)[0])
        print("  first tree read after world.changed:", spread(changed))
        front = d.call("world.get_snapshot", include_tree=False)["frontmost"]["pid"]
        fresh, mine, theirs = [], 0.0, 0.0
        for _ in range(20):                                # every one of these walks: what one walk costs
            time.sleep(0.3)
            a, fa = cpu_s(d.p.pid), cpu_s(front)
            fresh.append(d.timed(include_tree=True, fresh=True)[0])
            time.sleep(0.02)
            mine, theirs = mine + cpu_s(d.p.pid) - a, theirs + cpu_s(front) - fa
        print("  fresh, 0.3 s apart:", spread(fresh))
        print(f"  CPU per walk: daemon {mine / 20 * 1000:.1f} ms, front app's main process {theirs / 20 * 1000:.1f} ms")
    finally:
        d.stop()


def report(name, binary):
    r = idle(binary)
    print(f"{name}: daemon {r['daemon']:.2f} CPU s/min, front app {r['front']:.2f} CPU s/min, "
          f"world.changed {r['changes']:.0f}/min, same app in front {r['same']}, load {os.getloadavg()[0]:.1f}", flush=True)


if __name__ == "__main__":
    args = sys.argv[1:]
    mode = args.pop(0) if args[0].startswith("--") else ""
    if mode == "--reads":
        for name, b in zip(("old", "new"), args):
            print(name)
            reads(b)
    elif mode == "--one":                                   # one run, when the machine is shared: NAME BINARY
        report(*args)
    else:
        for i in range(PAIRS):
            for name, b in list(zip(("old", "new"), args))[:: 1 if i % 2 == 0 else -1]:
                report(name, b)
