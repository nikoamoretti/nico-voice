import ctypes
import errno
import os
import shutil
import socket
import stat
import subprocess
import threading

import pytest

from voice_os.safety import apfs_rollback
from voice_os.safety.apfs_rollback import SnapshotManager, SnapshotTooLarge


def test_snapshot_and_undo_file_edit(workspace, tmp_path):
    f = os.path.join(workspace, "a.txt")
    open(f, "w").write("original")
    m = SnapshotManager(str(tmp_path / "snaps"))
    m.snapshot("task1", [f])
    open(f, "w").write("changed")
    tid, restored = m.undo_last()
    assert tid == "task1" and restored == [os.path.realpath(f)]
    assert open(f).read() == "original"


def test_undo_removes_files_created_after_snapshot(workspace, tmp_path):
    new = os.path.join(workspace, "shot.png")
    m = SnapshotManager(str(tmp_path / "snaps"))
    m.snapshot("t", [new])           # did not exist yet
    open(new, "w").write("pixels")
    m.undo_last()
    assert not os.path.exists(new)


def test_undo_directory_restores_deleted_and_drops_new(workspace, tmp_path):
    d = os.path.join(workspace, "proj")
    os.makedirs(d)
    open(os.path.join(d, "keep.txt"), "w").write("keep")
    m = SnapshotManager(str(tmp_path / "snaps"))
    m.snapshot("t", [d])
    os.remove(os.path.join(d, "keep.txt"))
    open(os.path.join(d, "junk.txt"), "w").write("junk")
    m.undo_last()
    assert os.listdir(d) == ["keep.txt"]


def test_undo_last_walks_back_through_stack_and_never_double_undoes(workspace, tmp_path):
    f = os.path.join(workspace, "s.txt")
    m = SnapshotManager(str(tmp_path / "snaps"))
    open(f, "w").write("v1")
    m.snapshot("a", [f]); open(f, "w").write("v2")
    m.snapshot("b", [f]); open(f, "w").write("v3")
    assert m.undo_last()[0] == "b" and open(f).read() == "v2"
    assert m.undo_last()[0] == "a" and open(f).read() == "v1"
    assert m.undo_last() is None


def test_undo_keeps_discarded_state_recoverable(workspace, tmp_path):
    f = os.path.join(workspace, "r.txt")
    open(f, "w").write("old")
    m = SnapshotManager(str(tmp_path / "snaps"))
    snap = m.snapshot("t", [f]); open(f, "w").write("precious new work")
    m.undo_last()
    kept = [os.path.join(snap.discarded_dir, x) for x in os.listdir(snap.discarded_dir)]
    assert any(open(k).read() == "precious new work" for k in kept)


def test_snapshot_uses_clonefile_not_full_copy(workspace, tmp_path):
    """APFS clones share blocks: the snapshot of a 64 MB file must be near-instant."""
    import time
    big = os.path.join(workspace, "big.bin")
    with open(big, "wb") as fh:
        fh.write(os.urandom(1024 * 1024) * 64)
    m = SnapshotManager(str(tmp_path / "snaps"), max_bytes=1 << 30)
    t = time.perf_counter(); m.snapshot("t", [big]); dt = time.perf_counter() - t
    assert dt < 0.5, f"snapshot took {dt:.2f}s; clonefile should be near-instant"


def test_size_cap_raises(workspace, tmp_path):
    f = os.path.join(workspace, "x.bin")
    open(f, "wb").write(b"0" * 5000)
    m = SnapshotManager(str(tmp_path / "snaps"), max_bytes=1000)
    with pytest.raises(SnapshotTooLarge):
        m.snapshot("t", [f])


def test_nested_paths_deduped(workspace, tmp_path):
    d = os.path.join(workspace, "dd"); os.makedirs(d)
    f = os.path.join(d, "f"); open(f, "w").write("1")
    m = SnapshotManager(str(tmp_path / "snaps"))
    s = m.snapshot("t", [f, d])
    assert len(s.entries) == 1


# -- one clonefile(2) for the tree, the same copy as `cp -cRp` or `cp` itself ---------------------------------------------
def _w(path, text="x"):
    with open(path, "w") as f:
        f.write(text)


def _tree(root):
    """A folder with what an everyday folder holds: nested and empty folders, modes, old times, links, an attribute."""
    os.makedirs(f"{root}/sub/deeper"), os.makedirs(f"{root}/empty")
    _w(f"{root}/a", "hello"), _w(f"{root}/sub/b", "b" * 10000), _w(f"{root}/sub/deeper/é ü 漢 🎉"), _w(f"{root}/run", "#!")
    os.chmod(f"{root}/a", 0o600), os.chmod(f"{root}/run", 0o755), os.chmod(f"{root}/empty", 0o500), os.chmod(f"{root}/sub", 0o750)
    os.link(f"{root}/a", f"{root}/hard")
    for name, to in (("in", "a"), ("out", "/etc/hosts"), ("dangling", "nowhere"), ("dirlink", "sub")):
        os.symlink(to, f"{root}/{name}")
    subprocess.run(["xattr", "-w", "user.k", "v", f"{root}/sub"], check=True)
    for i, name in enumerate(("a", "sub/deeper", "empty", "sub", "")):
        os.utime(f"{root}/{name}", ns=(10**18 + i, 10**18 + i))


def _picture(root):
    """Everything about every path that a restore would be judged on (birth and access times are cp's own noise)."""
    out = {}
    paths = [root] + [os.path.join(cur, n) for cur, ds, fs in os.walk(root) for n in ds + fs]
    for p in paths:
        st = os.lstat(p)
        extra = os.readlink(p) if stat.S_ISLNK(st.st_mode) else open(p, "rb").read() if stat.S_ISREG(st.st_mode) else None
        ls = subprocess.run(["ls", "-lde@O", p], capture_output=True, text=True, check=True).stdout.split("\n", 1)[1]
        attrs = subprocess.run(["xattr", "-lxs", p], capture_output=True, text=True, check=True).stdout
        out[os.path.relpath(p, root)] = (st.st_mode, st.st_uid, st.st_gid, st.st_mtime_ns, st.st_flags, st.st_nlink, extra, ls, attrs)
    return out


def _count_cp(monkeypatch):
    calls, run = [], subprocess.run

    def counting(args, *a, **k):
        if args[0] == "cp":
            calls.append(args)
        return run(args, *a, **k)

    monkeypatch.setattr(apfs_rollback.subprocess, "run", counting)
    return calls


def _reference(src, dest):
    subprocess.run(["cp", "-cRp", src, dest], check=True, capture_output=True)
    return _picture(dest)


def test_a_plain_folder_is_cloned_in_one_call_and_is_the_copy_cp_makes(tmp_path, monkeypatch):
    d = os.path.join(tmp_path, "proj")
    _tree(d)
    want = _reference(d, str(tmp_path / "by_cp"))
    calls = _count_cp(monkeypatch)
    m = SnapshotManager(str(tmp_path / "snaps"))
    s = m.snapshot("t", [d])
    assert _picture(s.entries[0].backup) == want
    shutil.rmtree(f"{d}/sub")
    m.undo_last()
    assert _picture(d) == want
    assert calls == []          # neither the snapshot nor the undo started cp


def _suid(d):
    os.chmod(f"{d}/run", 0o4755)


def _sgid_dir(d):
    # /tmp may inherit wheel. macOS silently strips setgid for a group we do not belong to.
    sub = f"{d}/sub"
    if os.stat(sub).st_gid not in {os.getegid(), *os.getgroups()}:
        os.chown(sub, -1, os.getegid())
    os.chmod(sub, 0o2775)
    assert os.stat(sub).st_mode & stat.S_ISGID


def _fifo(d):
    os.mkfifo(f"{d}/pipe")


def _socket(d):
    here = os.getcwd()
    os.chdir(d)                     # a socket path has to be short
    socket.socket(socket.AF_UNIX).bind("sock")
    os.chdir(here)


def _acl_file(d):
    subprocess.run(["chmod", "+a", "everyone deny delete", f"{d}/a"], check=True)


def _acl_dir(d):
    subprocess.run(["chmod", "+a", "everyone allow list,file_inherit,directory_inherit", f"{d}/sub"], check=True)


def _flag(d):
    os.chflags(f"{d}/sub", stat.UF_HIDDEN)


def _other_group(d):
    other = next(g for g in os.getgroups() if g != os.stat(d).st_gid)
    os.chown(f"{d}/sub/b", -1, other)


@pytest.mark.parametrize("odd", [_suid, _sgid_dir, _fifo, _socket, _acl_file, _acl_dir, _flag, _other_group])
def test_what_clonefile_would_copy_otherwise_is_left_to_cp(tmp_path, monkeypatch, odd):
    d = os.path.join(tmp_path, "p")
    _tree(d)
    odd(d)
    subprocess.run(["cp", "-cRp", d, str(tmp_path / "by_cp")], check=True, capture_output=True)
    calls = _count_cp(monkeypatch)
    s = SnapshotManager(str(tmp_path / "snaps")).snapshot("t", [d])
    assert len(calls) == 1
    want, got = sorted(os.listdir(tmp_path / "by_cp")), sorted(os.listdir(s.entries[0].backup))
    if odd is _acl_file:                                            # or pytest can never delete them
        subprocess.run(["chmod", "-N", f"{d}/a", str(tmp_path / "by_cp" / "a"), os.path.join(s.entries[0].backup, "a")], check=True)
    assert got == want                                              # e.g. no socket


def test_a_folder_that_hands_down_an_acl_is_not_cloned_into(tmp_path, monkeypatch):
    f = os.path.join(tmp_path, "f")
    _w(f)
    base = tmp_path / "snaps"
    base.mkdir()
    subprocess.run(["chmod", "+a", "everyone allow read,file_inherit,directory_inherit", str(base)], check=True)
    calls = _count_cp(monkeypatch)
    SnapshotManager(str(base)).snapshot("t", [f])
    assert len(calls) == 1


@pytest.mark.parametrize("err", [errno.EXDEV, errno.ENOTSUP, errno.EPERM, errno.ENOSPC, errno.EIO])
def test_when_clonefile_fails_its_leftovers_go_and_cp_copies(tmp_path, monkeypatch, err):
    d = os.path.join(tmp_path, "p")
    _tree(d)
    want = _reference(d, str(tmp_path / "by_cp"))

    def half_done(src, dst, flags):
        os.makedirs(dst + b"/half/way")
        os.chmod(dst + b"/half", 0o500)
        ctypes.set_errno(err)
        return -1

    monkeypatch.setattr(apfs_rollback, "_clonefile", half_done)
    s = SnapshotManager(str(tmp_path / "snaps")).snapshot("t", [d])
    assert _picture(s.entries[0].backup) == want


def test_a_folder_gone_while_it_was_cloned_means_cp(tmp_path, monkeypatch):
    d = os.path.join(tmp_path, "p")
    _tree(d)
    real = apfs_rollback._clonefile

    def meanwhile(src, dst, flags):
        shutil.rmtree(f"{d}/sub/deeper", ignore_errors=True)
        return real(src, dst, flags)

    monkeypatch.setattr(apfs_rollback, "_clonefile", meanwhile)
    calls = _count_cp(monkeypatch)
    s = SnapshotManager(str(tmp_path / "snaps")).snapshot("t", [d])
    assert len(calls) == 1 and not os.path.exists(f"{s.entries[0].backup}/sub/deeper")


def test_a_destination_that_exists_is_never_cloned_over_or_removed(tmp_path):
    src, dst = os.path.join(tmp_path, "src"), str(tmp_path / "theirs")
    _w(src, "new")
    _w(dst, "keep")
    assert apfs_rollback.clone(src, dst, []) is False
    assert open(dst).read() == "keep"


def test_an_unreadable_file_still_stops_the_snapshot(tmp_path):
    d = os.path.join(tmp_path, "p")
    _tree(d)
    os.chmod(f"{d}/run", 0)
    m = SnapshotManager(str(tmp_path / "snaps"))
    with pytest.raises(RuntimeError):
        m.snapshot("t", [d])
    assert m.list() == [] and not (tmp_path / "snaps" / "t").exists()


def test_old_snapshots_are_deleted_without_the_caller_waiting(tmp_path, monkeypatch):
    f = os.path.join(tmp_path, "f")
    _w(f)
    m = SnapshotManager(str(tmp_path / "snaps"), keep=2)
    hold, rmtree = threading.Event(), shutil.rmtree

    def slow(path, **k):
        assert hold.wait(10)
        rmtree(path, **k)

    monkeypatch.setattr(apfs_rollback.shutil, "rmtree", slow)
    for name in "abc":
        m.snapshot(name, [f])
    assert [s.snap_id for s in m.list()] == ["b", "c"] and not (tmp_path / "snaps" / "a").exists()
    hold.set()
    m.sweeper.join(10)
    assert sorted(os.listdir(tmp_path / "snaps")) == ["b", "c", "index.json"]


def test_a_snapshot_dropped_while_another_is_being_deleted_goes_too(tmp_path, monkeypatch):
    f = os.path.join(tmp_path, "f")
    _w(f)
    m = SnapshotManager(str(tmp_path / "snaps"), keep=1)
    busy, hold, rmtree, tried = threading.Event(), threading.Event(), shutil.rmtree, []

    def slow(path, **k):
        tried.append(os.path.basename(path))
        busy.set()
        assert hold.wait(10)
        if not tried[-1].startswith(".dropped-b-"):     # one that will not go: tried once, never in a circle
            rmtree(path, **k)

    monkeypatch.setattr(apfs_rollback.shutil, "rmtree", slow)
    m.snapshot("a", [f])
    m.snapshot("b", [f])
    assert busy.wait(10)
    for name in "cde":                                  # b, c and d expire while a is still being deleted
        m.snapshot(name, [f])
    sweeper = m.sweeper
    hold.set()
    sweeper.join(10)
    assert not sweeper.is_alive() and len(tried) == 4
    left = sorted(os.listdir(tmp_path / "snaps"))
    assert left[0].startswith(".dropped-b-") and left[1:] == ["e", "index.json"]


def test_another_volume_mounted_inside_is_never_cloned(tmp_path):
    """clonefile takes a mount point for an empty folder and says nothing: only the device number tells."""
    st = os.lstat(tmp_path)
    assert apfs_rollback._plain(str(tmp_path), st, st.st_dev, st.st_gid)
    assert not apfs_rollback._plain(str(tmp_path), st, st.st_dev + 1, st.st_gid)
