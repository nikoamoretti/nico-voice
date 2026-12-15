import os

import pytest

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
