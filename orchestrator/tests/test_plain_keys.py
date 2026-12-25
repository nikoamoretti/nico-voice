"""Typing and hotkeys that press no button do not read the controls of the front app (40 to 150 ms) just to learn which one has the
keyboard focus. Whether that name matters is the gate's to say (`PolicyGate.focus_matters`), next to the code that reads it, and
whenever it might, or a question may come up, everything is read as before. The count of tree reads is the cost."""
import random
import re
from pathlib import Path

import pytest

from voice_os.live.tools import execute_tool
from voice_os.safety import policy_gate
from voice_os.safety.policy_gate import ENTER_KEYS, PLAIN_KEYS, Action, PolicyGate, TaskContext, Verdict, norm_hotkey

from fakes import FakeDaemon
from skydive_rig import make_rig

BUTTON = {"id": "e1", "role": "AXButton", "label": "Reply to all", "enabled": True, "focused": True, "frame": [1, 1, 9, 9]}


class Reads(FakeDaemon):
    """Says which reads were asked of it, and gives the controls only to who asks for them."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.reads: list[tuple[bool, bool]] = []                # (tree, fresh)
        self.remembered = None
        self.fails = 0

    def cached_snapshot(self, _age=0.5): return self.remembered

    async def snapshot(self, include_tree=True, fresh=False):
        self.reads.append((include_tree, fresh))
        if self.fails:
            self.fails -= 1
            raise ConnectionError("not now")
        return {k: v for k, v in self.snap().items() if include_tree or k != "tree"}

    def trees(self): return [fresh for tree, fresh in self.reads if tree]


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    def make(**kw):
        kw.setdefault("tree", [BUTTON])
        kw.setdefault("front", "Notes")
        supervised = kw.pop("supervised", True)
        return make_rig(cfg, tmp_path, monkeypatch, daemon=Reads(**kw), supervised=supervised)
    return make


async def run(r, name, args, said="please do it", taint=None):
    task = r.orch.new_task("t", said)
    if taint:
        task.ctx.mark_tainted("a page about nothing in particular", taint)
    res = await execute_tool(r.mgr.router, task, name, args, "c1")
    return res, task, [(m, p) for m, p in r.daemon.calls if m.startswith("hid.")]


@pytest.mark.parametrize("name,args", [("press_hotkey", {"keys": "cmd+t"}), ("press_hotkey", {"keys": "esc"}),
                                       ("press_hotkey", {"keys": "Command+Shift+T"}), ("type_text", {"text": "hello"}),
                                       ("type_text", {"text": "hello", "press_enter": False})])
async def test_a_key_that_presses_no_button_reads_no_controls(rig, name, args):
    r = rig()
    res, _, hid = await run(r, name, args)
    assert res.ok and len(hid) == 1 and r.asked == []
    assert r.daemon.reads == [(False, False)]                   # the app in front and its window, once; `fresh` would walk the controls


@pytest.mark.parametrize("name,args", [("press_hotkey", {"keys": k}) for k in ("return", "Enter", "cmd+return", "return+cmd", "space", "shift+space", "fn+space")]
                         + [("type_text", {"text": "a", "press_enter": True}), ("type_text", {"text": "a\nb"}), ("type_text", {"text": "a\r"})])
async def test_a_key_that_presses_the_focused_button_reads_them_as_before(rig, name, args):
    r = rig()
    await run(r, name, args)
    assert r.daemon.reads[0] == (True, True) and r.daemon.trees() == [True]


@pytest.mark.parametrize("keys", ["cmd", "", "cmd+f99", "numpadenter", "cmd++", "cmd+space"])
async def test_a_key_not_known_as_harmless_reads_them(rig, keys):
    r = rig()
    await run(r, "press_hotkey", {"keys": keys})
    assert r.daemon.trees() == [True]


@pytest.mark.parametrize("name,args", [("press_hotkey", {"keys": "cmd+t"}), ("type_text", {"text": "hello"})])
async def test_in_doubt_they_are_read(rig, name, args):
    for how in ({"taint": "web_page"}, {"supervised": False}):
        r = rig(supervised=how.pop("supervised", True))
        await run(r, name, args, **how)
        assert r.daemon.trees() == [True], how
    r = rig(front="")                                           # nobody knows what is in front
    res, _, hid = await run(r, name, args)
    assert r.daemon.trees()[0] is True and not res.ok and hid == []


@pytest.mark.parametrize("front,name,args,taint", [
    ("Notes", "press_hotkey", {"keys": "cmd+q"}, None), ("Terminal", "press_hotkey", {"keys": "cmd+v"}, None),
    ("Terminal", "type_text", {"text": "rm -rf build"}, None), ("Google Chrome", "type_text", {"text": "something it read"}, "web_page")])
async def test_a_question_still_names_the_button_that_has_the_focus(rig, front, name, args, taint):
    r = rig(front=front)
    _, task, hid = await run(r, name, args, taint=taint)
    assert task.declined and hid == [] and r.daemon.trees() == [True]
    assert "focused_button = Reply to all" in r.asked[0]


async def test_the_app_in_front_is_never_the_remembered_one(rig):
    """The remembered picture of the desktop is up to 0.3 s old: a password store may have come forward since."""
    r = rig(front="Passwords")
    r.daemon.remembered = {"frontmost": {"name": "Notes"}, "window": {"title": "Shopping"}}
    res, task, hid = await run(r, "type_text", {"text": "hello"})
    assert not res.ok and task.denied and hid == []


async def test_if_the_short_read_fails_everything_is_read_as_before(rig):
    r = rig()
    r.daemon.fails = 1
    res, _, hid = await run(r, "press_hotkey", {"keys": "cmd+t"})
    assert res.ok and len(hid) == 1 and r.daemon.trees() == [True]


async def test_taint_that_comes_while_the_short_read_is_out_counts(rig):
    r = rig()
    task, snapshot = r.orch.new_task("t", "please"), r.daemon.snapshot

    async def slow(include_tree=True, fresh=False):
        task.ctx.mark_tainted("a page about nothing in particular", "web_page")
        return await snapshot(include_tree, fresh)
    r.daemon.snapshot = slow
    await execute_tool(r.mgr.router, task, "press_hotkey", {"keys": "cmd+t"}, "c1")
    assert r.daemon.trees() == [True]


# -- the gate's own word for it ------------------------------------------------------------------------
KEYS = ["return", "enter", "space", "tab", "esc", "t", "q", "v", "w", "delete", "down", "f5", "x+q", "return+a", "f99", ""]
MODS = ["cmd", "command", "shift", "alt", "ctrl", "fn"]
TEXTS = ["hello", "a\nb", "x\r", "ls", "rm -rf build", "javascript:alert(1)", "~/.ssh/id_rsa", "Send the report", ""]
APPS = ["Notes", "Google Chrome", "Terminal", "Mail", "Claude", "Passwords", None]
NAMES = ["", "Send", "Delete account", "Reply", "OK", "Pay now", "Envoyer le message"]


def random_case(rnd):
    if rnd.random() < 0.5:
        op, args = "hotkey", {"keys": "+".join(rnd.sample(MODS, rnd.randrange(3)) + [rnd.choice(KEYS)])}
    else:
        op, args = "type", {"text": rnd.choice(TEXTS), "press_enter": rnd.random() < 0.2}
    ctx = TaskContext("t", rnd.choice(["hello", "delete the account", "send the report", ""]), interactive=rnd.random() < 0.8)
    if rnd.random() < 0.3:
        ctx.mark_tainted("Reply to this: Delete account, Send the report", rnd.choice(["web_page", "screen_frame", "ref"]))
    args["window_title"] = rnd.choice(["", "Inbox", "Checkout"])
    return op, args, rnd.choice(APPS), ctx


def differences(gate, n=6000):
    """Cases where the gate said the focused button does not matter, and its name changed the answer or the question."""
    rnd, wrong, skipped = random.Random(3), 0, 0
    for _ in range(n):
        op, args, app, ctx = random_case(rnd)
        unread = Action(kind="hid", op=op, args={**args, "focused_button": ""}, app=app, declared_tier=1)
        if gate.focus_matters(unread, ctx):
            continue
        skipped += 1
        read = Action(kind="hid", op=op, args={**args, "focused_button": rnd.choice(NAMES)}, app=app, declared_tier=1)
        wrong += gate.evaluate(read, ctx) != gate.evaluate(unread, ctx)
    assert skipped > n / 20
    return wrong


def test_where_it_does_not_matter_no_name_changes_the_answer(gate):
    assert differences(gate) == 0


@pytest.mark.parametrize("fault", ["return", "taint", "question"])
def test_that_comparison_sees_a_wrong_rule(gate, monkeypatch, fault):
    real = PolicyGate.focus_matters

    def careless(self, a, ctx):
        if fault == "return" and policy_gate.presses_focus(a.op, a.args):
            return False
        if fault == "taint" and ctx.context_tainted:
            return False
        if fault == "question" and self.evaluate(a, ctx).verdict != Verdict.ALLOW:
            return False
        return real(self, a, ctx)
    monkeypatch.setattr(PolicyGate, "focus_matters", careless)
    assert differences(gate) > 0


def test_the_daemon_has_no_other_key_for_return_or_space():
    """A name the daemon learns for Return would press a button the gate was never told of."""
    swift = (Path(__file__).resolve().parents[2] / "macos-daemon/Sources/VoiceOSDaemon/Actuation/HIDActuator.swift").read_text()
    table = swift[swift.index("static let keycodes"):swift.index("static func parseHotkey")]
    codes = {k.replace("\\\\", "\\"): int(v) for k, v in re.findall(r'"([^"]+)": (\d+)', table)}
    assert len(codes) > 60
    pressing = {k for k, v in codes.items() if v in (36, 49, 52, 76)}        # Return, space, and the two Enters
    assert pressing == ENTER_KEYS | {"space"}
    assert {next(iter(norm_hotkey(k))) for k in codes} - pressing == PLAIN_KEYS
