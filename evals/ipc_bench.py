"""What a request costs the daemon by its size: wall time, and the daemon's own CPU time, per system.ping with padding it ignores.
Private sockets, no microphone, nothing on screen, nothing performed. About a minute.
    cd orchestrator && uv run python ../evals/ipc_bench.py [--old path/to/another/voiceos-daemon]
With --old the two daemons run side by side and take turns, so that both see the same load."""
import argparse
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
NEW = os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon")

libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
timebase = (ctypes.c_uint32 * 2)()
libc.mach_timebase_info(timebase)


def cpu_ms(pid):
    buf = (ctypes.c_uint64 * 32)()
    libc.proc_pid_rusage(pid, 0, buf)
    return (buf[2] + buf[3]) * timebase[0] / timebase[1] / 1e6


class Daemon:
    def __init__(self, name, binary):
        self.name = name
        self.dir = tempfile.mkdtemp(prefix="vo-", dir="/tmp")
        self.path = os.path.join(self.dir, "d.sock")
        self.p = subprocess.Popen([binary], env={**os.environ, "VOICEOS_SOCKET": self.path, "VOICEOS_OFFLINE": "1"},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            if os.path.exists(self.path):
                break
            time.sleep(0.1)
        time.sleep(0.3)

    def stop(self):
        self.p.terminate()
        self.p.wait(5)
        shutil.rmtree(self.dir, ignore_errors=True)


def request(size):
    head = b'{"jsonrpc":"2.0","id":1,"method":"system.ping","params":{"pad":"'
    return head + b"a" * max(0, size - len(head) - 3) + b'"}}\n'


def send(s, f, data, piece, gap):
    if piece:
        for i in range(0, len(data), piece):
            s.sendall(data[i:i + piece])
            time.sleep(gap)
    else:
        s.sendall(data)
    assert b'"pong":true' in f.readline()


def client(path, data, reps, piece, gap, out):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(30)
    s.connect(path)
    f = s.makefile("rb")
    for _ in range(reps):
        t = time.perf_counter()
        send(s, f, data, piece, gap)
        out.append((time.perf_counter() - t) * 1000)
    f.close()
    s.close()


def measure(daemons, label, size, rounds, reps, clients=1, piece=0, gap=0.0):
    wall = {d.name: [] for d in daemons}
    cpu = {d.name: [] for d in daemons}
    data = request(size)
    for r in range(rounds):
        for d in daemons if r % 2 == 0 else daemons[::-1]:
            before = cpu_ms(d.p.pid)
            ts = [threading.Thread(target=client, args=(d.path, data, reps, piece, gap, wall[d.name])) for _ in range(clients)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            cpu[d.name].append((cpu_ms(d.p.pid) - before) / (reps * clients))
    for d in daemons:
        w, c = sorted(wall[d.name]), sorted(cpu[d.name])
        print(f"{label:22} {len(data):>7} B  {d.name:3}  wall median {w[len(w) // 2]:8.3f}  p95 {w[int(.95 * (len(w) - 1))]:8.3f} ms  "
              f"n {len(w):4}  |  daemon CPU median {c[len(c) // 2]:8.3f} ms (of {len(c)} rounds)", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", help="another daemon binary to take turns with")
    ap.add_argument("--new", default=NEW)
    a = ap.parse_args()
    daemons = []
    try:
        for name, binary in (("old", a.old), ("new", a.new)):
            if binary:
                daemons.append(Daemon(name, binary))
        print("load", os.getloadavg(), flush=True)
        for size in (1_000, 30_000, 115_000, 256_000, 900_000):
            measure(daemons, "one client", size, rounds=6, reps=10 if size < 500_000 else 4)
        for size in (115_000, 900_000):
            measure(daemons, "4 clients at once", size, rounds=4, reps=5, clients=4)
        measure(daemons, "slow writer 1 KB/0.2ms", 115_000, rounds=4, reps=3, piece=1024, gap=0.0002)
        measure(daemons, "slow writer 64 B/0.1ms", 30_000, rounds=4, reps=2, piece=64, gap=0.0001)
        burn = "import time\nend = time.time() + 60\nwhile time.time() < end: pass"
        busy = [subprocess.Popen([sys.executable, "-c", burn]) for _ in range(2 * os.cpu_count())]
        try:
            time.sleep(2)
            print("load", os.getloadavg(), f"with {len(busy)} busy loops", flush=True)
            for size in (115_000, 900_000):
                measure(daemons, "heavy load", size, rounds=4, reps=5)
        finally:
            for p in busy:
                p.kill()
                p.wait()
    finally:
        for d in daemons:
            d.stop()


if __name__ == "__main__":
    main()
