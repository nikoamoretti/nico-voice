"""Numbers beside the controls in the model's picture, and a click by number (`live/marks.py`)."""
import base64
import io

import numpy as np
import pytest
from PIL import Image

from voice_os.live.gemini_live_client import GeminiLiveClient, LiveSettings
from voice_os.live.marks import MOST, Marks, colour, taggable

from live_fakes import server, tool_call
from skydive_rig import make_rig, spin
from test_aim import BOXES, G, Daemon, Screen, button


def tree(boxes=BOXES, **kw):
    return [button(i + 1, *b, **kw) for i, b in enumerate(boxes)]


def world(t, bounds=(0, 40, 1440, 860)):
    return {"tree": t, "window": {"bounds": list(bounds)}}


def drawn(m, screen, t):
    return m.draw(screen.jpeg(), G, world(t))


# -- which controls get a number --------------------------------------------------------------------------------
def test_small_controls_fields_and_nameless_ones_get_a_number_and_a_long_link_does_not():
    t = [button(1, 100, 100, 20, 20, "Bold"), button(2, 200, 100, 400, 30, "Quarterly report", role="AXLink"),
         button(3, 200, 200, 400, 30, "Search", role="AXTextField"), button(4, 200, 300, 400, 30, "")]
    assert [e["id"] for e in taggable(world(t), G)] == ["e1", "e3", "e4"]


def test_what_cannot_be_clicked_there_gets_none():
    t = [button(1, 100, 100, enabled=False), button(2, 100, 200, 3, 3), button(3, 5000, 100), button(5, 300, 300),
         button(6, 301, 301, 42, 42, role="AXLink")]                      # off, too small, another display, fine, the same thing
    assert [e["id"] for e in taggable(world(t), G)] == ["e5"]


def test_there_is_a_limit_to_the_tags_on_one_picture():
    t = [button(i, 10 + 30 * (i % 40), 60 + 30 * (i // 40), 20, 20) for i in range(300)]
    assert len(taggable(world(t), G)) == MOST


# -- numbers over time ------------------------------------------------------------------------------------------
def test_a_number_is_for_one_request_and_does_not_come_back_soon():
    m, s, t = Marks(), Screen(BOXES), tree()
    recent = []
    for _ in range(300):
        drawn(m, s, t)
        assert len(m.live) == len(m.shown) == 3 and all(10 <= n <= 99 for n in m.live)
        assert not set(m.live) & {n for r in recent[-25:] for n in r}
        recent.append(set(m.live))
        m.clear()
        assert not m.live


def test_two_pictures_in_one_request_share_no_number_and_both_are_good():
    m, s, t = Marks(), Screen(BOXES), tree()
    drawn(m, s, t); one = list(m.shown)
    drawn(m, s, t)
    assert len(m.live) == 6 and not set(one) & set(m.shown)


def test_a_crowded_screen_never_runs_out_of_numbers():
    m, s = Marks(), Screen(BOXES)
    t = [button(i, 10 + 30 * (i % 40), 60 + 30 * (i // 40), 20, 20) for i in range(200)]
    for _ in range(5):                                              # more tags than there are two-digit numbers
        drawn(m, s, t)
        assert len(set(m.shown)) == MOST and set(m.shown) <= set(m.live)


def test_the_tags_are_drawn_beside_the_controls_and_never_over_a_neighbour():
    s = Screen(BOXES)
    plain, out = s.jpeg(), drawn(Marks(), s, tree())
    a, b = (np.asarray(Image.open(io.BytesIO(j)).convert("RGB"), dtype=int) for j in (plain, out))
    yellow = (b[..., 0] > 220) & (b[..., 1] > 170) & (b[..., 2] < 90)
    assert yellow.sum() > 200 and not ((a[..., 0] > 220) & (a[..., 1] > 170) & (a[..., 2] < 90)).any()
    k = 1280 / 1440
    x, y, w, h = (round(v * k) for v in BOXES[1])
    assert np.abs(a[y + 6: y + h - 6, x + 6: x + w - 6] - b[y + 6: y + h - 6, x + 6: x + w - 6]).mean() < 6


def test_with_no_controls_the_picture_is_the_very_same():
    j = Screen(BOXES).jpeg()
    assert Marks().draw(j, G, world([])) == j


def test_the_list_goes_row_by_row_and_left_to_right():
    m = Marks()
    m.assign([button(1, 300, 104, 20, 20, "Print"), button(2, 100, 300, 20, 20, "", role="AXCheckBox"), button(3, 100, 100, 28, 28, "Search\n all"),
              button(4, 200, 101, 20, 20, "")])
    n = {k.frame[:2]: i for i, k in m.live.items()}
    assert m.listing() == (f"Row 1: {n[100, 100]} “Search all”, {n[200, 101]} button, {n[300, 104]} “Print”. Row 2: {n[100, 300]} checkbox")
    assert Marks().listing() == ""


def test_a_colour_is_said_only_when_there_is_one():
    def of(fill, part=1.0):
        im = Image.new("RGB", (40, 40), "white")
        im.paste(Image.new("RGB", (40, int(40 * part)), fill), (0, 0))
        return colour(im)
    assert [of(c) for c in ("#1f6feb", "#d32f2f", "#2e7d32", "#ffd400", "#b9bdc6", "#ffffff", "#000000")] == ["blue", "red", "green", "yellow", "", "", ""]
    assert of("#1f6feb", 0.2) == ""


def test_a_ticked_box_says_so():
    m = Marks()
    m.assign([{**button(1, 100, 100, 20, 20, "Wi-Fi", role="AXCheckBox"), "value": v} for v in ("1", "0")])
    assert [k.seems for k in m.live.values()] == ["on", ""]


# -- in a conversation ------------------------------------------------------------------------------------------
@pytest.fixture
def numbered(cfg, tmp_path, monkeypatch):
    async def make(boxes=BOXES, t=None, on=True, said="click the blue button", **kw):
        screen = Screen(boxes)
        r = make_rig(cfg, tmp_path, monkeypatch, daemon=Daemon(screen, front=kw.pop("front", "Palette"), title="Palette", tree=t or tree(boxes)), **kw)
        r.mgr.s.click_numbers = on
        assert await r.mgr.start_session()
        await spin()
        await r.mgr._send_frame(force=True)
        s = r.conn.sessions[0]
        s.push(server(input_text=said))
        return r, s, screen
    return make


def clicks(r):
    return [(p["x"], p["y"]) for m, p in r.daemon.calls if m == "hid.click"]


async def settle(r, s, n):
    """Drawing the numbers happens on a thread: give it real time."""
    import asyncio
    for _ in range(200):
        await spin()
        if len(s.responses()) >= n:
            break
        await asyncio.sleep(0.01)
    return s.responses()[-1]


def answer(resp):
    f = resp[0] if isinstance(resp, (list, tuple)) else resp
    return f.response, f.parts


def tag(r, place):
    """The number the control in this place has on the latest picture."""
    m = r.mgr.router.marks
    return next(n for n in m.shown if m.live[n].frame[0] == BOXES[place - 1][0])


async def call(r, s, name, id, **args):
    n = len(s.responses())
    s.push(tool_call(name, args, id=id))
    return answer(await settle(r, s, n + 1))


async def another(s, said="click the blue button"):
    s.push(server(turn_complete=True))
    await spin()
    s.push(server(input_text=said))
    await spin()


async def test_the_answer_is_a_numbered_picture_and_the_number_is_clicked(numbered):
    r, s, _ = await numbered()
    await spin()
    marked, mark = [], r.mgr.task.ctx.mark_tainted
    r.mgr.task.ctx.mark_tainted = lambda text, source, *a, **k: (marked.append(source), mark(text, source, *a, **k))[1]
    got, parts = await call(r, s, "click_control", "a", what="blue button")
    assert not got["ok"] and "not clicked yet" in got["error"] and "blue button" in got["error"] and parts and not clicks(r)
    assert got["note"] == "Row 1: " + ", ".join(f"{tag(r, i)} “Tool {i}”" + (" blue" if i == 1 else "") for i in (1, 2, 3))
    assert "ax_tree" in marked                                          # names off the screen are data, as in list_controls
    got, _ = await call(r, s, "click_number", "b", number=tag(r, 2))
    assert got["ok"] and clicks(r) == [(622, 322)] and not r.mgr._last_error


async def test_the_one_control_with_that_name_is_clicked_at_once(numbered):
    r, s, _ = await numbered(t=[button(1, *BOXES[0], label="Notifications"), button(2, *BOXES[1], label="Settings"), button(3, *BOXES[2], label="")])
    got, _ = await call(r, s, "click_control", "a", what="the settings icon")
    assert got["ok"] and clicks(r) == [(622, 322)]


async def test_two_controls_with_that_name_are_told_apart_in_the_picture(numbered):
    r, s, _ = await numbered(t=tree(label="Edit"))
    got, parts = await call(r, s, "click_control", "a", what="edit button")
    assert not got["ok"] and parts and not clicks(r)


async def test_a_number_from_memory_is_never_clicked(numbered):
    r, s, _ = await numbered()
    got, parts = await call(r, s, "click_number", "a", number=42)       # before any picture
    assert not got["ok"] and parts and not clicks(r)
    good = tag(r, 1)
    await another(s)                                                    # another request: the same number is good for nothing
    got, parts = await call(r, s, "click_number", "b", number=good)
    assert not got["ok"] and parts and not clicks(r)
    got, _ = await call(r, s, "click_number", "c", number=tag(r, 1))
    assert got["ok"] and clicks(r) == [(222, 322)]


async def test_a_control_that_has_gone_or_is_another_one_now_is_not_clicked(numbered):
    r, s, _ = await numbered()
    await call(r, s, "click_control", "a", what="blue button")
    n, r.daemon.tree = tag(r, 1), tree(label="Send")
    got, parts = await call(r, s, "click_number", "b", number=n)
    assert not got["ok"] and parts and not clicks(r)
    r.daemon.tree = []
    got, parts = await call(r, s, "click_number", "c", number=n)
    assert not got["ok"] and parts and "does not tell the Mac" in got["error"] and not clicks(r)


@pytest.mark.parametrize("bad", ["blue", None, 1e400])
async def test_something_that_is_no_number_is_refused(numbered, bad):
    r, s, _ = await numbered()
    got, _ = await call(r, s, "click_number", "a", number=bad)
    assert not got["ok"] and not clicks(r)


async def test_a_button_is_pressed_once_a_request(numbered):
    r, s, _ = await numbered()
    await call(r, s, "click_control", "a", what="blue button")
    n, other = tag(r, 1), tag(r, 2)
    await call(r, s, "click_number", "b", number=n)
    got, _ = await call(r, s, "click_number", "c", number=n)
    assert got["ok"] and "already clicked" in got["output"] and clicks(r) == [(222, 322)]
    got, _ = await call(r, s, "click_number", "d", number=other)         # another control is another thing they asked for
    assert got["ok"] and clicks(r)[-1] == (622, 322)


@pytest.mark.parametrize("said", ["click the plus three times", "press it twice", "appuie deux fois dessus", "keep clicking the arrow"])
async def test_a_button_is_pressed_as_often_as_the_user_asked(numbered, said):
    r, s, _ = await numbered(said=said)
    await call(r, s, "click_control", "a", what="plus")
    for i in range(3):
        await call(r, s, "click_number", f"b{i}", number=tag(r, 1))
    assert clicks(r) == [(222, 322)] * 3


async def test_the_gate_reads_the_controls_own_name(numbered):
    r, s, _ = await numbered(t=[button(1, *BOXES[0], label="Delete account")])
    await call(r, s, "click_control", "a", what="blue button")
    got, _ = await call(r, s, "click_number", "b", number=tag(r, 1))
    assert r.asked and not got["ok"] and not clicks(r)                  # asked on screen, and declined


async def test_an_app_that_is_denied_gets_no_numbers(numbered):
    r, s, screen = await numbered()
    r.orch.gate.is_denied_app = lambda name: True
    j = screen.jpeg()
    assert await r.mgr._with_numbers(j) == j and not r.mgr.router.marks.live


async def test_the_running_video_has_no_numbers_in_it(numbered):
    r, s, screen = await numbered()
    assert s.realtime("video")[-1].data == screen.jpeg() and not r.mgr.router.marks.live


def test_the_model_is_told_about_numbers_only_when_that_is_on():
    for on in (True, False):
        c = GeminiLiveClient(LiveSettings(click_numbers=on)).build_config("", [])
        names = {f.name for f in c.tools[0].function_declarations}
        assert ("click_control" in str(c.system_instruction)) is on and ({"click_control", "click_number"} <= names) is on


# -- hanging up ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("said,ends", [("Click the blue button.", False), ("Go to sleep now please", True), ("Thanks, that will be all", True),
                                       ("Open Chrome", False), ("End the conversation", True),
                                       ("Arrête d'écouter", True), ("À bientôt", True), ("Turn yourself off", True), ("Leave me alone", True)])
async def test_the_conversation_is_not_ended_unless_the_user_said_something_like_goodbye(numbered, said, ends):
    r, s, _ = await numbered(said=said)
    s.push(tool_call("end_session", {}, id="e"))
    await spin(200)
    assert s.responses()[-1].response["ok"] is ends and r.mgr.active is not ends


async def test_after_a_click_it_does_not_hang_up_by_itself(numbered):
    r, s, _ = await numbered(said="the blue one please")
    await call(r, s, "click_control", "a", what="blue button")
    await call(r, s, "click_number", "b", number=tag(r, 1))
    got, _ = await call(r, s, "end_session", "c")
    assert not got["ok"] and r.mgr.active


# -- found in review, 24 Dec 2026 ----------------------------------------------------------------------------------
async def test_the_whole_name_is_looked_for_before_the_kind_of_thing_is_dropped(numbered):
    r, s, _ = await numbered(t=[button(1, *BOXES[0], label="Center"), button(2, *BOXES[1], label="Control Center")])
    got, _ = await call(r, s, "click_control", "a", what="the control center")
    assert got["ok"] and clicks(r) == [(622, 322)]


async def test_a_name_with_a_picture_in_it_is_not_cut_short(numbered):
    r, s, _ = await numbered(t=[button(1, *BOXES[0], label="Insert")])
    got, parts = await call(r, s, "click_control", "a", what="insert image")
    assert not got["ok"] and parts and not clicks(r)


async def test_one_name_is_not_the_only_one_while_controls_are_unread(numbered):
    r, s, _ = await numbered(t=[button(1, *BOXES[0], label="Close")])
    plain = r.mgr.router._world
    async def cut_short(*a, **k):
        return {**await plain(*a, **k), "tree_complete": False}
    r.mgr.router._world = cut_short
    got, parts = await call(r, s, "click_control", "a", what="close")
    assert not got["ok"] and parts and not clicks(r)


async def test_a_control_clicked_by_name_is_pressed_once_too(numbered):
    r, s, _ = await numbered(t=[button(1, *BOXES[0], label="Mute"), button(2, *BOXES[1], label="")], said="click the mute icon")
    for i in range(4):
        got, _ = await call(r, s, "click_control", f"a{i}", what="mute icon")
        assert got["ok"]
    assert clicks(r) == [(222, 322)]


@pytest.mark.parametrize("said,then,n", [("click next and then finish", "Finish", 2), ("click next", "Finish", 1), ("click mute", "Unmute", 1)])
async def test_another_button_in_the_same_place_is_clicked_only_if_it_was_asked_for(numbered, said, then, n):
    first = "Mute" if then == "Unmute" else "Next"
    r, s, _ = await numbered(t=[button(1, *BOXES[0], label=first)], said=said)
    await call(r, s, "click_control", "a", what=first)
    r.daemon.tree = [button(1, *BOXES[0], label=then)]
    await call(r, s, "click_control", "b", what=then)
    assert len(clicks(r)) == n


async def test_a_right_click_stays_one_when_the_number_is_given(numbered):
    r, s, _ = await numbered(said="right click the blue button")
    await call(r, s, "click_control", "a", what="blue button", button="right", clicks=1)
    await call(r, s, "click_number", "b", number=tag(r, 1), button="left", clicks=1)
    assert [p["button"] for m, p in r.daemon.calls if m == "hid.click"] == ["right"]


async def test_what_lies_on_top_of_the_control_is_what_the_gate_reads(numbered):
    x, y, w, h = BOXES[0]
    r, s, _ = await numbered(t=[button(1, x, y, w, h, label="Settings"), button(2, x + 5, y + 5, w - 10, h - 10, label="Delete")], said="click settings")
    got, _ = await call(r, s, "click_control", "a", what="settings icon")
    assert r.asked and not got["ok"] and not clicks(r)


async def test_a_nameless_control_in_a_list_that_moved_is_looked_at_again(numbered):
    r, s, _ = await numbered(t=tree(label=""), said="click the box next to milk")
    await call(r, s, "click_control", "a", what="box next to milk")
    n = tag(r, 1)
    r.daemon.tree = tree(label="")[:-1]                                 # a row went away: this place may be another row now
    got, parts = await call(r, s, "click_number", "b", number=n)
    assert not got["ok"] and parts and not clicks(r)
    got, _ = await call(r, s, "click_number", "c", number=tag(r, 1))
    assert got["ok"] and clicks(r) == [(222, 322)]


async def test_a_number_from_another_app_is_not_clicked(numbered):
    r, s, _ = await numbered()
    await call(r, s, "click_control", "a", what="blue button")
    n, r.daemon.front = tag(r, 1), "Mail"
    got, _ = await call(r, s, "click_number", "b", number=n)
    assert not got["ok"] and not clicks(r)


async def test_numbers_are_gone_after_a_scroll(numbered):
    r, s, _ = await numbered()
    await call(r, s, "click_control", "a", what="blue button")
    n = tag(r, 1)
    got, _ = await call(r, s, "scroll_xy", "b", x=500, y=500, dy=-300)
    assert got["ok"] and not r.mgr.router.marks.live
    got, _ = await call(r, s, "click_number", "c", number=n)
    assert not got["ok"] and not clicks(r)


async def test_a_numbered_answer_that_could_not_be_sent_does_not_ask_for_a_number(numbered):
    r, s, _ = await numbered()
    keep, s.send_tool_response = s.send_tool_response, None             # the line is down
    s.push(tool_call("click_control", {"what": "blue button"}, id="a"))
    await spin(200)
    s.send_tool_response = keep
    assert [p["error"] for _, p in r.mgr._unsent] == ["not clicked: the connection was being renewed. Call it again now"]
    assert not r.mgr.router.marks.live


def test_what_hangs_outside_the_window_has_a_number_and_what_has_no_size_has_none():
    w = {**world([button(1, 1300, 300, 16, 16, label="", role="AXCheckBox"), button(2, 0, 0, 0, 0, label="Send")]), "window": {"title": "", "bounds": [100, 100, 900, 700]}}
    assert [e["id"] for e in taggable(w, G)] == ["e1"]
