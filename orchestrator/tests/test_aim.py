"""A point the model gives is checked against the screen before it is clicked (`live/aim.py`).

What the checks answer to (gemini-4-live, 24 Dec 2026): after its first click the model sends that click's numbers again,
whatever it has been shown since, and once told so it lands about 30 points beside the target.
"""
import base64
import io

import numpy as np
import pytest
from PIL import Image, ImageDraw

from voice_os.live.aim import REACH, Spots, changed_places, control_at, flat, moved, nearest, patch, pixels, unchanged
from voice_os.live.coord_mapper import DisplayGeometry

from fakes import FakeDaemon
from live_fakes import server, tool_call
from skydive_rig import make_rig, spin

G = DisplayGeometry(0, 0, 1440, 900, 2.0)
W, H = 1280, 800                                    # the picture is smaller than the display, as the real one is


def button(i, x, y, w=44, h=44, label=None, enabled=True, role="AXButton"):
    return {"id": f"e{i}", "role": role, "label": label if label is not None else f"Tool {i}", "enabled": enabled, "focused": False,
            "frame": [x, y, w, h]}


def units(px, py):
    """A point of the display in the model's 0..1000."""
    return {"x": px / 1439 * 1000, "y": py / 899 * 1000}


class Screen:
    """A display with round buttons on it, one of them blue; `words` are drawn but are no control."""
    def __init__(self, boxes, lit=0, words=(), clock=None):
        self.boxes, self.lit, self.words, self.n, self.clock = list(boxes), lit, list(words), 0, clock

    def jpeg(self):
        im = Image.new("RGB", (W, H), "#f4f4f6")
        d = ImageDraw.Draw(im)
        k = W / 1440
        for i, (x, y, w, h) in enumerate(self.boxes):
            d.ellipse((x * k, y * k, (x + w) * k, (y + h) * k), fill="#1f6feb" if i == self.lit else "#b9bdc6")
        for x, y in self.words:
            d.text((x * k, y * k), "Report 2026", fill="black")
        if self.clock is not None:                  # the menu bar's clock, above the window: another second in every picture
            self.clock += 1
            d.rectangle((1180, 2, 1180 + 8 * (self.clock % 9 + 1), 18), fill="black")
        b = io.BytesIO()
        im.save(b, "JPEG", quality=80)
        return b.getvalue()

    def meta(self, since=None):
        """As the daemon answers: a screen that is as the caller last saw it comes back without its pixels."""
        h = f"s{self.lit}-{len(self.boxes)}-{len(self.words)}-{self.clock}"
        m = {"changed": h != since, "frame_hash": h, "width": W, "height": H, "dirty_tiles": 9 if h != since else 0, "total_tiles": 100,
             "display": {"x": 0, "y": 0, "width": 1440, "height": 900, "scale": 2.0}}
        return {**m, "jpeg_b64": base64.b64encode(self.jpeg()).decode()} if h != since else m


class Daemon(FakeDaemon):
    def __init__(self, screen, **kw):
        super().__init__(**kw)
        self.screen = screen

    def snap(self):
        w = super().snap()
        return {**w, "window": {**w["window"], "bounds": [0, 40, 1440, 860]}}

    async def call(self, method, timeout=10.0, **params):
        if method == "screen.capture_frame":
            self.calls.append((method, params))
            return self.screen.meta(params.get("since_hash") if params.get("only_if_changed") else None)
        return await super().call(method, timeout=timeout, **params)


BOXES = [(200, 300, 44, 44), (600, 300, 44, 44), (1000, 300, 44, 44)]


@pytest.fixture
def palette(cfg, tmp_path, monkeypatch):
    async def make(boxes=BOXES, words=(), tree=None, snap=True, recheck=True, clock=None):
        screen = Screen(boxes, words=words, clock=clock)
        tree = tree if tree is not None else [button(i + 1, *b) for i, b in enumerate(boxes)]
        r = make_rig(cfg, tmp_path, monkeypatch, daemon=Daemon(screen, front="Palette", title="Palette", tree=tree))
        r.mgr.s.click_snap, r.mgr.s.click_recheck = snap, recheck
        assert await r.mgr.start_session()
        await spin()
        await r.mgr._send_frame(force=True)          # the model has seen the screen
        s = r.conn.sessions[0]
        s.push(server(input_text="click the blue button"))
        return r, s, screen
    return make


def clicks(r):
    return [(round(p["x"]), round(p["y"])) for m, p in r.daemon.calls if m == "hid.click"]


async def click(r, s, px, py, id, same=False):
    """A click the model asks for: for a new request of the user's, unless it belongs to the one before (`same`)."""
    if not same:
        s.push(server(turn_complete=True)); await spin(60)
        s.push(server(input_text="click the blue button")); await spin(60)
    s.push(tool_call("click_xy", units(px, py), id=id))
    await spin(200)
    return s.responses()[-1]


# -- the one control right beside a point ----------------------------------------------------------------

def test_a_point_beside_one_control_is_that_control():
    at = nearest([button(1, 200, 300), button(2, 600, 300)], 188, 322)
    assert at is not None and (at.x, at.y, at.label) == (222, 322, "Tool 1") and at.by == 34


@pytest.mark.parametrize("px, py, why", [(210, 310, "it is on the control"), (200 - REACH - 2, 322, "too far"),
                                         (400, 500, "nothing near")])
def test_a_point_that_needs_no_help_gets_none(px, py, why):
    assert nearest([button(1, 200, 300), button(2, 600, 300)], px, py) is None, why


def test_two_controls_about_as_near_are_not_chosen_between():
    close = [button(1, 200, 300), button(2, 252, 300)]             # a toolbar: 8 points between two buttons
    assert nearest(close, 248, 322) is None
    assert nearest(close, 190, 322).label == "Tool 1"               # at its outer end only one is near


def test_a_control_that_is_switched_off_is_not_a_target():
    assert nearest([button(1, 200, 300, enabled=False)], 190, 322) is None
    assert nearest([button(1, 200, 300, enabled=False), button(2, 150, 300, 30, 44)], 190, 322).label == "Tool 2"


def test_a_wide_control_is_clicked_at_its_nearest_point_not_its_middle():
    at = nearest([button(1, 300, 100, 600, 30, label="Search", role="AXTextField")], 700, 140)
    assert (at.x, at.y) == (700, 115) and at.by == 25                # a slider or a field: the middle is another place


def test_the_smallest_control_under_a_point_is_the_one_it_is_on():
    tree = [button(1, 0, 0, 1000, 600, label="Editor", role="AXTextArea"), button(2, 200, 300)]
    assert control_at(tree, 210, 310)["label"] == "Tool 2" and control_at(tree, 50, 50)["label"] == "Editor"
    assert control_at(tree, 1200, 700) is None


# -- what a picture says about a point -----------------------------------------------------------------

def test_a_patch_is_cut_where_the_point_is_on_the_display():
    img = pixels(Screen(BOXES, lit=1).jpeg())
    blue, grey, nothing = patch(img, G, 622, 322, 5), patch(img, G, 222, 322, 5), patch(img, G, 400, 500, 5)
    assert blue[..., 2].mean() > 200 > blue[..., 0].mean() and abs(grey[..., 0].mean() - 185) < 12 and nothing.mean() > 235


def test_nothing_drawn_is_flat_and_an_edge_or_words_are_not():
    img = pixels(Screen(BOXES, words=[(400, 500)]).jpeg())
    assert flat(patch(img, G, 188, 322, 5))                        # 12 points left of a button
    assert not flat(patch(img, G, 201, 322, 5))                    # on its edge
    assert not flat(patch(img, G, 410, 506, 5))                    # on the words
    assert not flat(None) and not flat(patch(img, G, 5000, 5000, 5))
    lit = pixels(Screen(BOXES, lit=2).jpeg())                       # a saturated colour bleeds into the JPEG around it
    assert flat(patch(lit, G, 990, 336, 5)) and not flat(patch(lit, G, 1003, 322, 5))


def test_the_same_screen_pictured_twice_has_not_moved_and_a_button_that_went_grey_has():
    a, a2, b = (pixels(Screen(BOXES, lit=n).jpeg()) for n in (0, 0, 1))
    assert not moved(patch(a, G, 222, 322, 10), patch(a2, G, 222, 322, 10))
    assert moved(patch(a, G, 222, 322, 10), patch(b, G, 222, 322, 10))
    assert not moved(patch(a, G, 1022, 322, 10), patch(b, G, 1022, 322, 10))
    assert not moved(None, patch(b, G, 222, 322, 10))               # no earlier picture: nothing is known to have changed


def test_a_picture_that_will_not_open_decides_nothing():
    assert pixels(b"\xff\xd8fakejpeg") is None and pixels(None) is None and pixels(b"") is None


def test_the_places_that_changed_are_given_in_the_models_units():
    a, b = pixels(Screen(BOXES, lit=0).jpeg()), pixels(Screen(BOXES, lit=2).jpeg())
    places = changed_places(a, b)
    want = [(222 / 1440 * 1000, 322 / 900 * 1000), (1022 / 1440 * 1000, 322 / 900 * 1000)]
    assert len(places) == 2
    for wx, wy in want:
        assert any(abs(x - wx) <= 12 and abs(y - wy) <= 15 for x, y in places), places


def test_a_screen_that_changed_all_over_or_not_at_all_has_no_places():
    a = pixels(Screen(BOXES).jpeg())
    assert changed_places(a, a) == [] and changed_places(a, None) == []
    other = np.full_like(a, 30)                                     # another page
    assert changed_places(a, other) == []
    many = pixels(Screen([(100 + i * 120, 100 + (i % 5) * 140, 44, 44) for i in range(10)], lit=-1).jpeg())
    assert changed_places(pixels(Screen([], lit=-1).jpeg()), many) == []    # ten places is not a short list


# -- the points clicked before ------------------------------------------------------------------------

def test_a_spot_is_the_same_within_a_few_points_and_for_ten_minutes():
    s = Spots()
    s.add(500, 400, b"a", 0.0)
    assert s.at(505, 404, 1.0).seen == b"a" and s.at(520, 400, 1.0) is None and s.at(500, 400, 700.0) is None
    s.add(502, 401, b"b", 2.0)                                      # clicked again: one spot, the newer picture
    assert len(s.all) == 1 and s.at(500, 400, 3.0).seen == b"b"
    s.forget(s.at(500, 400, 3.0))
    assert s.at(500, 400, 3.0) is None
    for i in range(40):
        s.add(i * 50, 0, None, 5.0)
    assert len(s.all) == 24                                         # a conversation's last few, not all of them


def test_another_point_of_the_same_control_is_the_same_place():
    s = Spots()
    s.add(1017, 211, b"a", 0.0)
    assert s.at(1032, 211, 1.0) is None                             # 15 points away
    assert s.at(1032, 211, 1.0, button(1, 1010, 190)).seen == b"a"  # but on the button that was clicked
    assert s.at(1032, 211, 1.0, button(2, 1060, 190)) is None


def test_unchanged_means_nothing_different_anywhere_and_unknown_is_not_unchanged():
    a, a2, b = (pixels(Screen(BOXES, lit=n).jpeg()) for n in (0, 0, 1))
    assert unchanged(a, a2) and not unchanged(a, b) and not unchanged(None, a) and not unchanged(a, None)


# -- in a conversation --------------------------------------------------------------------------------

async def test_a_click_just_beside_a_button_lands_on_it_and_says_so(palette):
    r, s, _ = await palette()
    answer = await click(r, s, 188, 322, "a")                       # 12 points left of the first button, on nothing
    assert clicks(r) == [(222, 322)]
    assert answer.response["ok"] and "34 points" in answer.response["note"] and "Tool 1" in answer.response["note"]
    await r.mgr.stop_session()


async def test_a_click_on_a_button_or_far_from_any_is_left_where_it_was_put(palette):
    r, s, _ = await palette()
    await click(r, s, 210, 310, "a")
    await click(r, s, 400, 600, "b")
    assert clicks(r) == [(210, 310), (400, 600)]
    looks = [p for m, p in r.daemon.calls if m == "screen.capture_frame" and "since_hash" not in p]
    assert looks and all(p.get("shows_cursor") is False for p in looks)     # its own looks never have the pointer in them:
    order = [m if m == "hid.click" else "look" for m, p in r.daemon.calls   # it rests on the place that is compared
             if m == "hid.click" or m == "screen.capture_frame" and "since_hash" not in p]
    assert order[:2] == ["look", "hid.click"]                       # one look before a click on a point, to know it by later
    await r.mgr.stop_session()


async def test_a_click_on_something_drawn_beside_a_button_is_not_moved(palette):
    r, s, _ = await palette(words=[(140, 316)])                     # words end 12 points left of the button: they may be the target
    await click(r, s, 188, 322, "a")
    assert clicks(r) == [(188, 322)]
    await r.mgr.stop_session()


async def test_between_two_buttons_of_a_toolbar_the_click_is_not_moved(palette):
    boxes = [(200, 300, 44, 44), (252, 300, 44, 44)]
    r, s, _ = await palette(boxes=boxes)
    await click(r, s, 248, 322, "a")
    assert clicks(r) == [(248, 322)]
    await r.mgr.stop_session()


async def test_the_gate_is_told_which_control_the_click_ends_on(palette):
    tree = [button(1, 200, 300, label="Delete account")]
    r, s, _ = await palette(boxes=BOXES[:1], tree=tree)
    await click(r, s, 188, 322, "a")
    assert r.asked and "Delete account" in r.asked[0] and clicks(r) == []       # asked about by name, as a click on it is
    await r.mgr.stop_session()


async def test_the_same_point_again_is_clicked_when_the_screen_changed_but_not_there(palette):
    r, s, screen = await palette(boxes=BOXES + [(600, 600, 44, 44)])
    await click(r, s, 1022, 322, "a")                               # "next": the page turns, the button stays as it is
    screen.lit = 3
    answer = await click(r, s, 1022, 322, "b")
    assert clicks(r) == [(1022, 322), (1022, 322)] and answer.response["ok"]
    await r.mgr.stop_session()


async def test_a_click_that_changed_nothing_is_not_made_twice_at_the_same_place(palette):
    """Measured on the real screen: told it had missed, the model clicked the same near miss twelve times."""
    r, s, _ = await palette()
    await click(r, s, 622, 322, "a")                                # a grey button: nothing happens
    answer = await click(r, s, 622, 322, "b")
    assert clicks(r) == [(622, 322)]
    assert answer.response["ok"] is False and "changed nothing" in answer.response["error"] and answer.parts
    answer = await click(r, s, 622, 322, "c")                       # it means it: clicked
    assert clicks(r) == [(622, 322), (622, 322)] and answer.response["ok"]
    await r.mgr.stop_session()


async def test_a_click_the_screen_did_not_react_to_says_so_with_the_screen_as_it_is(palette):
    r, s, screen = await palette()
    answer = await click(r, s, 622, 322, "a")                       # a grey button
    assert clicks(r) == [(622, 322)] and answer.response["ok"]
    assert "did not change" in answer.response["note"] and answer.parts[0].inline_data.mime_type == "image/jpeg"
    answer = await click(r, s, 1022, 322, "b", same=True)           # its second try, the same request: said once
    assert clicks(r)[-1] == (1022, 322) and "note" not in answer.response and not answer.parts
    await r.mgr.stop_session()


async def test_a_click_the_screen_reacted_to_is_just_done(palette):
    r, s, screen = await palette()
    call = r.daemon.call

    async def game(method, timeout=10.0, **params):
        if method == "hid.click":
            screen.lit = 2
        return await call(method, timeout=timeout, **params)
    r.daemon.call = r.orch.daemon.call = game
    answer = await click(r, s, 222, 322, "a")
    assert answer.response["ok"] and "note" not in answer.response and not answer.parts
    await r.mgr.stop_session()


async def test_a_missing_picture_is_never_read_as_nothing_changed(palette):
    """Told "nothing changed" after a click that did work, a model clicks Send again."""
    r, s, screen = await palette()
    screen.jpeg = lambda: b"\xff\xd8not a picture"
    answer = await click(r, s, 622, 322, "a")
    assert answer.response["ok"] and "note" not in answer.response and not answer.parts
    await r.mgr.stop_session()


async def test_the_same_changed_place_is_asked_about_again_later_but_not_at_once(palette):
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")
    screen.lit = 2
    await click(r, s, 222, 322, "b")                                # stopped
    r.clock.t += 60                                                 # another request, a minute on: the old numbers again
    answer = await click(r, s, 222, 322, "c")
    assert clicks(r) == [(222, 322)] and "NOT clicked" in answer.response["error"]
    r.clock.t += 5
    answer = await click(r, s, 222, 322, "d")                       # and again at once: that is what it means
    assert clicks(r) == [(222, 322), (222, 322)] and answer.response["ok"]
    await r.mgr.stop_session()


async def test_another_point_of_a_button_that_changed_is_not_clicked_either(palette):
    r, s, screen = await palette()
    await click(r, s, 215, 322, "a")
    screen.lit = 2
    answer = await click(r, s, 232, 320, "b")                       # 17 points from the first click, on the same button
    assert clicks(r) == [(215, 322)] and "NOT clicked" in answer.response["error"] and "x=7" in answer.response["note"]
    await r.mgr.stop_session()


async def test_the_same_point_again_is_not_clicked_once_the_screen_there_has_changed(palette):
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")                                # the blue button; the game lights the third one
    screen.lit = 2
    answer = await click(r, s, 222, 322, "b")                       # the model sends the same numbers again
    assert clicks(r) == [(222, 322)]
    assert answer.response["ok"] is False and "NOT clicked" in answer.response["error"]
    assert "x=7" in answer.response["note"] and "y=3" in answer.response["note"], answer.response["note"]     # where it went: (710, 358)
    assert "x=15" not in answer.response["note"]                    # not the place it is being told to leave
    assert answer.parts and answer.parts[0].inline_data.mime_type == "image/jpeg"       # and the screen as it is now
    await r.mgr.stop_session()


async def test_it_is_asked_once_and_the_same_point_a_third_time_is_clicked(palette):
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")
    screen.lit = 2
    await click(r, s, 222, 322, "b")
    answer = await click(r, s, 222, 322, "c")                       # a switch pressed twice: it means this point
    assert clicks(r) == [(222, 322), (222, 322)] and answer.response["ok"]
    await r.mgr.stop_session()


async def test_told_once_it_comes_near_and_the_click_lands(palette):
    """The whole of what was measured: the old numbers, then about 30 points beside the new place."""
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")
    screen.lit = 2
    await click(r, s, 222, 322, "b")
    await click(r, s, 990, 336, "c")                                # 10 points left of the third button
    assert clicks(r) == [(222, 322), (1022, 322)]
    await r.mgr.stop_session()


async def test_a_refused_point_is_not_a_finished_request(palette):
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")
    screen.lit = 2
    await click(r, s, 222, 322, "b")
    s.push(server(turn_complete=True)); await spin(200)
    assert r.daemon.huds[-1][1] != "done"
    await r.mgr.stop_session()


async def test_switched_off_every_point_is_clicked_as_given(palette):
    r, s, screen = await palette(snap=False, recheck=False)
    await click(r, s, 188, 322, "a")
    await click(r, s, 222, 322, "b")
    screen.lit = 2
    await click(r, s, 222, 322, "c")
    assert clicks(r) == [(188, 322), (222, 322), (222, 322)]
    await r.mgr.stop_session()


async def test_the_snap_is_off_unless_asked_for_and_the_second_look_is_on(cfg):
    """On the real screen the snap fired twice, both times onto a wrong button (24 Dec 2026)."""
    from voice_os.live.gemini_live_client import LiveSettings
    from voice_os.live.tools import LiveToolRouter
    assert LiveSettings().click_snap is False and LiveSettings().click_recheck is True
    assert LiveToolRouter(None).snap is False and LiveToolRouter(None).recheck is True


async def test_without_the_snap_a_near_miss_is_clicked_where_it_was_put_and_old_numbers_are_still_stopped(palette):
    r, s, screen = await palette(snap=False)
    await click(r, s, 188, 322, "a")
    await click(r, s, 222, 322, "b")
    screen.lit = 2
    answer = await click(r, s, 222, 322, "c")
    assert clicks(r) == [(188, 322), (222, 322)] and "NOT clicked" in answer.response["error"]
    await r.mgr.stop_session()


async def test_a_clock_outside_the_window_is_not_a_place_that_changed(palette):
    """Measured on the real screen: the menu bar's clock was among the places, and the model clicked at its x."""
    r, s, screen = await palette(clock=0)
    await click(r, s, 222, 322, "a")
    screen.lit = 2
    answer = await click(r, s, 222, 322, "b")
    assert "NOT clicked" in answer.response["error"]
    assert "x=7" in answer.response["note"] and "x=9" not in answer.response["note"], answer.response["note"]
    await r.mgr.stop_session()


async def test_with_a_clock_ticking_a_click_that_did_nothing_in_the_window_still_says_so(palette):
    r, s, screen = await palette(clock=0)
    answer = await click(r, s, 622, 322, "a")                       # a grey button; the clock moves on, the window does not
    assert answer.response["ok"] and "did not change" in answer.response["note"] and answer.parts
    answer = await click(r, s, 622, 322, "b")                       # and the same place again is stopped
    assert clicks(r) == [(622, 322)] and "changed nothing" in answer.response["error"]
    await r.mgr.stop_session()


def test_places_and_unchanged_look_only_inside_the_window_when_given_one():
    a, b = pixels(Screen(BOXES, lit=0, clock=0).jpeg()), pixels(Screen(BOXES, lit=2, clock=4).jpeg())
    window = [0, 40, 1440, 860]
    assert len(changed_places(a, b)) == 3 and len(changed_places(a, b, G, window)) == 2
    same = pixels(Screen(BOXES, lit=0, clock=6).jpeg())
    assert not unchanged(a, same) and unchanged(a, same, G, window)
    assert unchanged(a, same, G, [0, 40, 1440, 860]) and not unchanged(a, b, G, window)


async def test_once_a_request_has_clicked_its_later_points_are_not_questioned(palette):
    """Seen with the real model: the same call again after a hit, and "click where the screen changed" sent it on through
    ten buttons. What the click has just changed is not somewhere the user asked to click."""
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")                                # the request's click
    screen.lit = 2
    answer = await click(r, s, 222, 322, "b", same=True)            # sent again by itself: as before this code, clicked
    assert clicks(r) == [(222, 322), (222, 322)] and answer.response["ok"] and not answer.parts
    await r.mgr.stop_session()


async def test_a_request_is_questioned_twice_at_most(palette):
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")
    await click(r, s, 622, 322, "b")
    screen.lit = 2
    one = await click(r, s, 222, 322, "c")                          # changed there: stopped
    screen.lit = 0
    two = await click(r, s, 622, 322, "d", same=True)               # as it was before that click: stopped
    three = await click(r, s, 1022, 322, "e", same=True)
    assert "NOT clicked" in one.response["error"] and "NOT clicked" in two.response["error"] and three.response["ok"]
    assert clicks(r)[2:] == [(1022, 322)]
    await r.mgr.stop_session()


async def test_with_no_picture_to_look_at_the_point_stands(palette):
    r, s, screen = await palette()
    screen.jpeg = lambda: b"\xff\xd8not a picture"
    await click(r, s, 188, 322, "a")
    await click(r, s, 188, 322, "b")
    assert clicks(r) == [(188, 322), (188, 322)]
    await r.mgr.stop_session()


async def test_a_new_conversation_knows_nothing_of_the_last_ones_clicks(palette):
    r, s, screen = await palette()
    await click(r, s, 222, 322, "a")
    await r.mgr.stop_session()
    assert not r.mgr.router.spots.all and r.mgr.router.clicked_from is None
