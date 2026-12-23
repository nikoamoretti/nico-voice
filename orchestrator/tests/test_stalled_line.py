"""A line that freezes: the socket stays open and nothing moves. The real google-genai client, against a stand-in on this Mac."""
import asyncio
import json
import time

import pytest
from google import genai
from websockets.asyncio.server import serve

from voice_os.live import gemini_live_client as G

from skydive_rig import chunk, make_rig


class Line:
    """Gemini's end, and a relay in front of it that can stop passing bytes on for the connections it already has."""
    def __init__(self):
        self.setups, self.audio, self.stuck, self.made = [], [], set(), 0

    async def gemini(self, ws):
        self.setups.append(json.loads(await ws.recv())); n = len(self.setups)
        await ws.send(json.dumps({"setupComplete": {}}))
        await ws.send(json.dumps({"sessionResumptionUpdate": {"newHandle": f"h{n}", "resumable": True}}))
        async for m in ws:
            if "audio" in str(m):
                self.audio.append(n)

    async def relay(self, r, w):
        self.made += 1
        me = self.made
        r2, w2 = await asyncio.open_connection("127.0.0.1", self.port)

        async def pump(a, b):
            try:
                while data := await a.read(65536):
                    while me in self.stuck:
                        await asyncio.sleep(0.01)
                    b.write(data)
                    await b.drain()
            except OSError:
                pass
            b.close()
        await asyncio.gather(pump(r, w2), pump(r2, w))

    def freeze(self): self.stuck.update(range(1, self.made + 1))


@pytest.fixture()
async def line(monkeypatch):
    ln = Line()
    async with serve(ln.gemini, "127.0.0.1", 0, ping_interval=None, close_timeout=0.1) as srv:
        ln.port = srv.sockets[0].getsockname()[1]
        relay = await asyncio.start_server(ln.relay, "127.0.0.1", 0)
        url = f"ws://127.0.0.1:{relay.sockets[0].getsockname()[1]}"
        real = genai.Client

        def local(**kw):
            c = real(**kw)
            c._api_client._websocket_base_url = lambda *a, **k: url
            c._api_client._websocket_ssl_ctx.pop("ssl", None)
            return c
        monkeypatch.setattr(genai, "Client", local)
        yield ln
        ln.stuck.clear()
        relay.close()


async def until(what, limit):
    t = time.monotonic()
    while not what():
        assert time.monotonic() - t < limit, "still waiting"
        await asyncio.sleep(0.02)


async def test_a_frozen_line_is_noticed_and_the_same_conversation_carries_on(cfg, tmp_path, monkeypatch, line):
    monkeypatch.setattr(G, "LINE_CHECK", {k: v / 10 for k, v in G.LINE_CHECK.items()})        # ten times faster than shipped
    r = make_rig(cfg, tmp_path, monkeypatch)
    m = r.mgr
    m.client._connector = None                                  # the real client, on the line above
    assert await m.start_session()
    await until(lambda: m._resume_handle == "h1", 3)
    line.freeze()
    await until(lambda: m.stats.reconnects == 1, 3)
    m.on_mic_chunk(chunk())
    await until(lambda: 2 in line.audio, 3)                     # heard again, on the new line
    assert line.setups[1]["setup"]["sessionResumption"]["handle"] == "h1" and m.active
    assert "live_audio.stop" not in r.daemon.names()            # the microphone stayed open throughout
    await m.stop_session()


def test_the_shipped_check_gives_up_on_a_dead_line_within_seven_seconds():
    c = G.LINE_CHECK
    assert c["ping_interval"] + c["ping_timeout"] + c["close_timeout"] <= 7
    assert c["ping_timeout"] >= 3                               # a good line took up to 1.5 s to answer with frames going up


async def test_a_network_whose_ipv6_goes_nowhere_does_not_keep_the_conversation_from_starting(cfg, tmp_path, monkeypatch, line):
    """23 Dec 2026: the Wi-Fi handed out IPv6 addresses with no route behind them. Gemini's name has both kinds of address, IPv6
    was tried first and never answered, and "Skydive didn't start: timed out during opening handshake" was all that happened,
    every time. `100::1` is an address made for discarding: where IPv6 has a route nothing answers it, as on that network."""
    real = genai.Client

    def named(**kw):
        c = real(**kw)
        url = c._api_client._websocket_base_url()
        c._api_client._websocket_base_url = lambda *a, **k: url.replace("127.0.0.1", "gemini.test")
        return c
    monkeypatch.setattr(genai, "Client", named)
    loop = asyncio.get_running_loop()
    resolve = loop.getaddrinfo

    async def both(host, port, **kw):
        if host != "gemini.test":
            return await resolve(host, port, **kw)
        import socket
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("100::1", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    monkeypatch.setattr(loop, "getaddrinfo", both)
    r = make_rig(cfg, tmp_path, monkeypatch)
    m = r.mgr
    m.client._connector = None
    t = time.monotonic()
    ok = await m.start_session()
    assert ok
    assert time.monotonic() - t < 3
    assert 0 < G.DIAL_BOTH_AFTER_S <= 0.5                       # the other kind of address is tried this soon, not after a timeout
    await m.stop_session()
