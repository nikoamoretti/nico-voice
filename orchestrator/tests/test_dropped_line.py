"""A line that drops: what is said over a short gap reaches Gemini on the next one, a long gap drops all of it, and there are
moments when nothing is ever kept. Gemini is mocked (no network); the frozen real socket is in test_stalled_line.py."""
import asyncio
import base64

import pytest

from voice_os.live import session_manager as SM

import virtual_time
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


# ---- long outages, on a clock that jumps -----------------------------------------------------------------------------
async def outage(rig, seconds, mode):
    """A line down for `seconds`: dials fail at once ("fail"), or their packets vanish ("vanish") and macOS sends them again
    after 1, 2, 3, 4, 5 and 7 s. Returns (seconds until back or None, the rig, when it dropped)."""
    loop = asyncio.get_running_loop()
    r = rig()
    m = r.mgr
    m.clock = m.router.clock = loop.time
    m._sleep = m.router.sleep = asyncio.sleep
    shown: list[tuple[float, str]] = []
    hud = r.daemon.hud

    async def timed(title, *a, **k):
        shown.append((loop.time(), title))
        await hud(title, *a, **k)
    r.daemon.hud = timed
    r.shown = shown
    assert await m.start_session()
    await asyncio.sleep(10)                             # not a line that dies at once
    dial, dropped = m._connect, loop.time()

    async def connect(resume=None):
        start = loop.time()
        if start < dropped + seconds:
            if mode == "fail":
                raise ConnectionError("unreachable")
            again = next((x for x in (1, 2, 3, 4, 5, 7) if start + x >= dropped + seconds - 1e-6), None)
            await asyncio.sleep(10 if again is None else again)
            if again is None:
                raise TimeoutError
        await asyncio.sleep(0.45)
        return await dial(resume)
    m._connect = connect
    r.conn.sessions[0].push(DROP)
    back = None
    while m.active and back is None:
        await asyncio.sleep(0.01)
        back = loop.time() - dropped if m.stats.reconnects else None
    await m.stop_session()
    return back, r, dropped


def before(seconds):
    """When the three tries of 10 s each that came before this were back (they survived up to 28.6 s of vanishing packets)."""
    for start in (0.25, 10.75, 21.65):
        again = next((x for x in (1, 2, 3, 4, 5, 7) if start + x >= seconds), None)
        if start >= seconds:
            return start + 0.45
        if again is not None:
            return start + again + 0.45
    return None


@pytest.mark.parametrize("seconds", [1, 5, 9.5, 14, 17, 20, 24, 28, 28.5])
def test_no_outage_of_vanishing_packets_ends_worse_than_with_three_long_tries(rig, seconds):
    back, _, _ = virtual_time.run(outage(rig, seconds, "vanish"))
    assert back is not None and back <= before(seconds) + 1.0


@pytest.mark.parametrize("mode", ["fail", "vanish"])
def test_the_notice_stays_on_screen_for_the_whole_gap_and_is_heard_once(rig, mode):
    back, r, dropped = virtual_time.run(outage(rig, 25, mode))
    assert back is not None
    told = [t - dropped for t, title in r.shown if title == "No connection: not hearing you"]
    assert told[0] <= SM.GAP_KEEP_S + 0.1 and back - told[-1] <= 4.8
    assert max(b - a for a, b in zip(told, told[1:])) <= 4.8    # the HUD keeps an error for 4.8 s at this length
    assert r.daemon.earcons.count("error") == 1


def test_it_gives_up_when_the_window_is_over(rig):
    back, r, _ = virtual_time.run(outage(rig, 60, "fail"))
    assert back is None and r.mgr.stats.closes == ["connection_lost"]
    assert r.daemon.huds[-1][1] == "error" and any(h[0] == "No connection: not hearing you" for h in r.daemon.huds)
    told = [t for t, title in r.shown if title == "No connection: not hearing you"]
    assert r.mgr.s.reconnect_window_s - 6 <= told[-1] - told[0] + SM.GAP_KEEP_S <= r.mgr.s.reconnect_window_s + 1


# ---- nothing twice, late or in part ----------------------------------------------------------------------------------
QUIET = [0] * 15        # 0.6 s: longer than the pause Gemini ends a sentence at


def words(g):
    """What later lines were given, without the quiet chunks."""
    return [b for b in g.late() if b]


@pytest.mark.parametrize("how", ["reply", "call", "done", "running"])
async def test_a_sentence_something_was_done_about_is_not_sent_again(rig, how):
    g = await gap(rig)
    await g.say(1, 2, 3, loud=True)
    s = g.r.conn.sessions[0]
    if how == "running":
        g.m.inflight = 1
    else:
        s.push({"reply": server(output_text="Sure."), "done": server(turn_complete=True),
                "call": tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500})}[how])
    await spin(200)
    await g.drop()
    await g.say(4, loud=True)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert words(g) == []
    await g.m.stop_session()


async def test_a_sentence_the_mac_is_reading_or_has_run_is_not_sent_again(rig):
    g = await gap(rig)
    g.r.daemon.said = "scroll down"
    await g.say(*[9] * 12, loud=True)
    await g.say(*[0] * 6)                               # 0.24 s of quiet: the Mac reads it, Gemini is still waiting
    await spin(200)
    assert g.r.daemon.names().count("hid.scroll") == 1
    await g.drop()
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert 9 not in words(g) and g.r.daemon.names().count("hid.scroll") == 1
    await g.m.stop_session()


async def test_what_the_mac_runs_in_a_gap_is_not_also_sent(rig):
    g = await gap(rig)
    g.r.daemon.said = "scroll down"
    await g.drop()
    await g.say(*[9] * 12, loud=True)
    await g.say(*[0] * 8)
    await spin(200)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert words(g) == [] and g.r.daemon.names().count("hid.scroll") == 1
    await g.m.stop_session()


async def test_the_mac_leaves_words_gemini_has_since_been_given(rig):
    read = asyncio.Event()

    class Slow(Daemon):
        async def call(self, method, timeout=10.0, **params):
            if method == "speech.transcribe_pcm":
                await read.wait()
            return await super().call(method, timeout, **params)
    g = await gap(rig, daemon=Slow())
    g.r.daemon.said = "scroll down"
    await g.drop()
    await g.say(*[9] * 12, loud=True)
    await g.say(*[0] * 8)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert 9 in words(g)
    read.set()
    await spin(200)
    assert "hid.scroll" not in g.r.daemon.names()
    await g.m.stop_session()


async def test_two_sentences_are_never_sent_together(rig):
    """The second may take the first back: "scroll down" ... "no, stop"."""
    g = await gap(rig)
    await g.drop()
    await g.say(1, 2, 3, loud=True)
    await g.say(*QUIET)
    await g.say(4, 5, 6, loud=True)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert words(g) == []
    await g.m.stop_session()


async def during_replay(monkeypatch, at, do):
    real = FakeSession.send_realtime_input

    async def hooked(self, **kw):
        await real(self, **kw)
        if "audio" in kw and kw["audio"].data[0] == at:
            monkeypatch.setattr(FakeSession, "send_realtime_input", real)
            await do(self)
    monkeypatch.setattr(FakeSession, "send_realtime_input", hooked)


async def test_a_second_drop_during_the_replay_sends_nothing_twice(rig, monkeypatch):
    g = await gap(rig)
    await g.drop()
    await g.say(*range(1, 11), loud=True)

    async def drop(session):
        session.push(DROP)
        await spin(50)
    await during_replay(monkeypatch, 3, drop)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    await g.say(11, 12, loud=True)
    assert words(g) == [1, 2, 3] and g.m.active
    await g.m.stop_session()


async def test_a_second_drop_after_the_replay_sends_nothing_twice(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(*range(1, 6), loud=True)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    g.gate.clear()
    await g.drop()
    await g.say(6, loud=True)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert words(g) == [1, 2, 3, 4, 5]
    await g.m.stop_session()


async def test_talk_during_the_replay_stays_in_order(rig, monkeypatch):
    g = await gap(rig)
    await g.drop()
    await g.say(*range(1, 6), loud=True)

    async def more(_):
        for f in (6, 7):
            g.m.on_mic_chunk(voice(f))
    await during_replay(monkeypatch, 2, more)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert words(g) == list(range(1, 8))
    await g.m.stop_session()


async def test_a_replay_that_stalls_drops_the_rest(rig, monkeypatch):
    g = await gap(rig)
    await g.drop()
    await g.say(*range(1, 11), loud=True)

    async def stall(_):
        g.r.clock.advance(SM.GAP_KEEP_S + 1)
    await during_replay(monkeypatch, 3, stall)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert words(g) == [1, 2, 3]
    await g.m.stop_session()


async def test_a_new_line_with_no_memory_is_given_nothing_kept(rig):
    g = await gap(rig)
    g.m._resume_handle = None
    await g.drop()
    await g.say(1, 2, 3, loud=True)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    await g.say(4, loud=True)
    assert words(g) == []
    await g.m.stop_session()


async def test_a_hole_in_what_was_said_drops_the_sentence(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(1, loud=True)
    for _ in range(80):                                 # faster than they are taken: the queue overflows
        g.m.on_mic_chunk(voice(2))
    await spin(100)
    await g.back()
    await g.say(0)                                      # the microphone goes on, and carries what was kept
    assert words(g) == [] and g.m.stats.audio_dropped >= 80
    await g.m.stop_session()


async def test_the_mac_leaves_a_sentence_that_is_half_way_to_gemini(rig, monkeypatch):
    """Run by the Mac then, the rest would be dropped and Gemini left with the start of it."""
    g = await gap(rig)
    g.r.daemon.said = "scroll down"
    await g.drop()
    await g.say(*[9] * 12, loud=True)
    hang = asyncio.Event()

    async def held(_):
        await hang.wait()
    await during_replay(monkeypatch, 9, held)
    await g.back()
    await g.say(*[0] * 8)                               # the Mac reads it while the first chunk is still being sent
    await spin(200)
    assert "hid.scroll" not in g.r.daemon.names()
    hang.set()
    await spin(100)
    assert words(g) == [9] * 12
    await g.m.stop_session()


async def test_a_replay_given_up_before_it_began_does_not_send_the_rest_of_the_sentence(rig):
    g = await gap(rig)
    c = g.r.orch.confirmer
    c.decider = None
    await g.drop()
    await g.say(0, 0)                                   # quiet, kept
    await g.back()
    asked = asyncio.ensure_future(c.ask("rm -r x"))     # a question before anything kept has gone
    await spin()
    await g.say(1, 2, loud=True)
    c.on_return()
    await asked
    await g.say(3, 4, loud=True)
    assert words(g) == []
    await g.m.stop_session()


async def test_a_takeover_before_anything_kept_has_gone_does_not_send_the_rest_of_the_sentence(rig):
    g = await gap(rig)
    await g.drop()
    await g.say(1, 2, 3, loud=True)
    await g.back()
    g.r.orch.on_user_takeover({"reason": "mouse-move"})
    await spin()
    await g.say(4, 5, loud=True)
    assert words(g) == []
    await g.m.stop_session()


async def test_a_long_sentence_is_not_taken_for_the_room_and_sent_from_its_middle(rig):
    g = await gap(rig)
    await g.say(*[1] * 130, loud=True)                  # five seconds without a breath
    await g.drop()
    await g.say(2, 3, loud=True)
    await g.back()
    await g.say(4, loud=True)
    assert words(g) == []
    await g.m.stop_session()
