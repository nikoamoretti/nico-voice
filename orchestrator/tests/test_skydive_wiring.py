"""The voice loop hands the toggle and the microphone to the conversation, and keeps its own ears out of it."""
import asyncio

import pytest

from voice_os.main import run_local_voice

from fakes import FakeDaemon
from live_fakes import server, tool_call
from skydive_rig import chunk, make_rig, spin


class LoopDaemon(FakeDaemon):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.handlers, self.topics = {}, []

    def on(self, topic, handler): self.handlers[topic] = handler
    async def subscribe(self, topics): self.topics += topics
    def emit(self, topic, params=None): return self.handlers[topic](params or {})


@pytest.fixture()
def loop(cfg, tmp_path, monkeypatch):
    async def start():
        r = make_rig(cfg, tmp_path, monkeypatch, daemon=LoopDaemon())
        r.orch.drivers.lsp.warm = lambda *_: None
        submitted = []
        r.orch.submit = lambda text, source="voice": submitted.append(text)
        r.task = asyncio.ensure_future(run_local_voice(r.orch, cfg))
        await spin()
        r.submitted = submitted
        return r
    return start


async def test_the_loop_listens_for_the_toggle_and_turns_hold_to_talk_off(loop):
    r = await loop()
    assert {"session.toggle", "live_audio.mic_chunk"} <= set(r.daemon.topics)
    assert not [t for t in r.daemon.topics if t.startswith("audio.ptt")]
    cfgd = [p for m, p in r.daemon.calls if m == "speech.configure"][0]
    assert cfgd["hold_to_talk"] is False and cfgd["toggle"] == "both" and cfgd["toggle_key"] == "right_option"
    r.task.cancel()


async def test_toggle_and_microphone_reach_the_conversation(loop):
    r = await loop()
    r.daemon.emit("session.toggle", {"source": "hotkey"}); await spin()
    assert r.mgr.active
    r.daemon.emit("live_audio.mic_chunk", chunk()); await spin()
    assert r.conn.sessions[0].realtime("audio")
    r.daemon.emit("session.toggle", {"source": "hotkey"}); await spin()
    assert not r.mgr.active
    r.task.cancel()


async def test_nothing_heard_locally_runs_while_a_conversation_is_on(loop):
    r = await loop()
    r.daemon.emit("speech.transcript", {"text": "open Safari"})
    assert r.submitted == ["open Safari"]
    r.daemon.emit("session.toggle"); await spin()
    r.daemon.emit("speech.transcript", {"text": "open Safari"})
    assert r.submitted == ["open Safari"]                              # Gemini has that sentence already
    r.task.cancel()
    await r.mgr.stop_session()


async def test_a_spoken_confirm_is_still_heard_on_this_mac(loop):
    r = await loop()
    r.orch.confirmer.decider = None
    r.daemon.emit("session.toggle"); await spin()
    answer = asyncio.ensure_future(r.orch.confirmer.ask("delete the file")); await spin()
    r.daemon.emit("speech.transcript", {"text": "confirm"})
    assert await asyncio.wait_for(answer, 1) is True and r.submitted == []
    r.task.cancel()
    await r.mgr.stop_session()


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
