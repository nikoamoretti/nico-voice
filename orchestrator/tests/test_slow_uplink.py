"""A slow uplink: video and voice share one socket, so automatic frames are not queued behind one Gemini has not read yet."""
import asyncio

import pytest
from google import genai
from google.genai import types

from voice_os.live import gemini_live_client as G
from voice_os.live import session_manager as S

from fakes import frame_meta
from live_fakes import DROP, FakeSession
from skydive_rig import make_rig, spin
from test_stalled_line import line, until  # noqa: F401  the real client on a stand-in line


class Socket:
    """The part of the SDK's socket that is used: a ping, whose pong comes only when the test says so."""

    def __init__(self): self.pongs = []

    async def ping(self):
        self.pongs.append(asyncio.get_running_loop().create_future())
        return self.pongs[-1]

    def pong(self):
        for f in self.pongs:
            if not f.done():
                f.set_result(0.0)


@pytest.fixture()
async def on_a_socket(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(FakeSession, "_ws", None, raising=False)
    r = make_rig(cfg, tmp_path, monkeypatch, frames=[frame_meta("first")])
    assert await r.mgr.start_session()
    await spin()
    ws = r.conn.sessions[0]._ws = Socket()
    yield r, ws
    await r.mgr.stop_session()


def screen(r, h): r.daemon.frames[:] = [frame_meta(h)]
def captures(r): return r.daemon.names().count("screen.capture_frame")


async def test_no_frame_is_queued_behind_one_still_on_its_way(on_a_socket):
    r, ws = on_a_socket
    screen(r, "a")
    assert await r.mgr._send_frame()
    asked, budget = captures(r), len(r.mgr._frame_times)
    for h in "bcdefg":                                      # the screen keeps changing and the line has not caught up
        screen(r, h)
        await r.mgr.tick_video()
    assert captures(r) == asked and r.mgr.stats.frames_held == 6                  # nothing was even asked for
    assert len(r.mgr._frame_times) == budget and r.mgr.gate.last_hash == "a"      # no budget used, nothing marked as seen
    assert len(r.conn.sessions[0].realtime("video")) == 2                         # the opening one and "a"
    ws.pong()
    await r.mgr.tick_video()
    assert r.mgr.gate.last_hash == "g" and len(r.conn.sessions[0].realtime("video")) == 3     # the newest screen, once


async def test_forced_frames_and_tool_pictures_are_never_held_back(on_a_socket):
    r, ws = on_a_socket
    screen(r, "a"); assert await r.mgr._send_frame()
    screen(r, "b"); assert await r.mgr._send_frame(force=True)
    screen(r, "c"); assert await r.mgr._send_frame(capped=False)
    assert len(ws.pongs) == 3                               # and each is the frame now on its way
    ws.pongs[0].set_result(0.0); ws.pongs[1].set_result(0.0)
    screen(r, "d"); assert not await r.mgr._send_frame()


async def test_a_closed_socket_releases_the_video(on_a_socket):
    r, ws = on_a_socket
    screen(r, "a"); assert await r.mgr._send_frame()
    ws.pongs[-1].set_exception(ConnectionError("closed"))
    screen(r, "b"); assert await r.mgr._send_frame()


async def test_a_pong_that_never_comes_is_not_waited_for_for_ever(on_a_socket):
    r, ws = on_a_socket
    screen(r, "a"); assert await r.mgr._send_frame()
    screen(r, "b")
    r.clock.advance(S.FRAME_ACK_S - 0.1); assert not await r.mgr._send_frame()
    r.clock.advance(0.2); assert await r.mgr._send_frame()


async def test_a_new_socket_does_not_wait_for_the_old_ones_pong(on_a_socket):
    r, ws = on_a_socket
    screen(r, "a"); assert await r.mgr._send_frame()
    r.conn.sessions[0].push(DROP); await spin(100)
    assert len(r.conn.sessions) == 2 and r.conn.sessions[1].realtime("video")     # reconnected, with its opening look
    screen(r, "b"); assert await r.mgr._send_frame()


async def test_without_the_socket_every_frame_goes_as_before(cfg, tmp_path, monkeypatch):
    r = make_rig(cfg, tmp_path, monkeypatch, frames=[frame_meta("first")])
    assert await r.mgr.start_session()
    await spin()
    for h in "abc":
        screen(r, h); assert await r.mgr._send_frame()
    assert r.mgr.stats.frames_held == 0
    await r.mgr.stop_session()


async def test_the_real_client_answers_the_ping_behind_a_frame(line):     # noqa: F811  fails if the SDK hides its socket elsewhere
    client = genai.Client(api_key="test-not-real", http_options=types.HttpOptions(api_version="v1beta"))
    async with client.aio.live.connect(model="m", config=types.LiveConnectConfig()) as session:
        pong = await G.ping_behind(session)
        assert pong is not None
        await asyncio.wait_for(pong, 2)
        line.freeze()
        pong = await G.ping_behind(session)
        await asyncio.sleep(0.1)
        assert not pong.done()
        line.stuck.clear()      # or closing waits out the library's own timer
