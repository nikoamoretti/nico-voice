"""Instant APFS copy-on-write snapshots (`cp -cR` = clonefile) and "undo last".

A snapshot clones the paths a Tier-1 action may touch into ~/.voice-os/snapshots/<task_id>/<n>/ before the
action runs. Cloning is O(1) in extra disk until files diverge. Restoring moves the current state aside
(never deletes it) and clones the backup back, so even an undo is itself recoverable.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


class SnapshotTooLarge(Exception):
    def __init__(self, path: str, size: int, cap: int):
        super().__init__(f"{path} is {size} bytes, above the {cap} byte snapshot cap")
        self.path, self.size, self.cap = path, size, cap


@dataclass
class Entry:
    src: str
    backup: str | None
    existed: bool
    is_dir: bool


@dataclass
class Snapshot:
    snap_id: str
    task_id: str
    created: float
    entries: list[Entry] = field(default_factory=list)
    undone: bool = False
    discarded_dir: str = ""


def tree_size(path: str, cap: int) -> int:
    """Logical bytes under path; stops early once `cap` is exceeded. Symlinks are not followed."""
    if os.path.islink(path) or os.path.isfile(path):
        try:
            return os.lstat(path).st_size
        except OSError:
            return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
                    if total > cap:
                        return total
        except OSError:
            continue
    return total


class SnapshotManager:
    def __init__(self, base_dir: str, max_bytes: int = 512 * 1024 * 1024, keep: int = 50):
        self.base = Path(os.path.expanduser(base_dir))
        self.max_bytes = max_bytes
        self.keep = keep
        self._busy = threading.RLock()          # called from worker threads: one change to the index at a time
        self.base.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.base, 0o700)

    # -- index ------------------------------------------------------------------------------------
    @property
    def _index(self) -> Path:
        return self.base / "index.json"

    def _load_index(self) -> list[str]:
        try:
            return json.loads(self._index.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return []

    def _save_index(self, ids: list[str]) -> None:
        tmp = self._index.with_suffix(".tmp")
        tmp.write_text(json.dumps(ids))
        os.replace(tmp, self._index)

    def _manifest(self, snap_id: str) -> Path:
        return self.base / snap_id / "manifest.json"

    def _write(self, s: Snapshot) -> None:
        self._manifest(s.snap_id).write_text(json.dumps(asdict(s)))

    def load(self, snap_id: str) -> Snapshot:
        d = json.loads(self._manifest(snap_id).read_text())
        d["entries"] = [Entry(**e) for e in d["entries"]]
        return Snapshot(**d)

    # -- operations -------------------------------------------------------------------------------
    @staticmethod
    def _dedupe(paths: list[str]) -> list[str]:
        real = sorted({os.path.realpath(os.path.expanduser(p)) for p in paths}, key=len)
        out: list[str] = []
        for p in real:
            if not any(p == o or p.startswith(o.rstrip("/") + "/") for o in out):
                out.append(p)
        return out

    def snapshot(self, task_id: str, paths: list[str]) -> Snapshot:
        with self._busy:
            return self._snapshot(task_id, paths)

    def _snapshot(self, task_id: str, paths: list[str]) -> Snapshot:
        paths = self._dedupe(paths)
        for p in paths:
            if os.path.exists(p):
                size = tree_size(p, self.max_bytes)
                if size > self.max_bytes:
                    raise SnapshotTooLarge(p, size, self.max_bytes)
        snap_id, n = task_id, 1
        while (self.base / snap_id).exists():
            n += 1
            snap_id = f"{task_id}.{n}"
        root = self.base / snap_id
        root.mkdir(mode=0o700)
        snap = Snapshot(snap_id, task_id, time.time(), discarded_dir=str(root / "discarded"))
        for i, p in enumerate(paths):
            if not os.path.lexists(p):
                snap.entries.append(Entry(p, None, False, False))
                continue
            dest = root / str(i)
            dest.mkdir()
            backup = dest / "payload"
            # -c: clonefile(2) on APFS (instant, copy-on-write). -R: recurse. -p keeps mode/times.
            r = subprocess.run(["cp", "-cRp", p, str(backup)], capture_output=True, text=True)
            if r.returncode != 0:
                shutil.rmtree(root, ignore_errors=True)
                raise RuntimeError(f"cp -cR failed for {p}: {r.stderr.strip()}")
            snap.entries.append(Entry(p, str(backup), True, os.path.isdir(p) and not os.path.islink(p)))
        self._write(snap)
        ids = self._load_index() + [snap_id]
        for old in ids[:-self.keep]:
            shutil.rmtree(self.base / old, ignore_errors=True)
        self._save_index(ids[-self.keep:])
        return snap

    def undo(self, snap_id: str) -> list[str]:
        with self._busy:
            return self._undo(snap_id)

    def _undo(self, snap_id: str) -> list[str]:
        snap = self.load(snap_id)
        if snap.undone:
            return []
        disc = Path(snap.discarded_dir)
        disc.mkdir(parents=True, exist_ok=True)
        restored: list[str] = []
        for i, e in reversed(list(enumerate(snap.entries))):
            cur_exists = os.path.lexists(e.src)
            if cur_exists:
                shutil.move(e.src, str(disc / f"{i}-{os.path.basename(e.src)}"))
            if e.existed and e.backup:
                os.makedirs(os.path.dirname(e.src), exist_ok=True)
                r = subprocess.run(["cp", "-cRp", e.backup, e.src], capture_output=True, text=True)
                if r.returncode != 0:
                    raise RuntimeError(f"restore failed for {e.src}: {r.stderr.strip()}")
            restored.append(e.src)
        snap.undone = True
        self._write(snap)
        return restored

    def undo_last(self) -> tuple[str, list[str]] | None:
        with self._busy:
            for snap_id in reversed(self._load_index()):
                try:
                    snap = self.load(snap_id)
                except FileNotFoundError:
                    continue
                if not snap.undone:
                    return snap_id, self.undo(snap_id)
        return None

    def list(self) -> list[Snapshot]:
        out = []
        for sid in self._load_index():
            try:
                out.append(self.load(sid))
            except FileNotFoundError:
                pass
        return out
