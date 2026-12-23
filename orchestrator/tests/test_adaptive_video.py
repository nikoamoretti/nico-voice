"""The adaptive video loop: 1 fps when calm, the burst rate around speech and actions, 0 fps for a still screen, and a
per-minute cap that forced frames get past. Gemini and the daemon are fakes; the clock only moves when a test moves it."""
import asyncio

import pytest

from voice_os.live.gemini_live_client import LiveSettings

from fakes import frame_meta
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
