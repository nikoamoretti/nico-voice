"""run_desktop_task: the Computer Use worker loop against a scripted Interactions API, the fake daemon and the real gate.
Nothing reaches the network or the screen; every action is a hid Step through Orchestrator.run_step."""
import asyncio
import base64
import json
from types import SimpleNamespace as NS

import pytest

from voice_os.live.computer_use_worker import (ComputerUseSettings, ComputerUseWorker, cu_to_points, normalize_cu_hotkey,
                                               normalize_cu_key, scroll_deltas)
from voice_os.live.coord_mapper import DisplayGeometry
from voice_os.live.tools import TOOL_SPECS, UI_MUTATING, execute_tool
from voice_os.main import TaskRun

from fakes import FakeDaemon, frame_meta
from live_fakes import cancellation, server, tool_call
from skydive_rig import make_rig, spin

def _jpeg(color=(200, 210, 220)):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 40), color).save(buf, "JPEG", quality=70)
    return base64.b64encode(buf.getvalue()).decode()


FRAME = _jpeg()                                  # a real JPEG: follow-ups are re-encoded as PNG


class Screen(FakeDaemon):
    """FakeDaemon whose screenshots are real JPEGs (on the display of `meta`, when given)."""
    def __init__(self, *a, display=None, **kw):
        super().__init__(*a, **kw)
        self.display = display

    async def call(self, method, timeout=10.0, **params):
        if method == "screen.capture_frame":
            self.calls.append((method, params))
            m = frame_meta("same", display=self.display)
            m["jpeg_b64"] = FRAME
            return m
        return await super().call(method, timeout=timeout, **params)
RELOAD = (21, 22)                                # 0..999 over the 1440x900 frame -> (30.25, 19.8), inside "Reload"
SEND = (375, 461)                                # -> (540.17, 414.85), inside "Send"


def fcall(name, id, **arguments):
    return NS(type="function_call", id=id, name=name, arguments=arguments)


def said(text):
    return NS(type="model_output", content=[NS(type="text", text=text)])


class Script:
    """Interactions API stand-in: answers in order and keeps every request."""
    def __init__(self, *turns):
        self.turns, self.requests = list(turns), []

    async def __call__(self, **kw):
        self.requests.append(kw)
        turn = self.turns.pop(0)
        if callable(turn):
            return await turn()
        return NS(id=f"i{len(self.requests)}", status="completed" if not any(s.type == "function_call" for s in turn)
                  else "requires_action", steps=turn)


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    def make(display=None, front="Google Chrome", title="Example Domain", daemon=None, **kw):
        return make_rig(cfg, tmp_path, monkeypatch, daemon=daemon or Screen(front=front, title=title, display=display),
                        front=front, title=title, **kw)
    return make


def worker(r, script, **settings):
    async def no_wait(_s):
        await asyncio.sleep(0)
    w = ComputerUseWorker(ComputerUseSettings(post_step_settle_ms=0, **settings), r.orch, r.daemon, r.mgr.router,
                          interactions_create=script, sleep=no_wait)
    r.mgr.router.computer_use = w
    return w


def of(daemon, method):
    return [p for m, p in daemon.calls if m == method]


def hid(daemon):
    return [(m, p) for m, p in daemon.calls if m.startswith("hid.")]


def results(request):
    """The function_result blocks of one follow-up request, with their JSON decoded."""
    out = []
    for item in request["input"]:
        assert item["type"] == "function_result"
        text, image = item["result"]
        out.append((item["name"], item["call_id"], json.loads(text["text"]), image))
    return out


async def run(r, goal="fill in the form", utterance=None, **args):
    t = r.orch.new_task("cu", utterance or goal)
    res = await execute_tool(r.mgr.router, t, "run_desktop_task", {"goal": goal, **args}, "call-1")
    await spin()
    return t, res


def test_the_tool_is_declared_mutating_and_needs_a_goal():
    spec = next(t for t in TOOL_SPECS if t["name"] == "run_desktop_task")
    assert spec["required"] == ["goal"] and spec["properties"]["max_steps"]["type"] == "integer"
    assert "Do NOT use for simple 1-step" in spec["description"]
    assert "run_desktop_task" in UI_MUTATING


async def test_multi_step_happy_path_chains_interactions_and_maps_coordinates(rig):
    r = rig()
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1], intent="Reload the page")],
                    [fcall("type", "c2", text="hello world")],
                    [fcall("hotkey", "c3", keys=["Meta", "l"])],
                    [said("Reloaded and typed it.")])
    worker(r, script)
    t, res = await run(r)
    assert res.ok and res.mutated and res.refresh
    assert res.output.startswith("Reloaded and typed it.") and "3 actions" in res.output

    first = script.requests[0]
    assert "previous_interaction_id" not in first
    assert first["model"] == "gemini-4-hydrogen"
    assert first["tools"] == [{"type": "computer_use", "environment": "desktop", "enable_prompt_injection_detection": True}]
    text, image = first["input"]
    assert text["type"] == "text" and "fill in the form" in text["text"]
    assert image == {"type": "image", "data": FRAME, "mime_type": "image/jpeg"}
    assert [q.get("previous_interaction_id") for q in script.requests[1:]] == ["i1", "i2", "i3"]

    (name, call_id, body, img), = results(script.requests[1])
    assert (name, call_id, body) == ("click", "c1", {"status": "ok"})
    assert img["type"] == "image" and img["mime_type"] == "image/png" and base64.b64decode(img["data"])[:8] == b"\x89PNG\r\n\x1a\n"
    assert results(script.requests[3])[0][:3] == ("hotkey", "c3", {"status": "ok"})

    calls = hid(r.daemon)
    assert [m for m, _ in calls] == ["hid.click", "hid.type", "hid.hotkey"]
    assert (calls[0][1]["x"], calls[0][1]["y"], calls[0][1]["button"], calls[0][1]["clicks"]) == (30.25, 19.8, "left", 1)
    assert "target_label" not in calls[0][1]                       # host-only fields never reach the daemon
    assert calls[1][1]["text"] == "hello world" and calls[2][1]["keys"] == "cmd+l"
    assert t.decisions and all(d.verdict.name != "DENY" for d in t.decisions.values())    # every one went through the gate

    assert ("Step 1/12", "running", "ACTING", "Reload the page") in r.daemon.huds
    assert ("Step 3/12", "running", "ACTING", "hotkey") in r.daemon.huds
    (mark,) = of(r.daemon, "overlay.highlight")                    # only the coordinate action is marked
    assert (mark["x1"], mark["y1"], mark["x2"], mark["y2"]) == (14.25, 3.8, 46.25, 35.8)
    assert mark["color"] == "teal" and mark["duration_s"] == 1.2
    assert len(of(r.daemon, "overlay.clear")) == 1
    caps = of(r.daemon, "screen.capture_frame")
    assert len(caps) == 4 and all(c["only_if_changed"] is False and c["shows_cursor"] is True for c in caps)


async def test_coordinates_follow_the_display_of_the_latest_screenshot(rig):
    r = rig(display={"x": -1920, "y": -180, "width": 1920, "height": 1080, "scale": 1.0})
    script = Script([fcall("double_click", "c1", x=999, y=0)], [said("done")])
    worker(r, script)
    _, res = await run(r)
    assert res.ok
    (_, p), = hid(r.daemon)
    assert (p["x"], p["y"], p["clicks"]) == (-1.0, -180.0, 2)
    assert r.mgr.router.geometry == DisplayGeometry(-1920, -180, 1920, 1080, 1.0)


async def test_model_confirmation_approved_runs_it_and_acknowledges(rig):
    asked = []

    async def yes(diff):
        asked.append(diff)
        return True
    r = rig(decider=yes)
    sd = {"decision": "require_confirmation", "explanation": "This reloads a page with a half-filled form."}
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1], safety_decision=sd)], [said("Reloaded.")])
    worker(r, script)
    t, res = await run(r)
    assert res.ok
    assert len(asked) == 1 and "half-filled form" in asked[0]
    assert [m for m, _ in hid(r.daemon)] == ["hid.click"]
    assert "safety_decision" not in hid(r.daemon)[0][1]
    assert results(script.requests[1])[0][2] == {"status": "ok", "safety_acknowledgement": True}
    assert t.confirmations == 1


async def test_model_confirmation_declined_stops_without_acting(rig):
    r = rig()                                                       # the rig's confirmer says no
    sd = {"decision": "require_confirmation", "explanation": "About to submit the order."}
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1], safety_decision=sd)], [said("never reached")])
    worker(r, script)
    t, res = await run(r)
    assert not res.ok and res.error == "declined by user"
    assert t.declined is True
    assert hid(r.daemon) == [] and len(script.requests) == 1          # nothing clicked, and the model is not asked again
    assert len(r.asked) == 1 and "submit the order" in r.asked[0]
    assert len(of(r.daemon, "overlay.clear")) == 1


async def test_blocked_by_the_model_never_reaches_the_gate(rig, monkeypatch):
    r = rig()
    stepped = []
    real = r.orch.run_step

    async def spy(*a, **kw):
        stepped.append(a)
        return await real(*a, **kw)
    monkeypatch.setattr(r.orch, "run_step", spy)
    sd = {"decision": "blocked", "explanation": "Transferring money."}
    script = Script([fcall("click", "c1", x=SEND[0], y=SEND[1], safety_decision=sd)], [said("never reached")])
    worker(r, script)
    _, res = await run(r)
    assert not res.ok and "blocked" in res.error and "Transferring money" in res.error
    assert stepped == [] and hid(r.daemon) == [] and r.asked == []
    assert len(script.requests) == 1


async def test_host_gate_asks_for_send_even_when_the_model_does_not(rig):
    r = rig()                                                       # declines
    script = Script([fcall("click", "c1", x=SEND[0], y=SEND[1], intent="press the blue button")],
                    [fcall("click", "c2", x=SEND[0], y=SEND[1])], [said("Sent.")])
    worker(r, script)
    t, res = await run(r)
    assert not res.ok and res.error.startswith("declined by user")
    assert len(r.asked) == 1 and "Send" in r.asked[0]               # the host's label, not the model's description
    assert hid(r.daemon) == [] and len(script.requests) == 1        # halted at once: no second try
    assert t.declined is True


async def test_one_question_when_both_the_model_and_the_gate_would_ask(rig):
    asked = []

    async def yes(diff):
        asked.append(diff)
        return True
    r = rig(decider=yes)
    sd = {"decision": "require_confirmation", "explanation": "This sends the message."}
    script = Script([fcall("click", "c1", x=SEND[0], y=SEND[1], safety_decision=sd)], [said("Sent.")])
    worker(r, script)
    _, res = await run(r)
    assert res.ok and len(asked) == 1 and "Send" in asked[0]
    assert [m for m, _ in hid(r.daemon)] == ["hid.click"]
    assert results(script.requests[1])[0][2]["safety_acknowledgement"] is True


async def test_a_denied_app_ends_the_task(rig):
    r = rig(front="1Password", title="Vault")
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1])], [said("never reached")])
    worker(r, script)
    _, res = await run(r)
    assert not res.ok and "denied" in res.error
    assert hid(r.daemon) == [] and len(script.requests) == 1


async def test_should_stop_after_step_one_stops_before_step_two(rig):
    stop = {"now": False}

    class Daemon(Screen):
        async def call(self, method, timeout=10.0, **params):
            if method == "hid.click":
                stop["now"] = True
            return await super().call(method, timeout=timeout, **params)
    r = rig(daemon=Daemon())
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1])], [fcall("click", "c2", x=RELOAD[0], y=RELOAD[1])],
                    [said("done")])
    w = worker(r, script)
    t = r.orch.new_task("cu", "reload twice")
    res = await w.run(t, "reload twice", should_stop=lambda: stop["now"])
    await spin()
    assert not res.ok and res.error == "cancelled: stopped by user" and res.mutated
    assert len(hid(r.daemon)) == 1 and len(script.requests) == 1
    assert len(of(r.daemon, "overlay.clear")) == 1


async def test_cancelling_the_await_clears_the_overlay(rig):
    r = rig()
    hang = asyncio.Event()

    async def forever():
        await hang.wait()
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1])], forever)
    worker(r, script)
    t = r.orch.new_task("cu", "do it")
    job = asyncio.ensure_future(execute_tool(r.mgr.router, t, "run_desktop_task", {"goal": "do it"}, "x"))
    await spin()
    assert len(script.requests) == 2 and of(r.daemon, "overlay.clear") == []
    job.cancel()
    await asyncio.gather(job, return_exceptions=True)
    assert job.cancelled()
    assert len(of(r.daemon, "overlay.clear")) == 1


async def test_taking_the_mouse_cancels_a_running_desktop_task(rig):
    r = rig()
    hang = asyncio.Event()

    async def forever():
        await hang.wait()
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1])], forever)
    worker(r, script)
    assert await r.mgr.start_session()
    await spin()
    s = r.conn.sessions[0]
    s.push(server(input_text="fill in the signup form", status="IN_PROGRESS"))
    s.push(tool_call("run_desktop_task", {"goal": "fill in the signup form"}, id="d1")); await spin(150)
    assert len(script.requests) == 2 and r.mgr._exec is not None
    clears = len(of(r.daemon, "overlay.clear"))
    r.orch.on_user_takeover({"reason": "mouse-move"}); await spin(150)
    assert r.mgr._exec is None
    assert len(of(r.daemon, "overlay.clear")) > clears
    assert s.responses()[-1].response["ok"] is False
    assert len(hid(r.daemon)) == 1
    await r.mgr.stop_session()


async def test_talking_over_a_desktop_task_cancels_it_at_once(rig):
    r = rig()
    hang = asyncio.Event()

    async def forever():
        await hang.wait()
    script = Script([fcall("click", "c1", x=RELOAD[0], y=RELOAD[1])], forever)
    worker(r, script)
    assert await r.mgr.start_session()
    await spin()
    s = r.conn.sessions[0]
    s.push(server(input_text="fill in the form", status="IN_PROGRESS"))
    s.push(tool_call("run_desktop_task", {"goal": "fill in the form"}, id="d2")); await spin(150)
    assert r.mgr._exec is not None
    s.push(cancellation("d2")); await spin(150)
    assert r.mgr._exec is None
    assert of(r.daemon, "overlay.clear")
    await r.mgr.stop_session()


def test_key_names_and_hotkeys_normalise_to_the_daemon_spelling():
    assert normalize_cu_hotkey("Control_L+Shift+T") == "ctrl+shift+t"
    assert normalize_cu_hotkey("Meta+l") == "cmd+l"
    assert normalize_cu_hotkey(["Super_L", "Shift_L", "ArrowDown"]) == "cmd+shift+down"
    assert normalize_cu_hotkey("+") == "+"                    # a lone plus is a key, not a separator
    assert [normalize_cu_key(k) for k in ("ArrowDown", "BackSpace", "Return", "Enter", "Escape", "Delete", "Tab", "space",
                                          "Page_Up", "PageDown", "Home", "End", "F5", "F12", "Option", "Command", "A")] == \
        ["down", "backspace", "return", "return", "esc", "forwarddelete", "tab", "space", "pageup", "pagedown", "home", "end",
         "f5", "f12", "alt", "cmd", "a"]


def test_scroll_directions_become_wheel_deltas():
    assert scroll_deltas("down") == (0, -400)
    assert scroll_deltas("up", 250) == (0, 250)
    assert scroll_deltas("right", 300) == (-300, 0)
    assert scroll_deltas("left", 300) == (300, 0)
    assert scroll_deltas("down", 99999) == (0, -2000)
    assert scroll_deltas("sideways") is None


def test_points_are_clamped_to_the_display():
    g = DisplayGeometry(0, 0, 1440, 900, 2.0)
    assert cu_to_points(g, 0, 0) == (0.0, 0.0)
    assert cu_to_points(g, 999, 999) == (1439.0, 899.0)
    assert cu_to_points(g, -5, 5000) == (0.0, 899.0)
    with pytest.raises(ValueError):
        cu_to_points(g, float("nan"), 1)


async def test_keys_and_scroll_reach_the_daemon_normalised(rig):
    r = rig()
    script = Script([fcall("press_key", "c1", key="ArrowDown")],
                    [fcall("hotkey", "c2", keys="Control_L+Shift+T")],
                    [fcall("scroll", "c3", x=500, y=500, direction="down", magnitude_in_pixels=600)],
                    [fcall("hotkey", "c4", keys="cmd+shift")],
                    [fcall("middle_click", "c5", x=1, y=1)],
                    [said("ok")])
    worker(r, script)
    _, res = await run(r)
    assert res.ok
    sent = hid(r.daemon)
    assert [p.get("keys") for m, p in sent if m == "hid.hotkey"] == ["down", "ctrl+shift+t"]
    (scroll,) = [p for m, p in sent if m == "hid.scroll"]
    assert (scroll["dy"], scroll["dx"]) == (-600, 0)
    assert results(script.requests[4])[0][2]["status"] == "error"           # no key: told, not sent
    assert "not supported" in results(script.requests[5])[0][2]["error"]


async def test_max_steps_cap_stops_with_a_partial_summary(rig):
    r = rig()
    turns = [[fcall("press_key", f"c{i}", key="Tab")] for i in range(10)]
    script = Script(*turns)
    worker(r, script)
    t, res = await run(r, max_steps=3)
    assert not res.ok and res.mutated
    assert "3-action limit" in res.error and "did 3 actions" in res.error
    assert len(hid(r.daemon)) == 3 and len(script.requests) == 4
    assert len(of(r.daemon, "overlay.clear")) == 1


async def test_max_steps_is_bounded_by_the_hard_limit(rig):
    r = rig()
    script = Script(*[[fcall("wait", f"w{i}", seconds=9)] for i in range(30)])
    worker(r, script, hard_max_steps=5)
    _, res = await run(r, max_steps=500)
    assert not res.ok and "5-action limit" in res.error and len(script.requests) == 6


async def test_wait_take_screenshot_and_move_touch_nothing(rig):
    r = rig()
    script = Script([fcall("wait", "w1", seconds=60)], [fcall("take_screenshot", "s1")], [fcall("move", "m1", x=500, y=500)],
                    [said("looked")])
    w = worker(r, script)
    slept = []

    async def sleep(s):
        slept.append(s)
    w.sleep = sleep
    _, res = await run(r)
    assert res.ok and hid(r.daemon) == []
    assert slept == [3.0]
    (move,) = of(r.daemon, "cursor.move")
    assert (move["x"], move["y"]) == cu_to_points(DisplayGeometry(0, 0, 1440, 900), 500, 500)


async def test_refusals_before_any_call(rig, monkeypatch):
    r = rig()
    script = Script([said("x")])
    w = worker(r, script)
    _, res = await run(r, goal="   ")
    assert not res.ok and "goal" in res.error
    r.orch.paused = True
    _, res = await run(r)
    assert not res.ok and res.error.startswith("cancelled")
    r.orch.paused = False
    r.mgr.router.computer_use = None
    _, res = await run(r)
    assert not res.ok and "not available" in res.error
    assert script.requests == []
    for env in ComputerUseSettings().key_envs:
        monkeypatch.delenv(env, raising=False)
    plain = ComputerUseWorker(ComputerUseSettings(), r.orch, r.daemon, r.mgr.router)
    assert not plain.available()
    res = await plain.run(TaskRun("k", "x"), "do something")
    assert not res.ok and "API key" in res.error


async def test_api_failure_is_reported_not_raised(rig):
    r = rig()

    async def boom():
        raise RuntimeError("404 model not found")
    script = Script([fcall("press_key", "c1", key="Tab")], boom)
    worker(r, script)
    _, res = await run(r)
    assert not res.ok and "404 model not found" in res.error and "did 1 action" in res.error and res.mutated


async def test_a_used_up_limit_is_said_plainly_and_points_to_the_other_tools(rig):
    """The free tier allows 20 desktop-model requests a day. "close this" then has to go through close_tab or a hotkey."""
    class RateLimitError(Exception):
        status_code = 429

    async def spent():
        raise RateLimitError("Error code: 429 - {'error': {'message': 'Rate limit exceeded for model gemini-4-hydrogen "
                             "(limit: 20 requests per day on Free Tier). Please retry in 13h57m36s'}}")
    r = rig()
    worker(r, Script(spent))
    _, res = await run(r)
    assert not res.ok and not res.mutated
    assert "limit" in res.error and "other tools" in res.error and "Error code" not in res.error


async def test_a_model_that_never_answers_is_given_up_and_left_alone_for_a_while(rig):
    """22 Dec 2026: with the day's requests used up Google left them hanging, so "find the monkey thread" was 90 s of silence."""
    r = rig()

    async def hang():
        await asyncio.sleep(60)
    script = Script(hang, [said("done")])
    w = worker(r, script, answer_timeout_seconds=0.05)
    now = [1000.0]
    w.clock = lambda: now[0]
    _, res = await run(r)
    assert not res.ok and "not answering" in res.error and "other tools" in res.error
    _, res = await run(r)
    assert not res.ok and "other tools" in res.error and len(script.requests) == 1      # at once, without asking again
    now[0] += 601
    _, res = await run(r)
    assert res.ok and len(script.requests) == 2


async def test_a_used_up_limit_also_stops_the_asking(rig):
    class RateLimitError(Exception):
        status_code = 429

    async def spent():
        raise RateLimitError("limit: 20 requests per day")
    r = rig()
    script = Script(spent, [said("done")])
    worker(r, script)
    await run(r)
    _, res = await run(r)
    assert not res.ok and len(script.requests) == 1


def test_a_refusal_is_not_hidden_behind_the_library_retries(cfg, monkeypatch):
    """The library tries five times over 6 to 7 s before it reports a 429 or 503."""
    from google import genai
    seen = {}

    class Client:
        def __init__(self, **kw):
            seen.update(kw)
            self.aio = type("A", (), {"interactions": type("I", (), {"create": None})})
    monkeypatch.setattr(genai, "Client", Client)
    w = ComputerUseWorker(ComputerUseSettings.from_config(cfg.models), None, None, None)
    monkeypatch.setattr(w, "api_key", lambda: "k")
    w._interactions()
    assert seen["http_options"].retry_options.attempts == 2


def test_settings_from_config(monkeypatch):
    monkeypatch.delenv("VOICE_OS_CU_MODEL", raising=False)
    s = ComputerUseSettings.from_config({"computer_use": {"model": "m1", "default_max_steps": 40, "hard_max_steps": 20,
                                                          "timeout_seconds": "nope", "api_version": None},
                                         "live": {"key_envs": ["A_KEY"]}})
    assert (s.model, s.default_max_steps, s.hard_max_steps, s.timeout_seconds, s.api_version, s.key_envs) == \
        ("m1", 20, 20, 90.0, None, ("A_KEY",))
    monkeypatch.setenv("VOICE_OS_CU_MODEL", "m2")
    assert ComputerUseSettings.from_config({}).model == "m2"


def test_the_shipped_config_builds_a_worker(cfg):
    s = ComputerUseSettings.from_config(cfg.models)
    assert s.enabled and s.model and s.default_max_steps == 12 and s.hard_max_steps == 20 and s.post_step_settle_ms == 450
