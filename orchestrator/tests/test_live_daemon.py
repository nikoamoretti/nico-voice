"""Against the real, signed macos-daemon with the on-device ASR loaded: socket mode, snapshot latency, no microphone, memory totals.
Skipped when the daemon is not built. Never touches the microphone and never clicks or types into a real app."""
import asyncio
import glob
import os
import shutil
import stat
import subprocess
import tempfile
import time

import pytest

from voice_os.ipc_client import DaemonClient

pytestmark = pytest.mark.live
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _bin():
    hits = glob.glob(os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon"))
    return hits[0] if hits else None


def rss_mb(pid):
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return int(out) / 1024 if out else 0.0


def llama_pids():
    return [int(p) for p in subprocess.run(["lsof", "-nP", "-t", "-iTCP:8089", "-sTCP:LISTEN"], capture_output=True, text=True).stdout.split()]


@pytest.fixture()
async def daemon():
    binp = _bin()
    if not binp:
        pytest.skip("daemon not built")
    d = tempfile.mkdtemp(prefix="vo-", dir="/tmp")
    path = os.path.join(d, "d.sock")
    p = subprocess.Popen([binp], env={**os.environ, "VOICEOS_SOCKET": path, "VOICEOS_OFFLINE": "1"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(80):
        if os.path.exists(path):
            await asyncio.sleep(0.2)
            break
        await asyncio.sleep(0.1)
    c = DaemonClient(path)
    await c.connect()
    yield p, path, c
    try:
        await c.call("system.shutdown")
    except Exception:  # noqa: BLE001
        pass
    await c.close()
    p.terminate()
    p.wait(5)
    shutil.rmtree(d, ignore_errors=True)


async def test_socket_is_0600_and_snapshot_p95_under_10ms_with_asr_loaded(daemon):
    p, path, c = daemon
    st = await c.call("speech.start", model="v3", offline=True, mic=False, timeout=180)       # models on the Neural Engine, no microphone
    assert st["status"]["loaded"] and st["status"]["mic"] is False
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_ISSOCK(os.stat(path).st_mode)
    for _ in range(100):
        await c.call("world.get_snapshot")
    lat = []
    for _ in range(400):
        t = time.perf_counter()
        await c.call("world.get_snapshot")
        lat.append((time.perf_counter() - t) * 1000)
    lat.sort()
    assert lat[int(len(lat) * 0.95)] <= 10.0, f"p95={lat[int(len(lat) * 0.95)]:.2f} ms"
    lsof = subprocess.run(["lsof", "-nP", "-a", "-p", str(p.pid), "-i"], capture_output=True, text=True).stdout
    assert "TCP" not in lsof and "UDP" not in lsof                                            # no network listener of any kind


async def test_rss_totals_stay_inside_the_budget(daemon, cfg):
    p, path, c = daemon
    await c.call("speech.start", model="v3", offline=True, mic=False, timeout=180)
    wav = os.path.expanduser(f"~/.voice-os/workspace/pytest-rss-{os.getpid()}.wav")
    os.makedirs(os.path.dirname(wav), exist_ok=True)
    subprocess.run(["say", "-v", "Samantha", "--file-format=WAVE", "--data-format=LEI16@22050", "-o", wav, "open Chrome"], check=True, capture_output=True)
    try:
        r = await c.call("speech.transcribe_file", path=wav, timeout=60)
    finally:
        os.unlink(wav)
    assert "chrome" in r["text"].lower()
    daemon_mb = rss_mb(p.pid)
    llama_mb = sum(rss_mb(x) for x in llama_pids())                                          # 0 when the router isn't running
    orch_mb = rss_mb(os.getpid())                                                            # pytest process stands in (it is heavier)
    budget = cfg.models["memory_budget_mb"]
    assert daemon_mb <= budget["macos_daemon"], f"daemon {daemon_mb:.0f} MB"
    assert daemon_mb + llama_mb + orch_mb <= budget["total_active"], f"total {daemon_mb + llama_mb + orch_mb:.0f} MB"
    assert llama_mb <= budget["tier1"]


async def test_hid_guardrails_refuse_bad_input_without_acting(daemon):
    from voice_os.ipc_client import IPCError
    p, path, c = daemon
    for method, params in [("hid.hotkey", {"keys": "cmd+nonsensekey"}), ("hid.type", {"text": "x" * 5000}), ("hid.click", {})]:
        with pytest.raises(IPCError):
            await c.call(method, **params)


async def test_requests_are_started_and_answered_in_the_order_they_were_sent(daemon):
    """A HUD line sent before a question must never be drawn after it: that would disarm the answer."""
    _, _, c = daemon
    for _ in range(20):
        done = []
        calls = [asyncio.ensure_future(c.call("system.ping")) for _ in range(50)]
        for i, t in enumerate(calls):
            t.add_done_callback(lambda _t, i=i: done.append(i))
        await asyncio.gather(*calls)
        await asyncio.sleep(0)
        assert done == sorted(done)


async def test_switching_the_reply_mode_leaves_a_question_on_screen(daemon):
    _, _, c = daemon
    await c.hud("Confirm: a test", "", "confirm")
    await c.call("session.set_reply_mode", mode="text")
    st = await c.call("system.status")
    assert st["hud_badge"] == "CONFIRM" and st["hud_visible"]
    await c.hud("", "", "info", auto_hide_s=0.1)


async def test_a_nonsense_key_code_is_refused_not_fatal(daemon):
    p, _, c = daemon
    for code in (-1, 70000):
        with pytest.raises(Exception):  # noqa: B017  refused here, or earlier by a check on the front app
            await c.call("ax.perform", op="foreground", action="key", keycode=code)
    assert (await c.call("system.ping"))["pong"] and p.poll() is None


async def test_the_status_is_only_what_was_asked_for(daemon):
    _, _, c = daemon
    full = await c.call("system.status")
    assert {"mic", "screen_recording", "screen_locked", "speech_running", "reply_mode"} <= set(full) and len(full) > 20
    one = await c.call("system.status", only=["screen_locked"])
    assert one == {"screen_locked": full["screen_locked"]}                   # nothing else was worked out, or sent
    some = await c.call("system.status", only=["speech_running", "paused", "no_such_field"])
    assert set(some) == {"speech_running", "paused"}                          # a name it does not know is left out
    assert set(await c.call("system.status", only="screen_locked")) == set(full)     # not a list: as if not given


async def test_a_picture_is_new_or_not_for_the_one_who_asks(daemon):
    _, _, c = daemon
    st = await c.call("system.status")
    if not (st["screen_recording"] and st["display_awake"]):
        pytest.skip("needs Screen Recording and an awake display")
    seen = await c.call("screen.capture_frame", max_width=640, timeout=15)
    again = await c.call("screen.capture_frame", max_width=640, only_if_changed=True, since_hash="something older", timeout=15)
    assert again["changed"] and again["jpeg_b64"]           # though the daemon itself has just captured the same screen
    assert seen["frame_hash"] and again["frame_hash"]


async def test_a_still_screen_is_still_at_the_size_the_conversation_uses(daemon):
    """Scaled captures of one still screen differ by a few levels, so at 1440 "nothing changed" never once came true."""
    _, _, c = daemon
    st = await c.call("system.status")
    if not (st["screen_recording"] and st["display_awake"]):
        pytest.skip("needs Screen Recording and an awake display")
    unchanged = 0
    for _ in range(40):
        a = await c.call("screen.capture_frame", max_width=1440, timeout=15)
        b = await c.call("screen.capture_frame", max_width=1440, only_if_changed=True, since_hash=a["frame_hash"], timeout=15)
        assert b["changed"] == (b["frame_hash"] != a["frame_hash"]) == ("jpeg_b64" in b)
        unchanged += not b["changed"]
    assert unchanged, "40 pairs of pictures taken back to back, and not one counted as the same screen"
