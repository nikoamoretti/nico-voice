"""The kill switch, the names of controls and the switches in permissions.yaml, for typed commands and cloud plans."""
import asyncio
import dataclasses
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile

import httpx
import pytest

from voice_os import main as m
from voice_os.asr.streaming_asr import SherpaASR, make_asr
from voice_os.brain.tier2_cloud import Tier2Client
from voice_os.plan import Step
from voice_os.safety.policy_gate import Action, PolicyGate, Verdict

from fakes import FakeDaemon, sse_plan

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Desk(FakeDaemon):
    def __init__(self, **kw):
        super().__init__(**kw)
        self.handlers, self.topics = {}, set()

    def on(self, topic, fn): self.handlers.setdefault(topic, []).append(fn)
    async def subscribe(self, topics): self.topics |= set(topics)

    def emit(self, topic, **params):
        if topic in self.topics:
            for fn in self.handlers.get(topic, []):
                fn(params)

    def pressed(self): return [p for n, p in self.calls if n == "ax.perform"]


def make(cfg, tmp_path, daemon, decider=None, plan=None, monkeypatch=None):
    async def no(_): return False
    o = m.build(cfg, daemon, confirm_decider=decider or no, use_llama=False, traces_path=str(tmp_path / "t.db"),
                snapshot_dir=str(tmp_path / "s"), supervised=True)
    if plan is not None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
        reply = lambda _req: httpx.Response(200, content=sse_plan(plan), headers={"content-type": "text/event-stream"})
        o.tier2 = Tier2Client(cfg.models, client=httpx.AsyncClient(transport=httpx.MockTransport(reply)))
        o.tier3 = None
    return o


@pytest.mark.parametrize("typed", [False, True], ids=["say", "text"])
async def test_the_kill_switch_stops_a_typed_command_and_refuses_the_next(cfg, tmp_path, monkeypatch, typed, capsys):
    d = Desk()
    o = make(cfg, tmp_path, d)
    ran, started = [], asyncio.Event()

    async def slow(task, res):
        ran.append(task.utterance)
        started.set()
        await asyncio.sleep(0.4)                        # the plan is being made
        ran.append("acted")
        res.ok = True
    monkeypatch.setattr(o, "_route", slow)

    async def stop():
        await started.wait()
        d.emit("system.aborted", reason="test")
    stopping = asyncio.ensure_future(stop())
    if typed:
        monkeypatch.setattr(sys, "stdin", io.StringIO("first\nsecond\nresume\nthird\nquit\n"))
        await asyncio.wait_for(m._text_loop(o), 5)
        assert ran == ["first", "third", "acted"], "the first is dropped, the second refused, and after 'resume' commands run again"
        assert "resume" in capsys.readouterr().out
    else:
        r = await asyncio.wait_for(m._typed(o, "first"), 5)
        assert ran == ["first"] and not r.ok and o.paused
    await stopping


async def press(cfg, tmp_path, monkeypatch, args, step=None, **desk):
    asked = []

    async def no(question):
        asked.append(question)
        return False
    d = Desk(**desk)
    o = make(cfg, tmp_path, d, no, {"steps": [{"id": "a", "driver": "ax", "op": "press", "args": args, **(step or {})}]}, monkeypatch)
    await o.handle("take care of the message in front")
    return asked, d.pressed()


@pytest.mark.parametrize("args,step", [({"element": "e2"}, {}), ({"element": "e2", "label": "Reload"}, {}), ({"element": "e2"}, {"label": "Reload"})])
async def test_a_cloud_plan_cannot_press_send_unasked(cfg, tmp_path, monkeypatch, args, step):
    asked, pressed = await press(cfg, tmp_path, monkeypatch, args, step)
    assert len(asked) == 1 and "Send" in asked[0] and pressed == []


@pytest.mark.parametrize("args", [{"element": "e77"}, {}, {"element": {"$ref": "z.output"}}])
async def test_a_control_nobody_can_name_is_asked_about(cfg, tmp_path, monkeypatch, args):
    steps = [{"id": "z", "driver": "cli", "cmd": ["echo", "e2"]}, {"id": "a", "driver": "ax", "op": "press", "args": args}]
    asked = []

    async def no(question):
        asked.append(question)
        return False
    d = Desk()
    o = make(cfg, tmp_path, d, no, {"steps": steps}, monkeypatch)
    await o.handle("take care of the message in front")
    assert len(asked) == 1 and d.pressed() == []


@pytest.mark.parametrize("args", [{"element": "e2"}, {"element": "e2", "label": "Reload"}])
async def test_a_control_with_no_name_on_the_screen_is_asked_about(cfg, tmp_path, monkeypatch, args):
    real = FakeDaemon.snapshot

    async def nameless(self, *a, **kw):
        w = await real(self, *a, **kw)
        return {**w, "tree": [{**el, "label": ""} if el["id"] == "e2" else el for el in w.get("tree") or []]}
    monkeypatch.setattr(FakeDaemon, "snapshot", nameless)
    asked, pressed = await press(cfg, tmp_path, monkeypatch, args)
    assert len(asked) == 1 and pressed == []


async def test_a_harmless_control_is_pressed_by_its_real_name(cfg, tmp_path, monkeypatch):
    asked, pressed = await press(cfg, tmp_path, monkeypatch, {"element": "e1"})
    assert asked == [] and pressed == [{"op": "press", "element": "e1", "expect_label": "Reload"}]


def test_ax_control_names_are_host_resolved_and_normalized():
    steps = [
        Step(id="named", driver="ax", op="press", args={"element": "e1", "label": "Send", "window_title": "model"}, label="Send"),
        Step(id="blank", driver="ax", op="press", args={"element": "e2", "label": "Send"}, label="Send"),
        Step(id="missing", driver="ax", op="press", args={"element": "e77", "label": "Reload"}, label="Reload"),
    ]
    m.Orchestrator._name_controls(steps, {"window": {"title": "Mail"}, "tree": [
        {"id": "e1", "label": "  Reload  "}, {"id": "e2", "label": " \t "},
    ]})
    assert steps[0].args == {"element": "e1", "window_title": "Mail", "label": "Reload"}
    assert steps[0].label == ""
    assert steps[1].args == {"element": "e2", "window_title": "Mail"} and steps[1].tier_hint == 2 and steps[1].label == ""
    assert steps[2].args == {"element": "e77"} and steps[2].tier_hint == 2 and steps[2].label == ""


def switched_off(cfg, name):
    flags = {**cfg.permissions["feature_flags"], name: False}
    return dataclasses.replace(cfg, permissions={**cfg.permissions, "feature_flags": flags})


def test_enable_hid_actuation_off_refuses_clicks_and_keys(cfg, ctx):
    click = Action(kind="hid", op="click", args={"x": 1, "y": 1, "target_label": "Reload"}, app="Finder")
    ctx.interactive = True
    assert PolicyGate(cfg).evaluate(click, ctx).verdict == Verdict.ALLOW
    d = PolicyGate(switched_off(cfg, "enable_hid_actuation")).evaluate(click, ctx)
    assert d.verdict == Verdict.DENY and "enable_hid_actuation" in d.reasons[0]


async def test_enable_cloud_tier2_off_makes_no_cloud_plan(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert make(cfg, tmp_path, None).tier2.available()
    assert not make(switched_off(cfg, "enable_cloud_tier2"), tmp_path, None).tier2.available()


def test_enable_deepgram_off_keeps_speech_on_the_mac(cfg, monkeypatch):
    monkeypatch.setenv(cfg.models["asr"]["cloud"]["env_key"], "test")
    assert not isinstance(make_asr(cfg.models, cfg.speech_stays_here), SherpaASR)
    assert isinstance(make_asr(cfg.models, switched_off(cfg, "enable_deepgram").speech_stays_here), SherpaASR)


@pytest.mark.parametrize("name", ["GEMINI_LIVE_API_KEY", "GEMINI_API_KEY"])
def test_a_key_set_in_the_shell_reaches_the_background_service(tmp_path, name):
    """voiceos-ctl.sh with a pretend launchctl that starts the orchestrator script as launchd does: without the shell's variables."""
    home, bin_ = tmp_path / "home", tmp_path / "bin"
    root = tmp_path / "root"
    for p in (home, bin_, root / "scripts", root / "orchestrator", root / "macos-daemon/.build/out/Products/Release"):
        p.mkdir(parents=True)
    for s in ("voiceos-ctl.sh", "start-orchestrator.sh"):
        (root / "scripts" / s).write_text(open(os.path.join(ROOT, "scripts", s)).read())
        (root / "scripts" / s).chmod(0o755)

    def tool(path, body):
        path.write_text("#!/bin/bash\n" + body)
        path.chmod(0o755)
    tool(root / "macos-daemon/.build/out/Products/Release/voiceos-daemon", "exit 0\n")
    sock_dir = tempfile.mkdtemp(prefix="vos", dir="/tmp")           # a socket's path has to be short
    sock = os.path.join(sock_dir, "d.sock")
    # The scripts put ~/.local/bin first on the PATH, which is where the pretend tools go.
    local = home / ".local/bin"
    local.mkdir(parents=True)
    tool(local / "launchctl", f'''[ "$1" = bootstrap ] || exit 0
case "$3" in
  *daemon.plist) {sys.executable} "{tmp_path}/daemon.py" >/dev/null 2>&1 & ;;
  *) ls -l "{home}/.voice-os" > "{tmp_path}/modes"; cat "$3" > "{tmp_path}/plist"
     env -i HOME="{home}" VOICEOS_SOCKET="{sock}" "{root}/scripts/start-orchestrator.sh" > "{tmp_path}/log" 2>&1 & ;;
esac
''')
    tool(local / "uv", f'printf %s "${{GEMINI_LIVE_API_KEY:-none}}" > "{tmp_path}/got.tmp"; mv "{tmp_path}/got.tmp" "{tmp_path}/got"\n')
    tool(local / "key", "exit 1\n")
    (tmp_path / "daemon.py").write_text(f'''
import json, os, socket
s = socket.socket(socket.AF_UNIX); s.bind({sock!r}); s.listen(); s.settimeout(20)
while True:
    c, _ = s.accept()
    c.recv(4096)
    state = "standby" if os.path.exists({str(tmp_path / "got")!r}) else "disconnected"
    c.sendall((json.dumps({{"id": 1, "result": {{"menubar_state": state}}}}, separators=(",", ":")) + "\\n").encode()); c.close()
    if state == "standby": break
''')
    secret = "test-key-not-real"
    try:
        r = subprocess.run([str(root / "scripts/voiceos-ctl.sh"), "start"], capture_output=True, text=True, timeout=40,
                           env={"HOME": str(home), "PATH": "/usr/bin:/bin", "VOICEOS_SOCKET": sock, name: secret})
    finally:
        shutil.rmtree(sock_dir)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "got").read_text() == secret
    assert "prw-------" in (tmp_path / "modes").read_text(), "handed over through a pipe only this user can open"
    assert not [p for p in (home / ".voice-os").iterdir() if stat.S_ISFIFO(p.stat().st_mode)], "and gone afterwards"
    for f in ("plist", "log"):
        assert secret not in (tmp_path / f).read_text()


async def test_abort_blocks_already_queued_text_before_cleanup_runs(cfg, tmp_path, monkeypatch):
    desk = Desk()
    orch = make(cfg, tmp_path, desk)
    await m._obey_kill_switch(orch)
    acted = []

    async def record(task, result):
        acted.append(task.utterance)

    monkeypatch.setattr(orch, "_route", record)
    tid = orch.submit("queued", "text")
    desk.emit("system.aborted", reason="test")
    paused_at_return = orch.paused
    await asyncio.gather(orch.tasks[tid], return_exceptions=True)
    assert paused_at_return and not acted
    assert not (await m._run_typed(orch, "next")).ok
    assert not acted
