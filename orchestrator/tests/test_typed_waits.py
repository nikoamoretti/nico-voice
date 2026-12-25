"""Typed commands do not wait for what is not there: a daemon nobody started, a Gemini that has just not answered, a library the
command never uses."""
import argparse
import asyncio
import json
import os
import socket
import subprocess
import tempfile

import pytest

import voice_os.ipc_client as ipc
import voice_os.main as M
from voice_os.config import load_config

from fakes import FakeDaemon


@pytest.fixture
def typed(tmp_path, monkeypatch):
    """A home and a socket path of its own, and a count of the tries at the socket."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("VOICEOS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="vo-"), "d.sock"))
    for name in ("GEMINI_LIVE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY", "VOICEOS_LOCAL_ONLY", "VOICEOS_OFFLINE"):
        monkeypatch.delenv(name, raising=False)
    tries = []
    check = ipc.check_socket_security

    def counted(path):
        tries.append(path)
        check(path)
    monkeypatch.setattr(ipc, "check_socket_security", counted)
    monkeypatch.setattr(M, "daemon_starting", lambda: False)
    return tries


def say(*words):
    return M.amain(argparse.Namespace(cmd="say", text_words=list(words)))


async def test_say_does_not_wait_for_a_daemon_nobody_started(typed, capsys):
    assert await say("battery") == 0
    assert len(typed) == 1
    out = capsys.readouterr()
    assert json.loads(out.out)["route"] == "tier0" and "macos-daemon not reachable" in out.err


async def test_a_socket_left_over_from_a_crash_is_no_daemon(typed):
    path = load_config().socket_path
    s = socket.socket(socket.AF_UNIX)
    s.bind(path)
    s.close()
    os.chmod(path, 0o600)
    with pytest.raises(ConnectionError):
        await M.connect_daemon(load_config(), wait=False)
    assert len(typed) == 1


async def test_a_daemon_that_is_just_starting_is_waited_for(typed, monkeypatch):
    monkeypatch.setattr(M, "daemon_starting", lambda: True)
    cfg = load_config()

    async def answer(reader, writer):
        while line := await reader.readline():
            writer.write((json.dumps({"jsonrpc": "2.0", "id": json.loads(line)["id"], "result": {"ok": True}}) + "\n").encode())
        writer.close()

    async def later():
        await asyncio.sleep(0.4)
        old = os.umask(0o177)
        try:
            return await asyncio.start_unix_server(answer, path=cfg.socket_path)
        finally:
            os.umask(old)
    up = asyncio.ensure_future(later())
    d = await M.connect_daemon(cfg, wait=False)
    assert d.connected and len(typed) > 1
    await d.close()
    (await up).close()


async def test_every_other_mode_keeps_its_tries(typed, monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(ipc.asyncio, "sleep", lambda _s: real(0))
    with pytest.raises(ConnectionError):
        await M.connect_daemon(load_config())
    assert len(typed) == 20


@pytest.mark.parametrize("found,starting", [(0, True), (1, False), (3, True), (FileNotFoundError(), True),
                                            (subprocess.TimeoutExpired("pgrep", 2), True)])
def test_only_a_clear_no_means_that_no_daemon_is_starting(monkeypatch, found, starting):
    def run(cmd, **_kw):
        if isinstance(found, Exception):
            raise found
        return subprocess.CompletedProcess(cmd, found)
    monkeypatch.setattr(M.subprocess, "run", run)
    assert M.daemon_starting() is starting


async def test_gemini_is_dialled_once_a_request_when_it_does_not_answer(cfg, tmp_path):
    class Silent:
        dials = 0

        def available(self): return True

        async def text_turn(self, _text):
            self.dials += 1
            raise TimeoutError("timed out during opening handshake")
    orch = M.build(cfg, FakeDaemon(), use_llama=False, traces_path=str(tmp_path / "t.db"), snapshot_dir=str(tmp_path / "s"), supervised=True)
    orch.tier2 = orch.tier3 = None
    orch.live = Silent()
    r = await orch.handle("what is on my screen", "text")
    assert not r.ok and "no local route matched" in r.message and orch.live.dials == 1
    await orch.handle("what is on my screen", "text")
    assert orch.live.dials == 2                                   # the next request asks again


@pytest.mark.parametrize("words,built", [("battery", 0), ("what is on my screen", 1)])
async def test_say_loads_gemini_only_for_a_request_that_may_need_it(typed, monkeypatch, words, built):
    calls = []
    monkeypatch.setattr(M, "build_live", lambda *_a: calls.append(1))
    monkeypatch.setattr(M, "Tier1Router", lambda *_a, **_k: None)
    await say(*words.split())
    assert len(calls) == built
