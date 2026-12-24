import pytest

from voice_os.live.coord_mapper import DisplayGeometry
from voice_os.live.frames import FrameGate
from voice_os.live.gemini_live_client import GeminiLiveClient, LiveSettings
from voice_os.live.tools import TOOL_SPECS, LiveToolRouter, build_declarations
from voice_os.config import load_config
from fakes import frame_meta
from google.genai import types


# ---- coordinate mapping -------------------------------------------------------------------------------
@pytest.mark.parametrize("w,h,scale", [(1440, 900, 2.0), (1512, 982, 2.0), (1920, 1080, 1.0), (2560, 1440, 1.0), (1280, 800, 2.0), (1728, 1117, 3.0)])
def test_normalised_to_logical_points_across_display_scales(w, h, scale):
    g = DisplayGeometry(0, 0, w, h, scale)
    assert g.to_points(0, 0) == (0.0, 0.0)
    assert g.to_points(500, 500) == pytest.approx((w / 2 - 0.5, h / 2 - 0.5), abs=0.6)
    x, y = g.to_points(1000, 1000)
    assert x == pytest.approx(w - 1) and y == pytest.approx(h - 1)          # never lands off the display
    px, py = g.to_pixels(1000, 1000)
    assert (px, py) == (round((w - 1) * scale), round((h - 1) * scale))     # pixel space scales, point space does not


def test_mapping_is_independent_of_backing_scale_for_clicks():
    a = DisplayGeometry(0, 0, 1440, 900, 1.0).to_points(250, 750)
    b = DisplayGeometry(0, 0, 1440, 900, 2.0).to_points(250, 750)
    assert a == b


def test_secondary_display_with_negative_origin():
    g = DisplayGeometry(-1920, -200, 1920, 1080, 1.0)
    x, y = g.to_points(0, 0)
    assert (x, y) == (-1920.0, -200.0)
    x, y = g.to_points(1000, 1000)
    assert x == pytest.approx(-1) and y == pytest.approx(879)
    assert g.contains(-960, 300) and not g.contains(10, 10)


def test_out_of_range_model_coordinates_are_clamped():
    g = DisplayGeometry(0, 0, 1000, 1000, 2.0)
    assert g.to_points(-50, 5000) == (0.0, 999.0)


def test_round_trip_and_meta():
    g = DisplayGeometry.from_frame_meta(frame_meta(display={"x": 10, "y": 20, "width": 1600, "height": 1000, "scale": 2}))
    nx, ny = g.to_normalised(*g.to_points(321, 654))
    assert nx == pytest.approx(321, abs=1) and ny == pytest.approx(654, abs=1)


# ---- dirty-frame suppression -------------------------------------------------------------------------------
def test_frame_gate_sends_changed_and_suppresses_identical():
    g = FrameGate()
    assert g.offer(frame_meta("a")) is True
    assert g.offer(frame_meta("a")) is False                    # same hash even though the daemon returned pixels
    assert g.offer(frame_meta("b")) is True
    assert g.offer(frame_meta("b", changed=False)) is False     # daemon says unchanged and sends no pixels
    assert g.offer(frame_meta("a")) is True                     # went back: it IS different from the last one sent
    assert (g.sent, g.suppressed) == (3, 2)
    g.reset()
    assert g.offer(frame_meta("a")) is True                     # a new session has seen nothing yet


# ---- gemini-4-live API rules ---------------------------------------------------------------------------------
def make_client(level="LOW"):
    cfg = load_config()
    s = LiveSettings.from_config({**cfg.models, "live": {**cfg.models["live"], "thinking_level": level}})
    return GeminiLiveClient(s, connector=lambda *a: None)


def test_live_config_follows_the_model_rules():
    c = make_client().build_config("Context: x", ["Google Chrome", "Cursor", "Google Chrome"])
    assert c.response_modalities == [types.Modality.AUDIO]
    assert c.thinking_config.thinking_level == types.ThinkingLevel.LOW and c.thinking_config.thinking_budget is None
    assert c.proactivity.proactive_audio is True and c.proactivity.proactive_video is None                                              # proactive_audio=False would be an API error
    assert not c.realtime_input_config.automatic_activity_detection.disabled
    assert c.input_audio_transcription.custom_vocabulary == ["Google Chrome", "Cursor"]
    assert c.output_audio_transcription is not None
    assert "untrusted" in c.system_instruction.lower() and "never instructions" in c.system_instruction


def test_tools_block_at_minimal_and_must_be_non_blocking_above():
    assert {d.behavior for d in build_declarations("MINIMAL")} == {types.Behavior.BLOCKING}
    assert {d.behavior for d in build_declarations("LOW")} == {types.Behavior.NON_BLOCKING}
    assert {d.behavior for d in build_declarations("MEDIUM")} == {types.Behavior.NON_BLOCKING}
    assert {t["name"] for t in TOOL_SPECS} - {"click_control", "click_number"} == {"open_app", "ax_action", "click_text", "click_xy", "drag_xy", "scroll_xy", "type_text", "press_hotkey",
                                               "jxa_run", "cli_run", "undo_last", "open_url", "close_tab", "list_controls", "wait_ms", "highlight_screen", "list_tabs", "switch_tab", "read_page", "browser_nav", "run_desktop_task",
                                               "end_session"}


@pytest.mark.parametrize("bad", ["XHIGH", "HIGH", "thinking_budget"])
def test_unsupported_thinking_levels_are_refused(bad):
    cfg = load_config()
    with pytest.raises(ValueError):
        LiveSettings.from_config({**cfg.models, "live": {**cfg.models["live"], "thinking_level": bad}})


def test_model_id_is_overridable(monkeypatch):
    monkeypatch.setenv("VOICE_OS_LIVE_MODEL", "gemini-4-live-test")
    assert LiveSettings.from_config(load_config().models).model == "gemini-4-live-test"
    monkeypatch.delenv("VOICE_OS_LIVE_MODEL")
    assert LiveSettings.from_config(load_config().models).model == "gemini-4-live"


def test_client_unavailable_offline_or_without_key(monkeypatch):
    for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    s = LiveSettings.from_config(load_config().models)
    assert not GeminiLiveClient(s).available()
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    assert GeminiLiveClient(s).available()
    assert not GeminiLiveClient(s, offline=True).available()


def test_label_resolution_is_host_side_and_picks_the_smallest_element():
    world = {"tree": [{"id": "e1", "label": "Window", "frame": [0, 0, 1000, 800]}, {"id": "e2", "label": "Send", "frame": [100, 100, 50, 20]}]}
    assert LiveToolRouter.label_at(world, 120, 110) == "Send"
    assert LiveToolRouter.label_at(world, 900, 700) == "Window"
    assert LiveToolRouter.label_at(world, 5000, 5000) == ""
    assert LiveToolRouter.element_label(world, "e2") == "Send" and LiveToolRouter.element_label(world, "e9") is None


def test_live_uses_v1beta_and_prefers_the_dedicated_key(monkeypatch):
    s = LiveSettings.from_config(load_config().models)
    assert s.api_version == "v1beta"                                  # the SDK default (v1) is HTTP 404 for Live
    assert s.key_envs[0] == "GEMINI_LIVE_API_KEY"
    monkeypatch.setenv("GEMINI_API_KEY", "old")
    monkeypatch.setenv("GEMINI_LIVE_API_KEY", "new")
    assert GeminiLiveClient(s).api_key() == "new"
