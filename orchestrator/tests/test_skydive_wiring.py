"""Which loop runs, and what each one listens to. Skydive: nothing until the toggle, then only the conversation. Local-only:
the on-device recogniser and no model."""
import asyncio
import os

import pytest

from voice_os import main as M
from voice_os.main import run_local_voice, run_skydive, voice_mode

from fakes import FakeDaemon, frame_meta
from live_fakes import server, tool_call
from skydive_rig import chunk, make_rig, spin


class LoopDaemon(FakeDaemon):
    def __init__(self, broken=(), **kw):
        super().__init__(**kw)
        self.handlers, self.topics, self.broken = {}, [], set(broken)

    def on(self, topic, handler): self.handlers[topic] = handler
    async def subscribe(self, topics): self.topics += topics
    def emit(self, topic, params=None): return self.handlers[topic](params or {})

    async def call(self, method, timeout=10.0, **params):
        r = await super().call(method, timeout=timeout, **params)
        if method in self.broken:
            raise RuntimeError(f"{method} failed")
        return r


@pytest.fixture()
def loop(cfg, tmp_path, monkeypatch):
    async def start(run=run_skydive, daemon=None, **kw):
        r = make_rig(cfg, tmp_path, monkeypatch, daemon=daemon or LoopDaemon())
        r.orch.drivers.lsp.warm = lambda *_: None
        submitted, noted = [], []
        r.orch.submit = lambda text, source="voice": submitted.append(text)
        r.orch.note = lambda source, heard, res=None, why="": noted.append(heard)
        r.task = asyncio.ensure_future(run(r.orch, cfg, **kw))
        await spin()
        r.submitted, r.noted = submitted, noted
        return r
    return start


def of(r, method):
    return [p for m, p in r.daemon.calls if m == method]


async def test_idle_skydive_opens_no_microphone_and_waits_for_the_toggle(loop):
    r = await loop()
    assert {"session.toggle", "live_audio.mic_chunk", "user.takeover", "confirm.return", "system.aborted", "system.resumed",
            "world.changed"} <= set(r.daemon.topics)
    assert [p["mic"] for p in of(r, "speech.start")] == [False]                    # models ready, microphone closed
    assert not {"audio.start", "live_audio.start"} & set(r.daemon.names()) and not r.mgr.active and r.conn.sessions == []
    cfgd = of(r, "speech.configure")[0]
    assert cfgd["hold_to_talk"] is False and cfgd["toggle"] == "both" and cfgd["toggle_key"] == "right_option"
    assert not r.mgr.model_hears_answers
    r.task.cancel()


async def test_autostart_goes_straight_into_a_conversation(loop):
    r = await loop(autostart=True)
    await spin(150)
    assert r.mgr.active and "live_audio.start" in r.daemon.names()
    r.task.cancel()
    await r.mgr.stop_session()


async def test_toggling_twice_starts_a_conversation_and_lets_the_microphone_go(loop):
    r = await loop()
    r.daemon.emit("session.toggle", {"source": "hotkey"}); await spin()
    assert r.mgr.active
    r.daemon.emit("live_audio.mic_chunk", chunk()); await spin()
    assert r.conn.sessions[0].realtime("audio")
    r.daemon.emit("session.toggle", {"source": "hotkey"}); await spin(150)
    assert not r.mgr.active and r.daemon.names().count("live_audio.stop") == 1 and r.conn.sessions[0].closed
    assert r.daemon.huds[-1][0] == "Skydive paused"
    r.task.cancel()


async def test_nothing_the_recogniser_on_this_mac_hears_is_acted_on_or_logged(loop):
    r = await loop()
    r.daemon.emit("speech.transcript", {"text": "open Safari"})
    r.daemon.emit("session.toggle"); await spin()
    r.daemon.emit("speech.transcript", {"text": "open Safari"}); await spin()
    assert r.submitted == [] and r.noted == [] and "app.open" not in r.daemon.names()
    r.task.cancel()
    await r.mgr.stop_session()


async def test_a_spoken_confirm_is_heard_on_this_mac(loop):
    r = await loop()
    r.orch.confirmer.decider = None
    r.daemon.emit("session.toggle"); await spin()
    answer = asyncio.ensure_future(r.orch.confirmer.ask("delete the file")); await spin()
    r.daemon.emit("speech.transcript", {"text": "did you see that"})
    assert r.orch.confirmer.pending
    r.daemon.emit("speech.transcript", {"text": "Confirm."})
    assert await asyncio.wait_for(answer, 1) is True
    r.task.cancel()
    await r.mgr.stop_session()


async def test_if_the_recogniser_will_not_load_the_conversation_hears_the_answer(loop, capsys):
    r = await loop(daemon=LoopDaemon(broken=["speech.start"]))
    assert r.mgr.model_hears_answers and "session.toggle" in r.daemon.topics
    assert "press Return" in capsys.readouterr().out
    r.task.cancel()


async def test_after_the_kill_switch_the_toggle_starts_a_working_conversation(loop):
    r = await loop()
    r.daemon.emit("session.toggle"); await spin()
    r.daemon.emit("system.aborted", {"reason": "hotkey"}); await spin(150)
    assert not r.mgr.active and r.orch.paused
    r.daemon.emit("system.resumed"); r.daemon.emit("session.toggle"); await spin()
    s = r.conn.sessions[-1]
    s.push(server(input_text="open notes", status="IN_PROGRESS"))
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="a")); await spin(200)
    assert s.responses()[0].response["ok"] and "app.open" in r.daemon.names()
    r.task.cancel()
    await r.mgr.stop_session()


async def test_local_only_listens_on_device_and_has_no_toggle(loop):
    r = await loop(run=run_local_voice)
    assert [p["mic"] for p in of(r, "speech.start")] == [True]
    assert not {"session.toggle", "live_audio.mic_chunk"} & set(r.daemon.topics)
    r.daemon.emit("speech.transcript", {"text": "open Safari"})
    assert r.submitted == ["open Safari"] and r.conn.sessions == []
    r.task.cancel()


@pytest.mark.parametrize("local,flags,available,mode", [
    (False, {}, True, "skydive"),
    (True, {}, True, "local"),
    (False, {"enable_live_tier": False}, True, "local"),
    (False, {"offline_only": True}, False, "local"),
    (False, {}, False, "unavailable"),                      # no key: say so, never fall back to an always-open microphone
])
def test_which_loop_runs(cfg, monkeypatch, local, flags, available, mode):
    monkeypatch.delenv("VOICEOS_OFFLINE", raising=False)
    monkeypatch.setattr(type(cfg), "flags", property(lambda self: {"enable_live_tier": True, **flags}))
    assert voice_mode(cfg, local, available) == mode


# -- the health check ----------------------------------------------------------------------------------
class CheckDaemon(FakeDaemon):
    async def call(self, method, timeout=10.0, **params):
        r = await super().call(method, timeout=timeout, **params)
        if method == "system.status":
            return {"rss_mb": 50.0, "ax_trusted": True, "kill_switch_installed": True, "ptt_installed": True,
                    "screen_recording": True, "display_awake": True, "live_audio": False}
        if method == "speech.start":
            return {"status": {"loaded": True, "encoder_compute": "ane", "vocab_terms": 3}}
        if method == "speech.transcribe_file":
            return {"text": "Confirm.", "asr_ms": 10.0, "rtfx": 50.0}
        if method == "live_audio.start":
            return {"ok": True, "aec": True}
        if method == "screen.capture_frame":
            return {**frame_meta("a"), "total_ms": 30.0, "bytes": 2048, "cursor": {"x": 1, "y": 1}}
        return r

    async def close(self): pass


@pytest.mark.parametrize("key,code", [("test-not-real", 0), ("", 1)])
async def test_the_check_tries_the_microphone_and_closes_it_again(cfg, tmp_path, monkeypatch, capsys, key, code):
    daemon = CheckDaemon()

    async def connect(_cfg):
        return daemon
    monkeypatch.setattr(M, "connect_daemon", connect)
    monkeypatch.setattr(M.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(M, "CHECK_DIR", str(tmp_path))
    for name in ("GEMINI_LIVE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "VOICEOS_LOCAL_ONLY", "VOICEOS_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    if key:
        monkeypatch.setenv("GEMINI_API_KEY", key)
    assert await M.run_check(cfg) == code
    names = daemon.names()
    assert names.index("live_audio.start") < names.index("live_audio.stop")
    assert [p["mic"] for m, p in daemon.calls if m == "speech.start"] == [False]
    assert [p["shows_cursor"] for m, p in daemon.calls if m == "screen.capture_frame"] == [True]
    out = capsys.readouterr().out
    assert "double-tap Right Option" in out and "⌃⌥⌘K" in out and "test-not-real" not in out


async def test_offline_it_does_not_offer_a_conversation_it_cannot_have(cfg, tmp_path):
    orch = M.build(cfg, FakeDaemon(), use_llama=False, traces_path=str(tmp_path / "t.db"), snapshot_dir=str(tmp_path / "s"), supervised=True)
    orch.tier2 = orch.tier3 = None
    r = await orch.handle("make it quieter", "handsfree")
    assert not r.ok and r.message == "I don't know that one."
