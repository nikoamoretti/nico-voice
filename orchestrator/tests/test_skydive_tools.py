"""The tools Gemini gets: what they are, where a click lands on any display, what comes back after an action, any browser's tabs."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from voice_os.brain.phonetic import PhoneticAppIndex
from voice_os.drivers.tabs import Tab, TabError, close_script, close_tab
from voice_os.live.tools import TOOL_SPECS

from fakes import FakeDaemon, frame_meta
from live_fakes import tool_call
from skydive_rig import APPS, make_rig, spin

ROOT = Path(__file__).resolve().parents[2]
SPECS = {t["name"]: t for t in TOOL_SPECS}
LEFT_AND_ABOVE = {"x": -1920, "y": -200, "width": 1920, "height": 1080, "scale": 1.0}


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    def make(**kw):
        r = make_rig(cfg, tmp_path, monkeypatch, **kw)
        r.mgr.router.phonetic = PhoneticAppIndex(APPS)         # not whatever happens to be installed on this Mac
        return r
    return make


async def live(rig, **kw):
    r = rig(**kw)
    assert await r.mgr.start_session()
    await spin()
    return r, r.conn.sessions[0]


async def call(r, s, name, args, id="c1", n=150):
    before = len(s.responses())
    s.push(tool_call(name, args, id=id))
    await spin(n)
    got = s.responses()[before:]
    assert got, f"no response to {name}"
    return got[0].response


def of(daemon, method):
    return [p for m, p in daemon.calls if m == method]


# -- what the model is offered -------------------------------------------------------------------------
def test_one_toolset_for_the_screen_in_front_of_the_user():
    assert set(SPECS) - {"click_control", "click_number"} == {"open_app", "open_url", "close_tab", "list_controls", "ax_action", "click_text", "click_xy", "drag_xy", "scroll_xy",
                          "type_text", "press_hotkey", "wait_ms", "jxa_run", "cli_run", "undo_last", "highlight_screen", "end_session",
                          "list_tabs", "switch_tab", "read_page", "browser_nav", "run_desktop_task"}
    assert "negative dy scrolls down" in SPECS["scroll_xy"]["description"] and "dx" in SPECS["scroll_xy"]["properties"]


async def test_the_hidden_chromium_is_out_of_reach(rig, monkeypatch):
    r, s = await live(rig)

    async def never(*a, **k):
        raise AssertionError("the hidden browser was used")
    monkeypatch.setattr(r.orch.drivers.cdp, "run", never)
    out = await call(r, s, "cdp_browser", {"op": "get_title"})
    assert not out["ok"] and "unknown tool" in out["error"]
    await r.mgr.stop_session()


# -- where a click lands -------------------------------------------------------------------------------
@pytest.mark.parametrize("norm,points", [((0, 0), (-1920, -200)), ((1000, 1000), (-1, 879)), ((500, 500), (-960.5, 339.5))])
async def test_clicks_land_on_a_display_left_of_and_above_the_main_one(rig, norm, points):
    r, s = await live(rig, frames=[frame_meta("a", display=LEFT_AND_ABOVE)], tree=[])
    await call(r, s, "click_xy", {"x": norm[0], "y": norm[1]})
    (click,) = of(r.daemon, "hid.click")
    assert (click["x"], click["y"]) == points
    await r.mgr.stop_session()


async def test_scrolling_sideways_as_well_as_down(rig):
    r, s = await live(rig, frames=[frame_meta("a", display=LEFT_AND_ABOVE)])
    await call(r, s, "scroll_xy", {"x": 500, "y": 500, "dy": -500, "dx": -120})
    (sc,) = of(r.daemon, "hid.scroll")
    assert (sc["dy"], sc["dx"], sc["x"]) == (-500, -120, -960.5)
    await r.mgr.stop_session()


# -- opening things ------------------------------------------------------------------------------------
async def test_a_misheard_app_name_still_opens_it(rig):
    r, s = await live(rig)
    assert (await call(r, s, "open_app", {"app_name": "google crome"}))["ok"]
    assert of(r.daemon, "app.open") == [{"name": "Google Chrome"}]
    await r.mgr.stop_session()


async def test_web_addresses_open_and_other_schemes_do_not(rig):
    r, s = await live(rig)
    assert (await call(r, s, "open_url", {"url": "example.org/a"}, id="1"))["ok"]
    assert (await call(r, s, "open_url", {"url": "http://example.org"}, id="2"))["ok"]
    assert not (await call(r, s, "open_url", {"url": "file:///etc/passwd"}, id="3"))["ok"]
    assert [p["url"] for p in of(r.daemon, "app.open_url")] == ["https://example.org/a", "http://example.org"]
    await r.mgr.stop_session()


# -- looking -------------------------------------------------------------------------------------------
async def test_controls_come_with_where_they_are_named_or_not(rig):
    tree = [{"id": "e1", "role": "AXButton", "label": "Send", "enabled": True, "focused": False, "frame": [144, 90, 288, 45]},
            {"id": "e2", "role": "AXButton", "label": "", "enabled": True, "focused": True, "frame": [0, 0, 20, 20]},
            {"id": "e3", "role": "AXButton", "label": "Off", "enabled": False, "focused": False, "frame": [1, 1, 2, 2]},
            {"id": "e4", "role": "AXLink", "label": "Elsewhere", "enabled": True, "focused": False, "frame": [5000, 9, 10, 10]}]
    r, s = await live(rig, tree=tree, frames=[frame_meta("a")])              # a 1440 x 900 display at the origin
    out = (await call(r, s, "list_controls", {}))["output"]
    assert "e1 Button 'Send' at [100,100,200,50]" in out
    assert "e2 Button '' at [0,0,14,22] (focused)" in out                   # small and unnamed: the frame is what finds it
    assert "e3" not in out and "e4 Link 'Elsewhere'" in out and "e4 Link 'Elsewhere' at" not in out
    await r.mgr.stop_session()


async def test_no_more_than_sixty_controls(rig):
    tree = [{"id": f"e{i}", "role": "AXButton", "label": f"b{i}", "enabled": True, "frame": [i, 1, 2, 2]} for i in range(1, 90)]
    r, s = await live(rig, tree=tree)
    out = (await call(r, s, "list_controls", {}))["output"]
    assert "e60 " in out and "e61 " not in out
    await r.mgr.stop_session()


@pytest.mark.parametrize("asked,waited", [(800, 0.8), (60000, 2.0), (-5, 0.0), ("soon", 0.5), (None, 0.5)])
async def test_waiting_is_capped_and_ends_with_a_fresh_look(rig, asked, waited):
    r, s = await live(rig)
    r.sleeps.clear()
    n = len(s.realtime("video"))
    out = await call(r, s, "wait_ms", {} if asked is None else {"ms": asked})
    assert r.sleeps == [waited]
    assert len(s.realtime("video")) == n + 1                                 # sent even though nothing changed
    order = [("video" if k == "realtime" and "video" in kw else k) for k, kw in s.sent]
    assert order.index("tool_response") > max(i for i, k in enumerate(order) if k == "video")
    assert out["ok"] and out["front_app"] == "Google Chrome" and out["window_title"] == "Example Domain"
    await r.mgr.stop_session()


# -- what comes back -----------------------------------------------------------------------------------
async def test_every_answer_says_whether_it_worked_and_where_the_focus_is(rig):
    r, s = await live(rig)
    good = await call(r, s, "press_hotkey", {"keys": "cmd+t"}, id="1")
    bad = await call(r, s, "open_app", {"app_name": "Photoshop"}, id="2")
    assert good["ok"] and good["output"] and good["front_app"] == "Google Chrome" and good["window_title"] == "Example Domain"
    assert bad["ok"] is False and "not installed" in bad["error"] and "output" not in bad
    await r.mgr.stop_session()


# -- tabs in whichever browser -------------------------------------------------------------------------
class Browsers(FakeDaemon):
    """Chrome, Brave and Safari as their scripting answers look. Safari numbers its tabs by position."""
    def __init__(self, running, **kw):
        super().__init__(**kw)
        self.open = {name: [dict(t) for t in tabs] for name, tabs in running.items()}
        self.closed: list[tuple[str, str]] = []
        self.scripts: list[str] = []

    async def call(self, method, timeout=10.0, **kw):
        if method != "jxa.run":
            return await super().call(method, timeout=timeout, **kw)
        script = kw["script"]
        self.scripts.append(script)
        app = script.split('Application("')[1].split('"')[0]
        tabs = self.open.get(app)
        if "JSON.stringify" in script:
            if tabs is None:
                return {"ok": True, "output": "null"}
            rows = [{"w": 7, "t": i + 1 if app == "Safari" else t["id"], "title": t["title"], "url": t["url"], "active": i == 0}
                    for i, t in enumerate(tabs)]
            return {"ok": True, "output": json.dumps([rows])}
        if app == "Safari":
            i = int(script.split("tabs[")[1].split("]")[0])
        else:
            i = next(n for n, t in enumerate(tabs) if t["id"] == json.loads(script.split("tabs.byId(")[1].split(")")[0]))
        self.closed.append((app, tabs.pop(i)["title"]))
        return {"ok": True, "output": "ok"}


def tab(i, title, url):
    return {"id": i, "title": title, "url": url}


GMAIL, NEWS = tab(1, "Inbox - Gmail", "https://mail.google.com/"), tab(2, "Le Monde", "https://www.lemonde.fr/")
DOCS, WIKI = tab(3, "Python docs", "https://docs.python.org/3/"), tab(4, "Bandol - Wikipedia", "https://fr.wikipedia.org/wiki/Bandol")


@pytest.mark.parametrize("name,front,running,closed", [
    ("Le Monde", "Safari", {"Safari": [GMAIL, NEWS]}, ("Safari", "Le Monde")),
    ("", "Safari", {"Safari": [NEWS], "Google Chrome": [GMAIL]}, ("Safari", "Le Monde")),       # "close this tab": the one in front
    ("", "Brave Browser", {"Brave Browser": [WIKI]}, ("Brave Browser", "Bandol - Wikipedia")),
    ("Wikipedia", "Claude", {"Google Chrome": [GMAIL], "Brave Browser": [NEWS, WIKI]}, ("Brave Browser", "Bandol - Wikipedia")),
    ("Gmail", "Safari", {"Safari": [NEWS, GMAIL], "Google Chrome": [tab(9, "Mail - Gmail", "https://mail.google.com/x")]},
     ("Safari", "Inbox - Gmail")),                                                              # the browser being looked at wins
    ("Gmail in Chrome", "Safari", {"Safari": [GMAIL], "Google Chrome": [GMAIL]}, ("Google Chrome", "Inbox - Gmail")),
])
async def test_closes_the_tab_in_whichever_browser_has_it(cfg, name, front, running, closed):
    d = Browsers(running)
    assert (await close_tab(d, name, front, cfg.aliases["sites"]))["ok"] and d.closed == [closed]


async def test_only_browsers_the_gate_allows_are_scripted(cfg):
    d = Browsers({"Google Chrome": [GMAIL], "Brave Browser": [NEWS]})
    with pytest.raises(TabError, match="no open tab"):
        await close_tab(d, "Le Monde", "Claude", cfg.aliases["sites"], browsers=("Google Chrome", "Safari"))
    assert not [s for s in d.scripts if "Brave" in s] and d.closed == []


async def test_nothing_is_guessed_when_no_browser_is_in_front(cfg):
    d = Browsers({"Safari": [NEWS]})
    with pytest.raises(TabError, match="isn't in front"):
        await close_tab(d, "", "Notes", cfg.aliases["sites"])
    assert d.closed == []


async def test_an_unreadable_browser_in_front_is_not_skipped_for_another(cfg):
    class Broken(Browsers):
        async def call(self, method, timeout=10.0, **kw):
            if method == "jxa.run" and 'Application("Google Chrome")' in kw["script"]:
                return {"ok": True, "output": '[[{"w": 7, "t": 1, "title": "cut off'}        # too long for the daemon
            return await super().call(method, timeout=timeout, **kw)
    d = Broken({"Safari": [GMAIL]})
    with pytest.raises(TabError, match="couldn't read the tabs of Google Chrome"):
        await close_tab(d, "Gmail", "Google Chrome", cfg.aliases["sites"])
    assert d.closed == []


async def test_an_arc_tab_with_a_text_id_is_closed_and_checked(cfg):
    d = Browsers({"Arc": [{"id": "F0E1D2C3-aaaa", "title": "Le Monde", "url": "https://www.lemonde.fr/"}]})
    await close_tab(d, "Le Monde", "Arc", cfg.aliases["sites"])
    assert d.closed == [("Arc", "Le Monde")]


def test_ids_that_are_text_are_quoted_not_refused():
    script = close_script(Tab("Arc", "A1B2-C3D4", "E5F6", "t", "https://x.test/", True, True))
    assert 'windows.byId("A1B2-C3D4").tabs.byId("E5F6")' in script
    for bad in ('1);x(', '"', "a b"):
        with pytest.raises(TabError):
            close_script(Tab("Arc", bad, "1", "t", "u", True, True))


@pytest.mark.parametrize("args,env,config,llm", [
    ([], {}, "", False),
    (["--local-only"], {}, "", True),
    (["--text"], {}, "", True),
    ([], {"VOICEOS_OFFLINE": "1"}, "", True),
    ([], {}, "  offline_only: true              # x", True),
    ([], {}, "  enable_live_tier: false         # x", True),
])
def test_the_local_model_starts_whenever_the_local_loop_will_run(tmp_path, args, env, config, llm):
    script = (ROOT / "scripts" / "run.sh").read_text()
    flags = script[script.index("TEXT=0"):script.index("# -- flags read --")]
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "permissions.yaml").write_text("feature_flags:\n" + config + "\n")
    out = subprocess.run(["bash", "-euc", f'ROOT="{tmp_path}"\n{flags}\necho "LLM=$LLM"', "run.sh", *args],
                         env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True, check=True).stdout
    assert (out.strip().splitlines()[-1] != "LLM=0") is llm


async def test_click_text_clicks_exact_ocr_match_and_still_gates_dangerous_buttons(rig):
    class OCRDaemon(FakeDaemon):
        async def call(self, method, timeout=10.0, **kw):
            if method == "ocr.find_text":
                self.calls.append((method, kw))
                q = kw["query"].lower()
                if "lutnick" in q:
                    return {"ok": True, "matches": [{"text": "Opinion: Howard Lutnick", "x": 640.5, "y": 412.0, "score": 800}], "count": 1}
                if "pay" in q:
                    return {"ok": True, "matches": [{"text": "Pay $99", "x": 500.0, "y": 500.0, "score": 1000}], "count": 1}
                return {"ok": False, "matches": [], "count": 0}
            return await super().call(method, timeout=timeout, **kw)

    async def decline(_diff):
        return False

    d = OCRDaemon(front="Google Chrome", frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    r.orch.confirmer.decider = decline  # decline any confirmation
    await call(r, s, "click_text", {"text": "Howard Lutnick"})
    clicks = of(d, "hid.click")
    assert len(clicks) == 1 and clicks[0]["x"] == 640.5 and clicks[0]["y"] == 412.0
    # Dangerous text matched by OCR still hits PolicyGate confirmation!
    await call(r, s, "click_text", {"text": "Pay $99"})
    assert len(of(d, "hid.click")) == 1
    assert "declined" in s.responses()[-1].response["error"]
    # Missing text returns a clear error without clicking
    await call(r, s, "click_text", {"text": "nonexistent headline"})
    assert "not found" in s.responses()[-1].response["error"]
    await r.mgr.stop_session()


def test_claude_code_resolves_to_claude_and_unknown_apps_suggest_installed(cfg):
    from voice_os.brain.phonetic import PhoneticAppIndex
    idx = PhoneticAppIndex(["Claude", "Claude Duet", "Claude Code URL Handler", "Google Chrome"],
                           cfg.aliases.get("asr_confusions"), cfg.aliases.get("app_synonyms"))
    hit = idx.resolve("Claude Code")
    assert hit is not None and hit.app == "Claude"
    assert "Claude" in idx.suggest("Claude Assistant")


async def test_live_session_system_instruction_includes_app_synonyms(rig):
    r, _ = await live(rig)
    sys_inst = str(r.conn.configs[-1].system_instruction)
    assert "chrome -> Google Chrome" in sys_inst
    assert "iterm -> iTerm2" not in sys_inst
    assert "open_app FIRST" in sys_inst
    await r.mgr.stop_session()


def test_camelcase_and_dock_apps_resolve_cleanly(tmp_path):
    import plistlib
    from voice_os.brain.phonetic import PhoneticAppIndex, dock_apps

    fake_app = tmp_path / "AlphaBetaPrivate.app"
    fake_app.mkdir()
    plist = tmp_path / "dock.plist"
    plist.write_bytes(plistlib.dumps({
        "persistent-apps": [{"tile-data": {"file-data": {"_CFURLString": fake_app.as_uri() + "/"}}}],
    }))
    found = dock_apps(str(plist))
    assert found == ["AlphaBetaPrivate"]
    idx = PhoneticAppIndex(found + ["Google Chrome", "Screen Sharing"])
    for spoken in ("AlphaBeta", "Alpha Beta", "AlphaBetaPrivate"):
        hit = idx.resolve(spoken)
        assert hit is not None and hit.app == "AlphaBetaPrivate", spoken
    assert "Screen Sharing" not in idx.suggest("AlphaBeta")


async def test_mouse_move_during_reply_does_not_silence_or_fail_completed_action(rig):
    from live_fakes import server
    r, s = await live(rig)
    s.push(server(input_text="open notes", status="IN_PROGRESS"))
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="n1")); await spin(150)
    s.push(server(output_text="Opening Notes now.", status="IN_PROGRESS")); await spin()
    assert of(r.daemon, "takeover.arm")[-1] == {"on": False}
    r.orch.on_user_takeover({"reason": "mouse-move"}); await spin()
    assert "live_audio.clear_playback" not in r.daemon.names()
    assert r.mgr._last_error == ""
    s.push(server(turn_complete=True, status="IDLE")); await spin()
    assert r.daemon.huds[-1][1] == "done"
    await r.mgr.stop_session()


def test_skydive_tool_profile_exposes_focused_15_tools():
    from voice_os.live.tools import SKYDIVE_TOOLS, build_declarations
    skydive = {d.name for d in build_declarations("MINIMAL", "skydive")}
    full = {d.name for d in build_declarations("MINIMAL", "full")}
    assert skydive == SKYDIVE_TOOLS and len(skydive) == 15
    assert not (skydive & {"cli_run", "jxa_run", "list_controls", "ax_action", "drag_xy", "wait_ms", "undo_last"})
    assert full == {t["name"] for t in TOOL_SPECS} - {"click_control", "click_number"}


def test_spotlight_usable_path_filters_caches_and_helpers(tmp_path):
    from voice_os.brain.phonetic import is_usable_app_path
    good = tmp_path / "Demo.app"
    good.mkdir()
    nested = good / "Contents" / "Helper.app"
    nested.mkdir(parents=True)
    derived = tmp_path / "DerivedData" / "Demo.app"
    derived.mkdir(parents=True)
    assert is_usable_app_path(str(good))
    assert not is_usable_app_path(str(nested))
    assert not is_usable_app_path(str(derived))
