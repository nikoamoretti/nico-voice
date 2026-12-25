"""The adaptive video loop: 1 fps when calm, the burst rate around speech and actions, 0 fps for a still screen, and a
per-minute cap that forced frames get past. While nobody speaks or acts a changing screen is shown now and then, and as a
sentence begins at once. Gemini and the daemon are fakes; the clock only moves when a test moves it."""
import asyncio
import base64

import pytest

from voice_os.live.frames import NOISE, Pace
from voice_os.live.gemini_live_client import LiveSettings

from fakes import FakeDaemon, frame_meta
from live_fakes import server, tool_call
from skydive_rig import make_rig, spin


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    return lambda **kw: make_rig(cfg, tmp_path, monkeypatch, **kw)


class Ticker:
    """Stands in for the video loop's timer: records each interval asked for, waits for the test to let it pass, then moves
    the fake clock by exactly that much. Waiting is a queue get, so the loop always yields."""

    def __init__(self, clock):
        self.clock, self.asked, self.permits = clock, [], asyncio.Queue()

    async def __call__(self, seconds):
        self.asked.append(round(seconds, 3))
        await self.permits.get()
        self.clock.advance(seconds)
        await asyncio.sleep(0)

    async def step(self, n=1):
        for _ in range(n):
            self.permits.put_nowait(None)
            await spin(20)


async def live_with_ticker(r):
    """A started session whose own loops are parked (the rig's ticker never returns), plus one video loop on our ticker."""
    assert await r.mgr.start_session()
    await spin()
    t = Ticker(r.clock)
    r.mgr._tick = t
    loop = asyncio.ensure_future(r.mgr._video_loop())
    await spin()
    return t, loop


async def finish(r, loop):
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    await r.mgr.stop_session()


def test_settings_have_safe_defaults_and_bounds():
    s = LiveSettings()
    assert (s.video_burst_fps, s.video_burst_window_s, s.video_max_frames_per_minute) == (2.5, 3.0, 45)
    loaded = LiveSettings.from_config({"live": {"video_fps": 1.0, "video_burst_fps": 2.5, "video_burst_window_s": 3.0,
                                                "video_max_frames_per_minute": 45}})
    assert (loaded.video_burst_fps, loaded.video_max_frames_per_minute) == (2.5, 45)
    too_fast = LiveSettings.from_config({"live": {"video_fps": 1.0, "video_burst_fps": 30}})
    assert too_fast.video_burst_fps == 5.0
    too_slow = LiveSettings.from_config({"live": {"video_fps": 2.0, "video_burst_fps": 0.5, "video_max_frames_per_minute": 0}})
    assert too_slow.video_burst_fps == 2.0 and too_slow.video_max_frames_per_minute == 1


def test_the_shipped_config_turns_bursts_on(cfg):
    s = LiveSettings.from_config(cfg.models)
    assert s.video_fps == 1.0 and s.video_burst_fps == 2.5 and s.video_burst_window_s == 3.0
    assert s.video_max_frames_per_minute == 45


async def test_a_calm_session_polls_once_a_second(rig):
    r = rig()
    t, loop = await live_with_ticker(r)
    await t.step(4)
    assert t.asked[:5] == [1.0] * 5
    await finish(r, loop)


async def test_speech_switches_to_the_burst_rate_and_decays_back(rig):
    r = rig()
    t, loop = await live_with_ticker(r)
    await t.step(2)
    r.conn.sessions[0].push(server(input_text="scroll down a bit")); await spin()
    assert r.mgr._current_video_interval() == 0.4                     # at once, before the next tick
    await t.step(1)                                                   # the 1 s tick already waiting ends at +1.0 s
    n = len(t.asked)
    await t.step(4)                                                   # +1.0, 1.4, 1.8, 2.2, 2.6 s: inside the 3 s window
    assert t.asked[n - 1:] == [0.4] * 5
    await t.step(2)                                                   # past 3 s: back to calm
    assert t.asked[-1] == 1.0
    await finish(r, loop)


async def test_a_tool_call_bursts_and_an_inflight_call_keeps_it_up(rig):
    r = rig()
    t, loop = await live_with_ticker(r)
    r.clock.advance(10)
    assert r.mgr._current_video_interval() == 1.0
    r.mgr.inflight = 1                                                # a long action: burst for as long as it runs
    r.clock.advance(30)
    assert r.mgr._current_video_interval() == 0.4
    r.mgr.inflight = 0
    assert r.mgr._current_video_interval() == 1.0
    s = r.conn.sessions[0]
    s.push(server(input_text="click reload", status="IN_PROGRESS"))
    s.push(tool_call("click_xy", {"x": 20, "y": 15}, id="c")); await spin(150)
    assert s.responses() and r.mgr._current_video_interval() == 0.4
    r.clock.advance(3.1)
    assert r.mgr._current_video_interval() == 1.0
    await finish(r, loop)


async def test_the_model_turning_busy_bursts(rig):
    r = rig()
    t, loop = await live_with_ticker(r)
    r.clock.advance(10)
    r.conn.sessions[0].push(server(output_text="Sure,", status="IN_PROGRESS")); await spin()
    assert r.mgr.interaction == "busy" and r.mgr._current_video_interval() == 0.4
    await finish(r, loop)


async def test_a_still_screen_sends_nothing_even_in_a_burst(rig):
    r = rig()
    t, loop = await live_with_ticker(r)
    sent = r.mgr.stats.frames_sent
    assert sent == 1                                                  # the first look when the session opened
    r.conn.sessions[0].push(server(input_text="what's on my screen")); await spin()
    await t.step(8)                                                   # 8 burst ticks over an unchanged screen
    assert r.mgr.stats.frames_sent == 1
    assert r.mgr.stats.frames_suppressed >= 8
    await finish(r, loop)


async def test_the_per_minute_cap_holds_back_automatic_frames_only(rig):
    r = rig(frames=[frame_meta(f"f{i}") for i in range(40)])
    assert await r.mgr.start_session()
    await spin()
    r.mgr.s.video_max_frames_per_minute = 5
    base = len(r.mgr._frame_times)
    for _ in range(5 - base):
        r.clock.advance(1)
        assert await r.mgr._send_frame()
    calls = r.daemon.names().count("screen.capture_frame")
    r.clock.advance(1)
    assert not await r.mgr._send_frame()                              # over the cap
    assert r.mgr.stats.frames_rate_limited == 1
    assert r.daemon.names().count("screen.capture_frame") == calls    # not even asked for: no daemon call

    assert await r.mgr._send_frame(force=True)                        # wait_ms / reconnect frames still go
    sent = r.mgr.stats.frames_sent
    assert not await r.mgr._send_frame() and r.mgr.stats.frames_rate_limited == 2

    r.clock.advance(61)                                               # the window slides: automatic frames resume
    assert await r.mgr._send_frame()
    assert r.mgr.stats.frames_sent == sent + 1
    await r.mgr.stop_session()
    assert len(r.mgr._frame_times) == 0 and r.mgr._burst_until == 0.0


async def test_settling_skips_the_second_wait_when_the_burst_loop_already_saw_the_change(rig):
    r = rig()
    assert await r.mgr.start_session()
    await spin()
    waits = []

    async def sleep(s):                                               # the burst loop catches the change during the first wait
        waits.append(s)
        if len(waits) == 1:
            r.daemon.frames.append(frame_meta("changed"))
            assert await r.mgr._send_frame()
            r.daemon.frames.append(frame_meta("changed", changed=False))
        await asyncio.sleep(0)
    r.mgr._sleep = sleep
    await r.mgr._settle_frame()
    assert round(sum(waits), 3) == r.mgr.s.post_action_settle_ms / 1000.0 and len(waits) == 2   # no settle_retry_ms wait

    waits.clear()

    async def plain(s):
        waits.append(s)
        await asyncio.sleep(0)
    r.mgr._sleep = plain                                              # nothing moved at all: look once more, as before
    await r.mgr._settle_frame()
    assert round(sum(waits[:2]), 3) == r.mgr.s.post_action_settle_ms / 1000.0
    assert waits[2:] == [r.mgr.s.settle_retry_ms / 1000.0]
    await r.mgr.stop_session()


# -- nobody speaks or acts: a picture now and then, and a fresh one as each sentence begins ------------------
LOUD = {"pcm_b64": base64.b64encode((b"\xb8\x0b" * 8 + b"\x48\xf4" * 8) * 40).decode()}      # 40 ms at a level of 3000
QUIET = {"pcm_b64": base64.b64encode(bytes(1280)).decode()}


class Moving(FakeDaemon):
    """A screen with a spinner on it: every picture differs from the one before."""
    n = 0

    async def call(self, method, timeout=10.0, **params):
        if method == "screen.capture_frame":
            self.calls.append((method, params))
            self.n += 1
            return frame_meta(f"spin{self.n}")
        return await super().call(method, timeout, **params)


async def sound(r, chunk, seconds):
    for _ in range(round(seconds / 0.04)):
        r.clock.advance(0.04)
        r.mgr.on_mic_chunk(chunk)
        await spin(5)


async def sentence(r, words="what is this"):
    """Said, transcribed and answered; then quiet until the burst after it is over."""
    await sound(r, LOUD, 1.0)
    await sound(r, QUIET, 0.6)
    r.conn.sessions[-1].push(server(input_text=words, output_text="A page.", turn_complete=True, status="IDLE")); await spin()
    await sound(r, QUIET, 3.1)


def pictures(r):
    return len(r.conn.sessions[-1].realtime("video"))


async def test_a_moving_screen_sends_a_tenth_of_the_pictures_while_nobody_speaks(rig):
    r = rig(daemon=Moving())
    t, loop = await live_with_ticker(r)
    await sentence(r)
    sent, asked = pictures(r), r.daemon.names().count("screen.capture_frame")
    await t.step(120)
    assert 5 <= pictures(r) - sent <= 9                                 # 90 before: 45 a minute
    assert r.daemon.names().count("screen.capture_frame") - asked == pictures(r) - sent      # the others are not even taken
    assert r.mgr.stats.frames_paced > 100
    at = pictures(r)
    await t.step(21)
    assert pictures(r) == at + 1                                        # never more than about 20 s without one
    await finish(r, loop)


async def test_a_change_on_a_screen_that_was_still_is_shown_at_once(rig):
    r = rig()
    t, loop = await live_with_ticker(r)
    await sentence(r)
    await t.step(50)
    sent = pictures(r)
    r.daemon.frames = [frame_meta("a message came in")]
    await t.step(1)
    assert pictures(r) == sent + 1
    await finish(r, loop)


@pytest.mark.parametrize("quick", [True, False])
async def test_a_sentence_starts_with_a_fresh_picture_held_back_by_nothing(rig, cfg, monkeypatch, quick):
    monkeypatch.setitem(cfg.models["live"], "quick_commands", quick)
    r = rig(daemon=Moving())
    assert r.mgr.s.quick_commands is quick
    t, loop = await live_with_ticker(r)
    await sentence(r)
    r.mgr._frame_times.extend([r.clock()] * r.mgr.s.video_max_frames_per_minute)        # and the cap is used up
    sent = pictures(r)
    await sound(r, LOUD, 0.12); await spin()                                          # no tick of the video loop in between
    assert pictures(r) == sent + 1
    await sound(r, LOUD, 0.9)
    assert pictures(r) == sent + 1                                      # one for the sentence, not one for every chunk
    await finish(r, loop)


async def test_a_still_screen_is_not_sent_again_as_a_sentence_starts(rig):
    r = rig()
    t, loop = await live_with_ticker(r)
    sent = pictures(r)
    await sentence(r)
    assert pictures(r) == sent and r.mgr.stats.frames_suppressed >= 1
    await finish(r, loop)


async def test_while_someone_talks_the_loop_looks_as_often_as_it_did(rig):
    r = rig(daemon=Moving())
    t, loop = await live_with_ticker(r)
    await sentence(r)
    await sound(r, LOUD, 0.4)
    for _ in range(3):
        sent = pictures(r)
        await t.step(1)
        assert pictures(r) == sent + 1
        await sound(r, LOUD, 0.4)
    await finish(r, loop)


async def test_nothing_is_held_back_from_a_voice_the_mac_does_not_notice(rig):
    """Words that no sound had announced: with the pictures spaced out the model would be aiming from an old one."""
    r = rig(daemon=Moving())
    t, loop = await live_with_ticker(r)
    s = r.conn.sessions[0]
    await t.step(5)
    assert pictures(r) == 6                                             # not noticed yet, so as before: one a second
    await sentence(r)
    await t.step(3)
    sent = pictures(r)
    await t.step(3)
    assert pictures(r) <= sent + 1                                      # noticed: spaced out
    r.clock.advance(5)
    sent = pictures(r)
    s.push(server(input_text="and this", output_text="A tab.", turn_complete=True, status="IDLE")); await spin()
    assert pictures(r) == sent + 1                                      # missed as it began: at once
    r.clock.advance(4)
    sent = pictures(r)
    await t.step(5)
    assert pictures(r) == sent + 5                                      # and one a second again
    await finish(r, loop)


async def test_a_room_full_of_noises_costs_little(rig):
    r = rig(daemon=Moving())
    t, loop = await live_with_ticker(r)
    await sentence(r)
    sent = pictures(r)
    for _ in range(40):                                                 # a knock every 1.5 s, for a minute
        await sound(r, LOUD, 0.2)
        await sound(r, QUIET, 1.3)
    assert pictures(r) - sent <= NOISE
    sent = pictures(r)
    await sound(r, LOUD, 0.8)                                           # a voice lasts longer than a knock
    assert pictures(r) == sent + 1
    r.mgr._frame_times.extend([r.clock()] * r.mgr.s.video_max_frames_per_minute)
    await sound(r, QUIET, 1.0)
    await sound(r, LOUD, 0.8)
    assert pictures(r) == sent + 1                                      # but in such a room the cap holds for it too
    await finish(r, loop)


async def test_an_answer_to_a_question_on_screen_takes_no_picture(rig):
    r = rig(daemon=Moving())
    t, loop = await live_with_ticker(r)
    r.mgr._asking = lambda: True
    sent = pictures(r)
    await sound(r, LOUD, 0.5)
    assert pictures(r) == sent
    await finish(r, loop)


async def test_the_picture_at_the_start_of_a_sentence_counts_like_any_other(rig):
    """The coordinates belong to it, and the request is marked as having seen the screen."""
    second = {"x": 1440, "y": 0, "width": 1920, "height": 1080, "scale": 1.0}
    r = rig(frames=[frame_meta("a")])
    t, loop = await live_with_ticker(r)
    r.mgr._new_task("hello")
    marked = []
    r.mgr.task.ctx.mark_tainted = lambda text, source: marked.append(source)
    r.daemon.frames = [frame_meta("b", display=second)]
    await sound(r, LOUD, 0.3)
    assert pictures(r) == 2 and r.mgr.router.geometry.to_points(0, 0)[0] == 1440
    assert marked == ["screen_frame"]
    await finish(r, loop)


async def test_a_sentence_over_a_dropped_line_or_a_failing_capture_is_harmless(rig):
    r = rig(daemon=Moving())
    t, loop = await live_with_ticker(r)
    session, r.mgr.session = r.mgr.session, None                        # reconnecting: that ends with a picture of its own
    asked = r.daemon.names().count("screen.capture_frame")
    await sound(r, LOUD, 0.5)
    assert r.daemon.names().count("screen.capture_frame") == asked
    r.mgr.session = session

    async def broken(method, timeout=10.0, **params):
        raise RuntimeError("no screen recording")
    real, r.daemon.call = r.daemon.call, broken
    await sound(r, QUIET, 1.0)
    await sound(r, LOUD, 0.5)
    r.daemon.call = real
    sent = pictures(r)
    await sound(r, QUIET, 1.0)
    await sound(r, LOUD, 0.5)
    assert pictures(r) == sent + 1
    await finish(r, loop)


async def test_nothing_of_the_pacing_is_left_for_the_next_conversation_but_that_the_voice_is_noticed(rig):
    r = rig(daemon=Moving())
    t, loop = await live_with_ticker(r)
    await sentence(r)
    await t.step(60)
    await finish(r, loop)
    assert not r.mgr._spoke.is_set() and not r.mgr.pace.talk and r.mgr.pace.sounds == 0 and r.mgr.pace.notices
    assert r.mgr._tasks == []


def test_a_sentence_with_pauses_in_it_is_one_sentence_until_gemini_would_end_it():
    p, now = Pace(500), 100.0
    loud, quiet = base64.b64decode(LOUD["pcm_b64"]), base64.b64decode(QUIET["pcm_b64"])
    began = []
    for chunk, seconds in ((quiet, 1), (loud, 1), (quiet, 0.4), (loud, 1), (quiet, 0.8), (loud, 1)):
        for _ in range(round(seconds / 0.04)):
            now += 0.04
            if p.hear(chunk, now):
                began.append(round(now - 100.0, 1))
    assert len(began) == 2 and began[0] == pytest.approx(1.1, abs=0.1) and began[1] == pytest.approx(4.3, abs=0.1)
