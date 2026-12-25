"""A slow uplink: video and voice share one socket, so automatic frames are not queued behind one Gemini has not read yet."""
import asyncio
from types import SimpleNamespace as NS

import pytest
from google import genai
from google.genai import types

from voice_os.live import gemini_live_client as G
from voice_os.live import uplink as U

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

    async def pong(self, took=0.1, which=None):
        for f in self.pongs if which is None else [self.pongs[which]]:
            if not f.done():
                f.set_result(took)
        await spin()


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


async def look(r, h, **kw):
    screen(r, h)
    sent = await r.mgr._send_frame(**kw)
    await spin()                                            # its ping goes out
    return sent


async def test_no_frame_is_queued_behind_one_still_on_its_way(on_a_socket):
    r, ws = on_a_socket
    assert await look(r, "a")
    asked, budget = captures(r), len(r.mgr._frame_times)
    for h in "bcdefg":                                      # the screen keeps changing and the line has not caught up
        assert not await look(r, h)
    assert captures(r) == asked and r.mgr.stats.frames_held == 6                  # nothing was even asked for
    assert len(r.mgr._frame_times) == budget and r.mgr.gate.last_hash == "a"      # no budget used, nothing marked as seen
    assert len(r.conn.sessions[0].realtime("video")) == 2                         # the opening one and "a"
    await ws.pong()
    await r.mgr.tick_video()
    assert r.mgr.gate.last_hash == "g" and len(r.conn.sessions[0].realtime("video")) == 3     # the newest screen, once


@pytest.fixture()
async def far_away(cfg, tmp_path, monkeypatch):
    """A socket there from the start, so the empty ping at connect times a line 300 ms away."""
    ws = Socket()
    monkeypatch.setattr(FakeSession, "_ws", ws, raising=False)
    r = make_rig(cfg, tmp_path, monkeypatch, frames=[frame_meta("first")])
    assert await r.mgr.start_session()
    await spin()
    await ws.pong(0.3, which=0)
    await ws.pong(0.4)                                      # the opening picture: distance, hardly any queue
    yield r, ws
    await r.mgr.stop_session()


async def test_a_far_line_that_keeps_up_takes_a_second_picture_and_no_third(far_away):
    r, ws = far_away
    assert await look(r, "a")
    r.clock.advance(0.5)                                    # not back yet, and it could not be
    assert await look(r, "b")
    assert not await look(r, "c")


async def test_a_picture_out_longer_than_the_distance_explains_is_waited_for(far_away):
    r, ws = far_away
    assert await look(r, "a")
    r.clock.advance(0.3 + U.BEHIND_S + 0.05)
    assert not await look(r, "b")


async def test_after_a_late_picture_only_one_is_out_until_the_line_keeps_up_again(far_away):
    r, ws = far_away
    assert await look(r, "a")
    await ws.pong(1.2)                                      # it had to queue
    assert await look(r, "b")
    assert not await look(r, "c")
    await ws.pong(0.35)
    assert await look(r, "d") and await look(r, "e")


async def test_forced_frames_and_tool_pictures_are_never_held_back(on_a_socket):
    r, ws = on_a_socket
    assert await look(r, "a")
    assert await look(r, "b", force=True)
    assert await look(r, "c", capped=False)
    assert len(ws.pongs) == 3                               # and each is counted as on its way
    await ws.pong(0.1, which=0); await ws.pong(1.0, which=1)    # the second one had to queue
    assert not await look(r, "d")


async def test_a_picture_inside_a_tool_answer_is_counted_but_not_held(far_away):
    r, ws = far_away
    assert await look(r, "a") and await look(r, "b")        # two out: all a line that keeps up may have
    before = len(ws.pongs)
    await r.mgr._respond(NS(id="c1", name="click_control"), {"ok": True}, b"jpeg"); await spin()
    assert r.conn.sessions[0].responses() and len(ws.pongs) == before + 1      # it went, and it is timed
    await ws.pong(0.35, which=-3); await ws.pong(0.35, which=-2)               # "a" and "b" are read, the answer is not
    assert await look(r, "c")
    assert not await look(r, "d")                           # the answer's picture and "c": nothing more


async def test_a_closed_socket_releases_the_video(on_a_socket):
    r, ws = on_a_socket
    assert await look(r, "a")
    ws.pongs[-1].set_exception(ConnectionError("closed")); await spin()
    assert await look(r, "b")


async def test_a_pong_that_never_comes_is_not_waited_for_for_ever(on_a_socket):
    r, ws = on_a_socket
    assert await look(r, "a")
    r.clock.advance(U.FRAME_ACK_S - 0.1); assert not await look(r, "b")
    r.clock.advance(0.2); assert await look(r, "b")


async def test_a_new_socket_does_not_wait_for_the_old_ones_pong(on_a_socket):
    r, ws = on_a_socket
    assert await look(r, "a")
    r.conn.sessions[0].push(DROP); await spin(100)
    assert len(r.conn.sessions) == 2 and r.conn.sessions[1].realtime("video")     # reconnected, with its opening look
    assert await look(r, "b")


async def _raises(): raise RuntimeError("renamed")
async def _never(): await asyncio.Event().wait()
async def _no_pong(): return None


@pytest.mark.parametrize("ws", [NS(), NS(ping=None), NS(ping=_raises), NS(ping=_never), NS(ping=_no_pong), NS(ping=lambda: 1),
                                NS(ping="not callable")], ids=["renamed", "none", "raises", "hangs", "no-pong", "sync", "not-callable"])
async def test_a_changed_socket_stops_no_picture_and_no_answer(cfg, tmp_path, monkeypatch, ws):
    monkeypatch.setattr(FakeSession, "_ws", ws, raising=False)
    r = make_rig(cfg, tmp_path, monkeypatch, frames=[frame_meta("first")])
    assert await asyncio.wait_for(r.mgr.start_session(), 1)
    await spin()
    for h in "abc":
        assert await asyncio.wait_for(look(r, h, force=True), 1)
        await asyncio.wait_for(r.mgr._respond(NS(id=h, name="click_control"), {"ok": True}, b"jpeg"), 1)
    r.clock.advance(U.FRAME_ACK_S + 1)                      # at worst, the hung ping, one wait's length
    assert await asyncio.wait_for(look(r, "d"), 1)
    assert len(r.conn.sessions[0].responses()) == 3
    await r.mgr.stop_session()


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
        trip = G.ping_behind(session)
        assert trip is not None
        assert 0 <= await asyncio.wait_for(trip, 2) < 2
        line.freeze()
        trip = G.ping_behind(session)
        await asyncio.sleep(0.1)
        assert not trip.done()
        line.stuck.clear()      # or closing waits out the library's own timer
