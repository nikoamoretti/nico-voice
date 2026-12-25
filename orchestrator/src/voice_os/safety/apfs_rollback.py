"""Instant APFS copy-on-write snapshots (clonefile) and "undo last".

A snapshot clones the paths a Tier-1 action may touch into ~/.voice-os/snapshots/<task_id>/<n>/ before the
action runs. Cloning is O(1) in extra disk until files diverge. Restoring moves the current state aside
(never deletes it) and clones the backup back, so even an undo is itself recoverable.

A tree is cloned with one clonefile(2) where that gives what `cp -cRp` gives, and by `cp -cRp` otherwise (`clone`).
"""
from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import stat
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


_libc = ctypes.CDLL(None, use_errno=True)
_clonefile = _libc.clonefile
_clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
_libc.acl_get_link_np.argtypes, _libc.acl_get_link_np.restype = [ctypes.c_char_p, ctypes.c_int], ctypes.c_void_p
_libc.acl_to_text.argtypes, _libc.acl_to_text.restype = [ctypes.c_void_p, ctypes.c_void_p], ctypes.c_void_p
_libc.acl_free.argtypes = [ctypes.c_void_p]
_CLONE_NOFOLLOW, _CLONE_ACL, _ACL_TYPE_EXTENDED = 0x0001, 0x0004, 0x100


def _acl(path: str) -> str | None:
    """The ACL as text, None when there is none; "?" when it could not be read."""
    acl = _libc.acl_get_link_np(os.fsencode(path), _ACL_TYPE_EXTENDED)
    if not acl:
        return None if ctypes.get_errno() == errno.ENOENT else "?"
    text = _libc.acl_to_text(acl, None)
    out = ctypes.string_at(text).decode("utf-8", "replace") if text else "?"
    if text:
        _libc.acl_free(text)
    _libc.acl_free(acl)
    return out


def _plain(path: str, st: os.stat_result, dev: int, gid: int) -> bool:
    """clonefile copies this the way `cp -p` does. Not: sockets and pipes, another volume mounted inside, another owner or
    group (a cloned folder takes its parent's), setuid/setgid (dropped), file flags, ACLs (a folder's own is lost)."""
    return (stat.S_IFMT(st.st_mode) in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK) and st.st_dev == dev
            and st.st_uid == os.geteuid() and st.st_gid == gid and not st.st_flags
            and not st.st_mode & (stat.S_ISUID | stat.S_ISGID) and _acl(path) is None)


def survey(path: str, cap: float, gid: int) -> tuple[int, list[tuple[str, int, int]] | None]:
    """Logical bytes under path (stops early once `cap` is exceeded; symlinks inside are not counted), and, when one
    clonefile(2) into a folder of group `gid` would copy it as cp does, the times of its folders. None: use cp."""
    try:
        top = os.lstat(path)
    except OSError:
        return 0, None
    plain = _plain(path, top, top.st_dev, gid)
    if not stat.S_ISDIR(top.st_mode):
        return top.st_size, [] if plain else None
    dirs = [("", top.st_atime_ns, top.st_mtime_ns)]
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                        plain = plain and _plain(e.path, st, top.st_dev, gid)
                        if stat.S_ISLNK(st.st_mode):
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            stack.append(e.path)
                            dirs.append((e.path[len(path):], st.st_atime_ns, st.st_mtime_ns))
                        else:
                            total += st.st_size
                    except OSError:
                        plain = False
                        continue
                    if total > cap:
                        return total, None
        except OSError:
            plain = False
    return total, dirs if plain else None


def _remove(path: str) -> None:
    """Take away a copy we made, read-only folders included; `cp` into what is left would nest the copy inside it."""
    if os.path.isdir(path) and not os.path.islink(path):
        for cur, _, _ in os.walk(path):
            try:
                os.chmod(cur, 0o700)
            except OSError:                             # e.g. a path too long to name: rmtree goes by descriptor
                pass
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.lexists(path):
        os.unlink(path)
    if os.path.lexists(path):
        raise RuntimeError(f"could not remove the partial copy {path}")


def clone(src: str, dst: str, dirs: list[tuple[str, int, int]] | None) -> bool:
    """One clonefile(2) for the whole tree, `dirs` from `survey`. False, with nothing made at `dst`, on any error or doubt."""
    if dirs is None or os.path.lexists(dst) or "_inherit" in (_acl(os.path.dirname(dst)) or ""):   # cp hands that ACL down
        return False
    if _clonefile(os.fsencode(src), os.fsencode(dst), _CLONE_NOFOLLOW | _CLONE_ACL) != 0:
        if ctypes.get_errno() != errno.EEXIST:          # EEXIST: what is there is someone else's
            _remove(dst)
        return False
    try:
        for rel, atime, mtime in dirs:                  # clonefile stamps folders "now"; cp -p keeps their times
            os.utime(dst + rel, ns=(atime, mtime), follow_symlinks=False)
    except OSError:                                     # a folder went away while it was cloned
        _remove(dst)
        return False
    return True


def _copy(src: str, dst: str, dirs: list[tuple[str, int, int]] | None) -> str:
    """Empty when copied, else what cp said."""
    if clone(src, dst, dirs):
        return ""
    # -c: clonefile(2) file by file. -R: recurse. -p keeps mode/times.
    r = subprocess.run(["cp", "-cRp", src, dst], capture_output=True, text=True)
    return "" if r.returncode == 0 else r.stderr.strip() or f"exit {r.returncode}"


class SnapshotManager:
    def __init__(self, base_dir: str, max_bytes: int = 512 * 1024 * 1024, keep: int = 50):
        self.base = Path(os.path.expanduser(base_dir))
        self.max_bytes = max_bytes
        self.keep = keep
        self._busy = threading.RLock()          # called from worker threads: one change to the index at a time
        self.sweeper: threading.Thread | None = None
        self._sweeping, self._swept = threading.Lock(), True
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
        plans, gid = {}, self.base.stat().st_gid
        for p in paths:
            if os.path.exists(p):
                size, plans[p] = survey(p, self.max_bytes, gid)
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
            error = _copy(p, str(backup), plans.get(p))
            if error:
                shutil.rmtree(root, ignore_errors=True)
                raise RuntimeError(f"cp -cR failed for {p}: {error}")
            snap.entries.append(Entry(p, str(backup), True, os.path.isdir(p) and not os.path.islink(p)))
        self._write(snap)
        ids = self._load_index() + [snap_id]
        self._drop(ids[:-self.keep])
        self._save_index(ids[-self.keep:])
        return snap

    def _drop(self, ids: list[str]) -> None:
        """Deleting a big old snapshot takes seconds: rename it away now and delete it behind the caller's back. What a
        quit leaves half deleted goes with the next one."""
        for old in ids:
            try:
                os.rename(self.base / old, self.base / f".dropped-{old}-{time.time_ns()}")
            except OSError:
                shutil.rmtree(self.base / old, ignore_errors=True)
        with self._sweeping:
            if any(self.base.glob(".dropped-*")) and not (self.sweeper and self.sweeper.is_alive() and not self._swept):
                self._swept = False
                self.sweeper = threading.Thread(target=self._sweep, daemon=True)
                self.sweeper.start()

    def _sweep(self) -> None:
        """Until none is left, those dropped meanwhile included. Each is tried once: one that will not go is not tried forever."""
        tried: set[Path] = set()
        while True:
            with self._sweeping:                # `_drop` renames first and asks after: it is seen here, or gets a new thread
                left = [d for d in self.base.glob(".dropped-*") if d not in tried]
                if not left:
                    self._swept = True
                    return
            for d in left:
                tried.add(d)
                shutil.rmtree(d, ignore_errors=True)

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
                gid = os.stat(os.path.dirname(e.src)).st_gid
                error = _copy(e.backup, e.src, survey(e.backup, float("inf"), gid)[1])
                if error:
                    raise RuntimeError(f"restore failed for {e.src}: {error}")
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
