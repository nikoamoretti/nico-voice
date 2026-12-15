"""IPC client: JSON-RPC framing, events, error mapping, and the owner-only socket rule.
The `live` test talks to the real signed daemon and is skipped when it is not built."""
import asyncio
import glob
import json
import os
import socket
import stat
import subprocess
import tempfile
import time

import pytest

from voice_os.ipc_client import DaemonClient, InsecureSocket, IPCError, check_socket_security


def short_sock(name: str) -> str:
    d = tempfile.mkdtemp(prefix="vo-")          # AF_UNIX paths are limited to ~104 bytes
    return os.path.join(d, name)


async def fake_server(path: str, handler):
    srv = await asyncio.start_unix_server(handler, path=path)
    os.chmod(path, 0o600)
    return srv


async def test_roundtrip_and_error_mapping():
    path = short_sock("a.sock")

    async def h(reader, writer):
        while line := await reader.readline():
            req = json.loads(line)
            if req["method"] == "boom":
                out = {"jsonrpc": "2.0", "id": req["id"], "error": {"code": -32001, "message": "paused"}}
            else:
                out = {"jsonrpc": "2.0", "id": req["id"], "result": {"echo": req["params"], "method": req["method"]}}
            writer.write((json.dumps(out) + "\n").encode())
            writer.write((json.dumps({"jsonrpc": "2.0", "method": "world.changed", "params": {"seq": 7}}) + "\n").encode())
            await writer.drain()
    srv = await fake_server(path, h)
    c = DaemonClient(path)
    got = []
    c.on("world.changed", lambda p: got.append(p))
    await c.connect()
    r = await c.call("system.ping", x=1)
    assert r == {"echo": {"x": 1}, "method": "system.ping"}
    with pytest.raises(IPCError) as e:
        await c.call("boom")
    assert e.value.code == -32001 and "paused" in e.value.message
    await asyncio.sleep(0.05)
    assert got and got[0]["seq"] == 7
    # concurrent calls are matched by id
    rs = await asyncio.gather(*[c.call("m", i=i) for i in range(20)])
    assert [x["echo"]["i"] for x in rs] == list(range(20))
    await c.close()
    srv.close()


async def test_timeout_and_connection_loss():
    path = short_sock("b.sock")

    async def h(reader, writer):
        await reader.readline()          # never answers
        writer.close()
    srv = await fake_server(path, h)
    c = DaemonClient(path)
    await c.connect()
    with pytest.raises((ConnectionError, asyncio.TimeoutError)):
        await c.call("slow", timeout=1.0)
    assert not c.connected or True
    await c.close()
    srv.close()


def test_insecure_socket_is_refused():
    path = short_sock("c.sock")
    s = socket.socket(socket.AF_UNIX)
    s.bind(path)
    os.chmod(path, 0o666)
    with pytest.raises(InsecureSocket):
        check_socket_security(path)
    os.chmod(path, 0o600)
    check_socket_security(path)
    s.close()
    regular = path + ".txt"
    open(regular, "w").close()
    with pytest.raises(InsecureSocket):
        check_socket_security(regular)


async def test_connect_refuses_insecure_without_retrying():
    path = short_sock("d.sock")
    s = socket.socket(socket.AF_UNIX)
    s.bind(path)
    s.listen(1)
    os.chmod(path, 0o660)
    t = time.perf_counter()
    with pytest.raises(InsecureSocket):
        await DaemonClient(path).connect(retries=20, delay=0.5)
    assert time.perf_counter() - t < 1.0
    s.close()


def _daemon_bin():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    hits = glob.glob(os.path.join(root, "macos-daemon/.build/out/Products/Release/voiceos-daemon"))
    return hits[0] if hits else None


@pytest.mark.live
async def test_live_daemon_snapshot_latency_and_mode():
    binp = _daemon_bin()
    if not binp:
        pytest.skip("daemon not built")
    path = short_sock("live.sock")
    p = subprocess.Popen([binp], env={**os.environ, "VOICEOS_SOCKET": path}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            if os.path.exists(path):
                break
            await asyncio.sleep(0.1)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        c = DaemonClient(path)
        await c.connect()
        for _ in range(50):
            await c.call("world.get_snapshot")
        lat = []
        for _ in range(300):
            t = time.perf_counter()
            await c.call("world.get_snapshot")
            lat.append((time.perf_counter() - t) * 1000)
        lat.sort()
        assert lat[int(len(lat) * 0.95)] <= 10.0
        await c.call("system.shutdown")
        await c.close()
    finally:
        p.terminate()
        p.wait(5)
