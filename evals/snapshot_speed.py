"""The whole of snapshot() and undo(), before (the file at --before, read with git) and after, on made-up trees in a temp folder.
  cd orchestrator && uv run python ../evals/snapshot_speed.py            # a minute or two: 1, 10 and 10,000 files, 500 MB, old ones dropped
  cd orchestrator && uv run python ../evals/snapshot_speed.py --big      # several minutes: 50,000 files and 60 folders deep
Rounds alternate before and after. --load N keeps N processes busy meanwhile."""
import argparse
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

from voice_os.safety import apfs_rollback as after

MODULE = "orchestrator/src/voice_os/safety/apfs_rollback.py"


def old_module(rev: str) -> types.ModuleType:
    source = subprocess.run(["git", "show", f"{rev}:{MODULE}"], cwd=Path(__file__).parent.parent, check=True,
                            capture_output=True, text=True).stdout
    m = types.ModuleType("snapshot_before")
    sys.modules[m.__name__] = m
    exec(compile(source, m.__name__, "exec"), m.__dict__)
    return m


def build(root: str, files: int, size: int = 200, depth: int = 0) -> None:
    os.makedirs(root)
    block = os.urandom(size)
    for i in range(files):
        d = os.path.join(root, f"d{i // 1000}", f"e{i // 100}", *(["deep"] * depth))
        if i % 100 == 0:
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f"f{i}"), "wb") as f:
            f.write(block)


def timed(fn) -> float:
    t = time.perf_counter()
    fn()
    return (time.perf_counter() - t) * 1000


def line(case: str, what: str, times: dict[str, list[float]]) -> None:
    cells = []
    for name, xs in times.items():
        xs = sorted(xs)
        cells.append(f"{name} {statistics.median(xs):9.1f} / {xs[min(len(xs) - 1, int(len(xs) * 0.95))]:9.1f}")
    print(f"{case:26} {what:24} {'   '.join(cells)}   (median / p95 ms, n={len(next(iter(times.values())))})", flush=True)


def case(tmp: str, mods: dict, label: str, path: str, n: int) -> None:
    snap, undo = {k: [] for k in mods}, {k: [] for k in mods}
    for r in range(n):
        for name, mod in mods.items():
            m = mod.SnapshotManager(os.path.join(tmp, f"snaps-{name}"), max_bytes=1 << 30)
            snap[name].append(timed(lambda: m.snapshot(f"t{r}", [path])))
            undo[name].append(timed(m.undo_last))
            shutil.rmtree(m.base)
    line(label, "snapshot()", snap)
    line(label, "undo()", undo)


def dropping(tmp: str, mods: dict, label: str, path: str, n: int) -> None:
    """keep=1: every snapshot also has to delete the big one before it. The next action is the small one."""
    small = os.path.join(tmp, "small")
    Path(small).write_text("x")
    wait = {k: [] for k in mods}
    for r in range(n):
        for name, mod in mods.items():
            m = mod.SnapshotManager(os.path.join(tmp, f"drop-{name}"), keep=1)
            m.snapshot(f"big{r}", [path])
            wait[name].append(timed(lambda: m.snapshot(f"small{r}", [small])))
            if getattr(m, "sweeper", None):
                m.sweeper.join()
            shutil.rmtree(m.base)
    line(label, "1-file, drops the old", wait)


def together(tmp: str, mods: dict, path: str, n: int) -> None:
    both = {k: [] for k in mods}
    for r in range(n):
        for name, mod in mods.items():
            m = mod.SnapshotManager(os.path.join(tmp, f"two-{name}"))
            threads = [threading.Thread(target=m.snapshot, args=(f"t{r}-{i}", [path])) for i in range(2)]
            both[name].append(timed(lambda: [t.start() for t in threads] and [t.join() for t in threads]))
            shutil.rmtree(m.base)
    line("10,000 files, two at once", "both snapshot()", both)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", default="c2d4770")
    ap.add_argument("--big", action="store_true")
    ap.add_argument("--load", type=int, default=0)
    a = ap.parse_args()
    mods = {"before": old_module(a.before), "after": after}
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="snapshot-speed-"))
    busy = [subprocess.Popen([sys.executable, "-c", "while True: pass"]) for _ in range(a.load)]
    print(f"load average {os.getloadavg()[0]:.1f}, {a.load} busy processes added", flush=True)
    try:
        if a.big:
            build(f"{tmp}/big", 50_000)
            case(tmp, mods, "50,000 files", f"{tmp}/big", 2)
            dropping(tmp, mods, "50,000 files", f"{tmp}/big", 1)
            build(f"{tmp}/deep", 2_000, depth=60)
            case(tmp, mods, "2,000 files, 60 deep", f"{tmp}/deep", 3)
        else:
            Path(f"{tmp}/one").write_text("x" * 1000)
            case(tmp, mods, "1 file", f"{tmp}/one", 15)
            build(f"{tmp}/ten", 10)
            case(tmp, mods, "10 files", f"{tmp}/ten", 15)
            build(f"{tmp}/many", 10_000)
            case(tmp, mods, "10,000 files", f"{tmp}/many", 3)
            dropping(tmp, mods, "10,000 files", f"{tmp}/many", 2)
            together(tmp, mods, f"{tmp}/many", 2)
            build(f"{tmp}/heavy", 500, size=1_000_000)
            case(tmp, mods, "500 MB in 500 files", f"{tmp}/heavy", 5)
    finally:
        for p in busy:
            p.kill()
        print(f"load average at the end {os.getloadavg()[0]:.1f}", flush=True)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
