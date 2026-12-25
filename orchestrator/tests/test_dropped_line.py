"""A line that drops: what is said over a short gap reaches Gemini on the next one, a long gap drops all of it, and there are
moments when nothing is ever kept. Gemini is mocked (no network); the frozen real socket is in test_stalled_line.py."""
import asyncio
import base64

import pytest

from voice_os.live import session_manager as SM

from fakes import FakeDaemon
from live_fakes import DROP, FakeSession, go_away, resumption, server, tool_call
from skydive_rig import chunk, make_rig, spin


class Daemon(FakeDaemon):
    locked, said = False, ""

    async def call(self, method, timeout=10.0, **params):
        out = await super().call(method, timeout, **params)
        if method == "system.status":
            return {"screen_locked": self.locked}
        if method == "speech.transcribe_pcm":
            return {"text": self.said}
        return out


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    def make(**kw):
        kw.setdefault("daemon", Daemon())
        return make_rig(cfg, tmp_path, monkeypatch, **kw)
    return make


class Gap:
    """A live conversation whose line has just dropped. The redial is held until `back()`, and the clock is ours."""
    def __init__(self, r):
        self.r, self.m, self.gate = r, r.mgr, asyncio.Event()

        async def sleep(seconds):
            if seconds in (0.25, 0.5, 0.9, 1.0):        # the waits between redials
                await self.gate.wait()
            await asyncio.sleep(0)
        r.mgr._sleep = sleep

    async def drop(self, how=DROP, fail=1):
        self.r.conn.fail = fail                         # the first redial is immediate: refuse it, so that there is a gap
        self.r.conn.sessions[-1].push(how)
        await spin(100)
        assert self.m.session is None

    async def say(self, *fills, loud=False, step=0.04):
        for f in fills:
            self.r.clock.advance(step)
            self.m.on_mic_chunk(voice(f) if loud else chunk(f))
            await spin(5)

    async def back(self, after=0.0):
        self.r.clock.advance(after)
        self.gate.set()
        await spin(400)
        assert self.m.session is not None or not self.m.active

    def heard(self):
        """The first byte of every chunk any line was given, in order."""
        return [b.data[0] for s in self.r.conn.sessions for b in s.realtime("audio")]

    def late(self):
        return [b.data[0] for s in self.r.conn.sessions[1:] for b in s.realtime("audio")]


def voice(fill, n=640):
    """A chunk loud enough to be speech, told apart by its first byte."""
    return {"pcm_b64": base64.b64encode((bytes([fill, 40]) + bytes([fill, 216])) * (n // 2)).decode(), "rate": 16000}


async def gap(rig, **kw):
    r = rig(**kw)
    g = Gap(r)
    assert await r.mgr.start_session()
    await spin()
    r.conn.sessions[0].push(resumption("h1"))
    await spin()
    return g


# ---- what is kept ----------------------------------------------------------------------------------------------------
async def test_what_is_said_over_a_short_gap_is_heard_on_the_next_line_in_order(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(*range(1, 11))
    assert g.heard() == []
    await g.back()
    await g.say(11)
    assert g.late() == list(range(1, 12)) and g.m.stats.audio_resent >= 10 and g.m.stats.audio_dropped == 0
    assert "live_audio.stop" not in g.r.daemon.names()
    await g.m.stop_session()


async def test_a_long_gap_drops_all_of_it_never_the_end_of_it(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(*range(1, 6))
    await g.back(after=SM.GAP_KEEP_S)
    await g.say(99)
    assert g.late() == [99] and g.m.stats.audio_dropped >= 5
    assert g.r.daemon.huds[-1][0] == "Listening again"
    await g.m.stop_session()


async def test_after_a_long_gap_the_rest_of_a_sentence_under_way_is_dropped_too(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(1, 2, 3, loud=True)
    await g.say(4, step=SM.GAP_KEEP_S, loud=True)
    await g.back()
    await g.say(5, 6, 7, loud=True)                     # still the same sentence
    assert g.late() == []
    await g.say(8, step=1.0)                            # quiet: it is over
    await g.say(9, 10, loud=True)
    assert g.late() == [8, 9, 10]
    await g.m.stop_session()


async def test_a_noise_that_never_stops_does_not_keep_the_conversation_deaf(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(1, 2, 3, loud=True)
    await g.back(after=SM.GAP_KEEP_S)
    for i in range(int(SM.CUT_S / 0.3) + 2):
        await g.say(50, loud=True, step=0.3)
    assert g.late()
    await g.m.stop_session()


async def test_a_sentence_under_way_when_the_line_drops_is_sent_again_from_its_start(rig):
    g = await gap(rig)
    await g.say(1, 2, 3, 4, loud=True)                  # half of it reached the old line
    g.r.conn.sessions[0].push(server(input_text="delete the", status="IN_PROGRESS"))
    await spin()
    await g.drop(how=go_away())
    await g.say(5, 6, loud=True)
    await g.back()
    await g.say(7, loud=True)
    assert g.late() == [1, 2, 3, 4, 5, 6, 7]
    g.r.conn.sessions[1].push(server(input_text="delete the first email", status="IN_PROGRESS"))
    await spin()
    assert g.m.task.utterance == "delete the first email"       # not "delete thedelete the first email"
    await g.m.stop_session()


async def test_a_sentence_already_finished_is_not_sent_again(rig):
    g = await gap(rig)
    await g.say(1, 2, 3, loud=True)
    await g.say(*range(4, 40), step=0.04)               # quiet: Gemini has had it
    await g.drop()
    await g.say(100)
    await g.back()
    await g.say(101)
    assert not set(g.late()) & {1, 2, 3} and g.late()[-2:] == [100, 101]
    await g.m.stop_session()


async def test_a_sentence_too_long_to_send_again_is_not_sent_in_part(rig):
    g = await gap(rig)
    await g.say(*range(1, 80), loud=True)
    await g.drop()
    await g.say(100, 101, loud=True)
    await g.back()
    await g.say(102, loud=True)
    assert g.late() == []
    await g.m.stop_session()


# ---- never -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["kill", "halt", "takeover", "toggle", "goodbye", "locked"])
async def test_nothing_kept_is_ever_sent_after(rig, how):
    g = await gap(rig)
    m, r = g.m, g.r
    await g.drop()
    await g.say(1, 2, 3)
    if how == "kill":
        await r.orch.abort("kill switch")
    elif how == "halt":
        m.halt()
    elif how == "takeover":
        r.orch.on_user_takeover({"reason": "mouse-move"})
    elif how == "toggle":
        await m.toggle_session()
    elif how == "goodbye":
        await m.stop_session("goodbye")
    else:
        r.daemon.locked = True
    await g.say(4, 5)                                   # nor what follows, in this gap
    await g.back()
    assert g.late() == [] and g.heard() == []
    if m.active:
        await m.stop_session()


async def test_a_question_that_came_and_went_during_the_gap_leaves_nothing_to_send(rig):
    g = await gap(rig)
    c = g.r.orch.confirmer
    c.decider = None
    await g.drop()
    await g.say(1, 2)
    asked = asyncio.ensure_future(c.ask("rm -r x"))
    await spin()
    assert c.pending
    await g.say(3, 4)                                   # the answer, as heard when no recogniser is running
    c.on_return()
    await asked
    await g.say(5, 6)
    await g.back()
    assert g.late() == []
    await g.m.stop_session()


async def test_a_line_that_drops_with_a_question_up_keeps_nothing(rig):
    g = await gap(rig)
    c = g.r.orch.confirmer
    c.decider = None
    await g.say(1, 2, loud=True)
    asked = asyncio.ensure_future(c.ask("rm -r x"))
    await spin()
    await g.drop()
    c.on_return()
    await asked
    await g.say(3, 4)
    await g.back()
    assert g.late() == []
    await g.m.stop_session()


async def test_a_locked_screen_at_the_moment_of_resuming_sends_nothing(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(1, 2, 3)
    g.r.daemon.locked = True
    await g.back()
    await g.say(4)
    assert 1 not in g.late()
    await g.m.stop_session()


async def test_the_uplink_stops_resending_when_stopped_halfway(rig, monkeypatch):
    g = await gap(rig)
    await g.drop()
    await g.say(*range(1, 11))
    real = FakeSession.send_realtime_input

    async def halting(self, **kw):
        await real(self, **kw)
        if "audio" in kw and kw["audio"].data[0] == 3:
            g.m.halt()
    monkeypatch.setattr(FakeSession, "send_realtime_input", halting)
    await g.back()
    await g.say(11)
    assert g.late()[:3] == [1, 2, 3] and set(g.late()) <= {1, 2, 3, 11}
    await g.m.stop_session()


# ---- the Mac's own commands ------------------------------------------------------------------------------------------
async def test_a_quick_command_said_in_a_gap_runs_once(rig):
    g = await gap(rig)
    m, r = g.m, g.r
    r.daemon.said = "scroll down"
    await g.drop()
    await g.say(*[9] * 12, loud=True)
    await g.say(*[0] * 8)                               # quiet: the Mac reads it
    await spin(200)
    assert r.daemon.names().count("hid.scroll") == 1
    await g.back()
    s2 = r.conn.sessions[1]
    s2.push(server(input_text="scroll down", status="IN_PROGRESS"))
    s2.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g"))
    await spin(300)
    assert r.daemon.names().count("hid.scroll") == 1 and m.stats.quick_matched == 1
    await m.stop_session()


# ---- redialling ------------------------------------------------------------------------------------------------------
async def test_an_outage_of_many_tries_keeps_the_conversation(rig):
    r = rig()
    assert await r.mgr.start_session(); await spin()
    r.conn.sessions[0].push(resumption("h1")); await spin()
    r.conn.fail = 10
    r.conn.sessions[0].push(DROP); await spin(600)
    assert r.mgr.active and r.mgr.stats.reconnects == 1 and r.conn.configs[-1].session_resumption.handle == "h1"
    await r.mgr.stop_session()


async def test_it_gives_up_when_the_window_is_over(rig):
    r = rig()

    async def sleep(seconds):
        r.clock.advance(seconds)
        await asyncio.sleep(0)
    r.mgr._sleep = sleep
    assert await r.mgr.start_session(); await spin()
    t = r.clock()
    r.conn.fail = 999
    r.conn.sessions[0].push(DROP); await spin(1500)
    assert not r.mgr.active and 12 <= r.clock() - t <= r.mgr.s.reconnect_window_s + 2
    assert 10 <= len(r.conn.configs) - 1 <= 19 and r.mgr.stats.closes == ["connection_lost"]
    assert any(h[0] == "No connection: not hearing you" for h in r.daemon.huds)
    assert r.daemon.huds[-1][1] == "error"


class Refused(Exception):
    pass


@pytest.mark.parametrize("said,why", [("1011 None. Your prepayment credits are depleted.", "no_balance"),
                                      ("1007 None. API key not valid. Please pass a valid API key.", "bad_key"),
                                      ("1011 None. You exceeded your current quota", "no_quota")])
async def test_what_waiting_cannot_cure_ends_it_at_once(rig, said, why):
    r = rig()
    assert await r.mgr.start_session(); await spin()
    dial = r.mgr._connect
    tries = []

    async def refuse(handle=None):
        tries.append(handle)
        raise Refused(said)
    r.mgr._connect = refuse
    r.conn.sessions[0].push(DROP); await spin(300)
    assert len(tries) == 1 and not r.mgr.active and r.mgr.stats.closes == [why]
    assert r.daemon.huds[-1][1] == "error" and SM.ENDED[why] in str(r.daemon.huds[-1])
    r.mgr._connect = dial


async def test_the_server_refusing_the_handle_gets_one_try_without_it(rig):
    r = rig()
    assert await r.mgr.start_session(); await spin()
    r.conn.sessions[0].push(resumption("stale")); await spin()
    real = r.mgr._connect
    tries = []

    async def picky(handle=None):
        tries.append(handle)
        if handle:
            raise Refused("1008 session not found")
        return await real(handle)
    r.mgr._connect = picky
    r.conn.sessions[0].push(DROP); await spin(400)
    assert tries == ["stale", "stale", None] and r.mgr.active
    await r.mgr.stop_session()


async def test_stopping_in_the_middle_of_a_gap_dials_no_more(rig):
    g = await gap(rig)
    await g.drop(fail=999)
    n = len(g.r.conn.configs)
    await g.m.toggle_session()
    g.gate.set()
    await spin(400)
    assert len(g.r.conn.configs) == n and not g.m.active and g.r.daemon.names()[-1] != "live_audio.start"


async def test_the_quiet_limit_is_not_reset_by_a_reconnect(rig):
    g = await gap(rig)
    before = g.m._last_words
    await g.drop()
    await g.back(after=3.0)
    assert g.m._last_words == before
    await g.m.stop_session()


async def test_a_typed_request_in_a_gap_says_so(rig):
    g = await gap(rig)
    await g.drop()
    with pytest.raises(RuntimeError, match="reconnecting"):
        await g.m.text_turn("open notes")
    await g.m.stop_session()


async def test_a_sentence_partly_forgotten_is_not_sent_from_its_middle(rig):
    g = await gap(rig)
    await g.say(1, 2, 3, loud=True)
    g.r.orch.on_user_takeover({"reason": "mouse-move"})
    await spin()
    await g.say(4, 5, loud=True)                        # the same sentence, its start forgotten
    await g.drop()
    await g.say(6, loud=True)
    await g.back()
    await g.say(7, loud=True)
    assert g.late() == []
    await g.m.stop_session()


async def test_a_line_back_on_the_first_sound_of_a_sentence_does_not_send_the_rest_of_it(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(1)
    await g.say(2, step=SM.GAP_KEEP_S)                  # quiet, and by now too long
    await g.say(3, loud=True)                           # one loud chunk: not yet counted as speech
    await g.back()
    await g.say(4, 5, 6, loud=True)
    assert g.late() == []
    await g.m.stop_session()
