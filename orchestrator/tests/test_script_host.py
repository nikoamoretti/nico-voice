"""The daemon's warm script host (`ScriptHost.swift`), against the built daemon. Only scripts of pure JavaScript: no app is asked
anything. Skipped when the daemon is not built."""
import asyncio
import os
import shutil
import signal
import subprocess
import tempfile
import time
import unicodedata

import pytest

from voice_os.ipc_client import DaemonClient

pytestmark = pytest.mark.live
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BIN = os.path.join(ROOT, "macos-daemon/.build/out/Products/Release/voiceos-daemon")
ODD = "'a\\nb\\u2028c\\u2029d \"q\" \\\\ é 日本 🎉 end'"


def hosts(pid):
    """The daemon's running script host, by what it was started with."""
    kids = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
    return [int(k) for k in kids if "availableData" in subprocess.run(["ps", "-ww", "-o", "command=", "-p", k],
                                                                        capture_output=True, text=True).stdout]


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.fixture()
async def daemon():
    if not os.path.exists(BIN):
        pytest.skip("daemon not built")
    d = tempfile.mkdtemp(prefix="vo-", dir="/tmp")
    path = os.path.join(d, "d.sock")
    p = subprocess.Popen([BIN], env={**os.environ, "VOICEOS_SOCKET": path, "VOICEOS_OFFLINE": "1"},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(80):
        if os.path.exists(path):
            await asyncio.sleep(0.2)
            break
        await asyncio.sleep(0.1)
    c = DaemonClient(path)
    await c.connect()

    async def run(script, warm=True, **kw):
        return (await c.call("jxa.run", script=script, isolated=True, warm=warm, **kw))["output"]

    async def started():
        """The first warm call starts the host; wait until a mark left in it is still there."""
        await run("1")
        for _ in range(100):
            await asyncio.sleep(0.05)
            await run("globalThis.seen = (globalThis.seen || 0) + 1")
            if await run("String(globalThis.seen || 0)") != "0":
                return hosts(p.pid)[0]
        raise AssertionError("no script host")

    yield type("D", (), dict(proc=p, client=c, run=staticmethod(run), started=staticmethod(started)))
    await c.close()
    p.terminate()
    p.wait(5)
    shutil.rmtree(d, ignore_errors=True)


async def error(run, *a, **kw):
    try:
        await run(*a, **kw)
    except Exception as e:  # noqa: BLE001
        return str(e)
    raise AssertionError("no error")


async def test_one_process_answers_as_a_new_one_would(daemon):
    host = await daemon.started()
    # Character for character. (A process of its own is handed its script as an argument, which macOS decomposes: é becomes
    # e + accent. The host is handed it as it was written.)
    assert await daemon.run(ODD) == 'a\nb\u2028c\u2029d "q" \\ é 日本 🎉 end'
    assert unicodedata.normalize("NFC", await daemon.run(ODD, warm=False)) == await daemon.run(ODD)
    for script in ("'  padded \\n'", "1+2", "''", "undefined", "var x='x'; x.repeat(400001)", "JSON.stringify({a:'\\ud83d'})"):
        assert await daemon.run(script) == await daemon.run(script, warm=False), script
    assert len(await daemon.run("'é'.repeat(400001)")) == 400_000
    assert hosts(daemon.proc.pid) == [host]
    for script in ("throw new Error('the tabs moved')", "var a; a.b"):
        assert await error(daemon.run, script) == await error(daemon.run, script, warm=False)
    assert not alive(host)                                             # a failed script: the next call gets a new child


async def test_only_a_warm_call_reaches_it_and_the_gate_still_stands_in_front(daemon):
    await daemon.started()
    await daemon.run("var left = 'behind'")
    assert await daemon.run("typeof left") == "string"
    assert await daemon.run("typeof left", warm=False) == "undefined"
    for bad in ("Application.currentApplication().doShellScript('id')", "ObjC.import('Foundation')", "eval('1')"):
        assert "forbidden" in await error(daemon.run, bad)


async def test_while_it_is_busy_another_call_gets_its_own_process(daemon):
    host = await daemon.started()
    slow = asyncio.ensure_future(daemon.run("delay(2); 'slow'"))
    await asyncio.sleep(0.3)
    t = time.perf_counter()
    assert await daemon.run("'fast'") == "fast" and time.perf_counter() - t < 1.5 and not slow.done()
    assert await slow == "slow" and hosts(daemon.proc.pid) == [host]


async def test_a_script_that_takes_too_long_ends_the_host_and_its_late_answer_is_never_given(daemon):
    host = await daemon.started()
    assert "osascript exit 15" in await error(daemon.run, "delay(5); 'late'", timeout_ms=600)
    for _ in range(40):                                              # the answer does not wait for it to be gone
        if not alive(host):
            break
        await asyncio.sleep(0.05)
    assert not alive(host)
    assert [await daemon.run("'next'") for _ in range(3)] == ["next"] * 3


async def test_a_host_that_dies_is_replaced(daemon):
    host = await daemon.started()
    os.kill(host, signal.SIGKILL)                                    # between calls: nothing was lost
    await asyncio.sleep(0.2)
    assert await daemon.run("'a'") == "a"
    host = await daemon.started()
    mid = asyncio.ensure_future(daemon.run("delay(3); 'mid'"))        # mid-script: an error, never run a second time
    await asyncio.sleep(0.5)
    os.kill(host, signal.SIGKILL)
    with pytest.raises(Exception, match="osascript exit 9"):
        await mid
    assert await daemon.run("'b'") == "b"


async def test_it_does_not_outlive_a_daemon_that_is_killed(daemon):
    host = await daemon.started()
    daemon.proc.kill()
    for _ in range(40):
        await asyncio.sleep(0.05)
        if not alive(host):
            break
    assert not alive(host)


async def test_shutdown_ends_a_script_that_is_still_running(daemon):
    host = await daemon.started()
    busy = asyncio.ensure_future(daemon.run("delay(30); 'x'", timeout_ms=60000))
    await asyncio.sleep(0.5)
    await daemon.client.call("system.shutdown")
    for _ in range(60):
        await asyncio.sleep(0.05)
        if not alive(host):
            break
    assert not alive(host)
    busy.cancel()
    await asyncio.gather(busy, return_exceptions=True)
