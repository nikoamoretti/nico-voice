"""highlight_screen and the overlay: 0..1000 -> screen points on any display, refusals, and clearing on stop and takeover.
Gemini and the daemon are fakes; nothing is drawn."""
import pytest

from voice_os.live.coord_mapper import DisplayGeometry
from voice_os.live.tools import TOOL_SPECS, UI_MUTATING, execute_tool
from voice_os.main import TaskRun

from live_fakes import server, tool_call
from skydive_rig import make_rig, spin


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    return lambda **kw: make_rig(cfg, tmp_path, monkeypatch, **kw)


def of(daemon, method):
    return [p for m, p in daemon.calls if m == method]


async def highlight(r, args):
    t = TaskRun("hl", "show me the reload button")
    return await execute_tool(r.mgr.router, t, "highlight_screen", args, "h1")


def test_the_tool_is_declared_and_never_counts_as_a_screen_change():
    spec = next(t for t in TOOL_SPECS if t["name"] == "highlight_screen")
    assert spec["required"] == ["x1", "y1", "x2", "y2"]
    assert spec["properties"]["color"]["enum"] == ["teal", "amber", "green", "red", "purple"]
    assert "Never clicks" in spec["description"]
    assert "highlight_screen" not in UI_MUTATING


async def test_primary_display_coordinates_become_screen_points(rig):
    r = rig()                                               # the rig shows a 1440x900 primary display
    res = await highlight(r, {"x1": 0, "y1": 0, "x2": 500, "y2": 500, "label": "Reload", "color": "amber", "duration_s": 4})
    assert res.ok and res.mutated is False
    (p,) = of(r.daemon, "overlay.highlight")
    assert p == {"x1": 0.0, "y1": 0.0, "x2": 719.5, "y2": 449.5, "label": "Reload", "color": "amber", "duration_s": 4.0}


async def test_offset_display_coordinates_keep_their_negative_origin(rig):
    r = rig()
    r.mgr.router.set_geometry(DisplayGeometry(-1920, -180, 1920, 1080, 1.0))     # an external display left of and above the main one
    res = await highlight(r, {"x1": 0, "y1": 0, "x2": 1000, "y2": 1000})
    assert res.ok
    (p,) = of(r.daemon, "overlay.highlight")
    assert (p["x1"], p["y1"], p["x2"], p["y2"]) == (-1920.0, -180.0, -1.0, 899.0)
    assert p["color"] == "teal" and p["duration_s"] == 3.0 and "label" not in p


async def test_arguments_are_bounded_before_they_reach_the_daemon(rig):
    r = rig()
    res = await highlight(r, {"x1": -50, "y1": 2000, "x2": 10, "y2": 10, "label": "x" * 200, "color": "magenta", "duration_s": 99})
    assert res.ok
    (p,) = of(r.daemon, "overlay.highlight")
    assert (p["x1"], p["y1"]) == (0.0, 899.0)                  # clamped to the display
    assert len(p["label"]) == 80 and p["color"] == "teal" and p["duration_s"] == 10.0
    await highlight(r, {"x1": 1, "y1": 1, "x2": 2, "y2": 2, "duration_s": 0})
    assert of(r.daemon, "overlay.highlight")[-1]["duration_s"] == 0.5


async def test_bad_numbers_are_an_error_for_the_model_not_a_crash(rig):
    r = rig()
    res = await highlight(r, {"x1": "left", "y1": 0, "x2": 1, "y2": 1})
    assert not res.ok and "numbers" in res.error
    res = await highlight(r, {"x1": 1, "y1": 1})
    assert not res.ok
    assert of(r.daemon, "overlay.highlight") == []


async def test_nothing_is_drawn_over_a_denied_app(rig):
    r = rig(front="1Password", title="Vault")
    res = await highlight(r, {"x1": 100, "y1": 100, "x2": 200, "y2": 200, "label": "here"})
    assert not res.ok and "this app" in res.error
    assert of(r.daemon, "overlay.highlight") == []


async def test_refused_while_paused_and_without_geometry(rig):
    r = rig()
    r.orch.paused = True
    res = await highlight(r, {"x1": 100, "y1": 100, "x2": 200, "y2": 200})
    assert not res.ok and "paused" in res.error
    r.orch.paused = False
    r.mgr.router.geometry = None
    res = await highlight(r, {"x1": 100, "y1": 100, "x2": 200, "y2": 200})
    assert not res.ok and "geometry" in res.error
    assert of(r.daemon, "overlay.highlight") == []


async def test_a_highlight_sends_no_settle_frame_but_a_click_does(rig):
    r = rig()
    assert await r.mgr.start_session()
    await spin()
    s = r.conn.sessions[0]
    s.push(server(input_text="where is the reload button", status="IN_PROGRESS"))
    before = len(of(r.daemon, "screen.capture_frame"))
    s.push(tool_call("highlight_screen", {"x1": 5, "y1": 5, "x2": 40, "y2": 30, "label": "Reload"}, id="h")); await spin(150)
    assert len(of(r.daemon, "overlay.highlight")) == 1
    assert s.responses()[-1].response["ok"] is True
    assert len(of(r.daemon, "screen.capture_frame")) == before          # no settle frame: our overlay is not in the video

    s.push(server(input_text="click reload", status="IN_PROGRESS"))
    s.push(tool_call("click_xy", {"x": 20, "y": 15}, id="c")); await spin(150)
    assert len(of(r.daemon, "screen.capture_frame")) > before          # the comparison: a real click does get one
    await r.mgr.stop_session()


async def test_stopping_the_session_clears_the_overlay(rig):
    r = rig()
    assert await r.mgr.start_session()
    await spin()
    assert of(r.daemon, "overlay.clear") == []
    await r.mgr.stop_session("user")
    await spin()
    assert len(of(r.daemon, "overlay.clear")) == 1


async def test_taking_the_mouse_clears_the_overlay(rig):
    r = rig()
    assert await r.mgr.start_session()
    await spin()
    r.orch.on_user_takeover({"reason": "mouse-move"}); await spin()
    assert len(of(r.daemon, "overlay.clear")) == 1
    assert r.mgr.active                                               # the conversation itself goes on
    await r.mgr.stop_session()
