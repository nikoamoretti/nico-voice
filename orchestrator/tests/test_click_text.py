"""Clicking on words: which of several lines is meant, what is tried when the words are not found, and what is never guessed.

Each case is from Nico's sessions (16 to 23 Dec 2026): the model asked for one word that several lines had, a search that took
longer than the wait and came back as an empty error, a menu and a button without visible words that were never looked at.
"""
import asyncio

import pytest

from voice_os.live.tools import pick_match, spoken_words

from fakes import FakeDaemon, frame_meta
from live_fakes import server, tool_call
from skydive_rig import make_rig, spin

SMALL = {"text": "(Recommended) Small model - fastest to train", "x": 868.5, "y": 873.6, "score": 721}
PRESET = {"text": "(Recommended) Full preset: 400 steps overnight", "x": 868.6, "y": 207.6, "score": 711}
POWER = {"text": "(Recommended) Plugging into AC power now", "x": 400.0, "y": 667.0, "score": 716}
SAID = "Click on Recommended plugging into a C Power now."


# -- which line -----------------------------------------------------------------------------------------
def test_the_only_match_is_the_one():
    assert pick_match([SMALL], "Recommended", "") == 0


def test_the_users_own_words_choose_between_lines_that_share_the_word_asked_for():
    assert pick_match([SMALL, PRESET, POWER], "Recommended", SAID) == 2


def test_lines_the_users_words_cannot_tell_apart_are_not_guessed():
    assert pick_match([SMALL, PRESET, POWER], "Recommended", "Click on recommended.") is None
    assert pick_match([SMALL, PRESET], "Recommended", SAID) is None             # the line that was meant is not among them


def test_a_button_that_says_exactly_that_wins_over_sentences_that_contain_it():
    button = {"text": "Recommended", "x": 1.0, "y": 2.0, "score": 1000}
    assert pick_match([PRESET, button, SMALL], "Recommended", "Click recommended.") == 1


def test_the_same_words_twice_on_screen_is_not_a_question():
    a, b = {"text": "Sign in", "x": 1.0, "y": 2.0, "score": 1000}, {"text": "Sign in", "x": 9.0, "y": 900.0, "score": 1000}
    assert pick_match([a, b], "Sign in", "Click sign in.") == 0


def test_more_of_the_users_words_beat_a_shorter_exact_line():
    nav = {"text": "Présidentielle 2027", "x": 1.0, "y": 2.0, "score": 1000}
    live_blog = {"text": "EN DIRECT - Présidentielle 2027 : le débat", "x": 5.0, "y": 6.0, "score": 760}
    assert pick_match([nav, live_blog], "Présidentielle 2027", "Okay, open En direct presidentielle 2027.") == 1


def test_matches_without_a_score_still_work():
    assert pick_match([{"text": "LIVE broadcast", "x": 1, "y": 2}], "live", "") == 0


def test_the_words_that_say_what_to_click_not_how():
    assert spoken_words("Can you please click on the Nvidia scandal article?") == ["nvidia", "scandal"]
    assert spoken_words("Yeah, so do it.") == []
    assert spoken_words("Ouvre l'article sur l'élection présidentielle") == ["election", "presidentielle"]


# -- through the conversation ------------------------------------------------------------------------------
class Screen(FakeDaemon):
    """A window whose lines are `lines`; `slow` makes the search outlast the wait."""
    def __init__(self, lines=(), slow=False, **kw):
        super().__init__(**kw)
        self.lines, self.slow = list(lines), slow

    async def call(self, method, timeout=10.0, **kw):
        if method != "ocr.find_text":
            return await super().call(method, timeout=timeout, **kw)
        self.calls.append((method, kw))
        if self.slow:
            raise asyncio.TimeoutError()
        words = kw["query"].lower().split()
        hits = [m for m in self.lines if sum(w in m["text"].lower() for w in words) * 2 >= len(words)]
        return {"ok": bool(hits), "matches": hits, "count": len(hits)}


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    return lambda **kw: make_rig(cfg, tmp_path, monkeypatch, **kw)


async def live(rig, daemon):
    r = rig(daemon=daemon)
    assert await r.mgr.start_session()
    await spin()
    return r, r.conn.sessions[0]


async def ask(s, said, text, id="c1"):
    s.push(server(input_text=said, status="IN_PROGRESS"))
    s.push(tool_call("click_text", {"text": text}, id=id)); await spin(150)
    return s.responses()[-1].response


def clicks(d):
    return [(p["x"], p["y"]) for m, p in d.calls if m == "hid.click"]


async def test_the_line_the_user_named_is_clicked(rig):
    d = Screen([SMALL, PRESET, POWER], front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert (await ask(s, SAID, "Recommended"))["ok"]
    assert clicks(d) == [(400.0, 667.0)]
    await r.mgr.stop_session()


async def test_several_lines_and_nothing_to_choose_by_clicks_nothing_and_names_them(rig):
    d = Screen([SMALL, PRESET], front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    out = await ask(s, "Click on recommended.", "Recommended")
    assert not out["ok"] and clicks(d) == []
    assert "Small model" in out["error"] and "Full preset" in out["error"] and "more of" in out["error"]
    await r.mgr.stop_session()


async def test_a_search_that_takes_too_long_says_so(rig):
    d = Screen(slow=True, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    out = await ask(s, SAID, "Recommended")
    assert not out["ok"] and "too long" in out["error"] and "again" in out["error"] and clicks(d) == []
    await r.mgr.stop_session()


async def test_words_the_model_got_wrong_are_found_by_what_the_user_said(rig):
    d = Screen([{"text": "U.S. tightens chip export ban", "x": 300.0, "y": 420.0, "score": 500}], frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert (await ask(s, "Click on the article about the chip export ban.", "Semiconductor restrictions"))["ok"]
    assert clicks(d) == [(300.0, 420.0)]
    assert [p["query"] for m, p in d.calls if m == "ocr.find_text"] == ["Semiconductor restrictions", "chip export ban"]
    await r.mgr.stop_session()


async def test_a_control_with_a_name_and_no_visible_words_is_clicked_in_its_middle(rig):
    tree = [{"id": "e1", "role": "AXButton", "label": "Close", "enabled": True, "focused": False, "frame": [900, 40, 30, 30]},
            {"id": "e2", "role": "AXTextField", "label": "Search", "enabled": True, "focused": False, "frame": [100, 10, 300, 24]},
            {"id": "e3", "role": "AXButton", "label": "Search settings", "enabled": False, "focused": False, "frame": [1, 1, 2, 2]}]
    d = Screen(tree=tree, frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert (await ask(s, "Click on the search box.", "Search"))["ok"]
    assert clicks(d) == [(250.0, 22.0)]
    await r.mgr.stop_session()


async def test_what_is_nowhere_is_not_guessed(rig):
    d = Screen(frames=[frame_meta("a")])
    r, s = await live(rig, d)
    out = await ask(s, "Click on the Nvidia scandal article.", "The Nvidia Scandal")
    assert not out["ok"] and "not found" in out["error"] and "click_xy" not in out["error"] and clicks(d) == []
    await r.mgr.stop_session()


async def test_the_reader_is_woken_when_a_conversation_starts(rig):
    d = Screen(frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert "ocr.warm" in d.names()
    await r.mgr.stop_session()


async def test_a_reader_that_will_not_wake_does_not_stop_the_conversation(rig):
    class NoWarm(Screen):
        async def call(self, method, timeout=10.0, **kw):
            if method == "ocr.warm":
                raise RuntimeError("unknown method")
            return await super().call(method, timeout=timeout, **kw)
    d = NoWarm([POWER], frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert r.mgr.active and (await ask(s, SAID, "Recommended"))["ok"]
    await r.mgr.stop_session()


async def test_a_line_with_only_one_of_two_words_asked_for_is_not_the_line(rig):
    """"Howard Lutnick" asked for, "Howard Stern returns" on screen: the daemon offers it at 260, and it was clicked."""
    d = Screen([{"text": "Howard Stern returns", "x": 300.0, "y": 420.0, "score": 260}], frames=[frame_meta("a")])
    r, s = await live(rig, d)
    out = await ask(s, "Click on Howard Lutnick.", "Howard Lutnick")
    assert not out["ok"] and "not found" in out["error"] and clicks(d) == []
    await r.mgr.stop_session()


async def test_two_of_three_words_is_the_line(rig):
    d = Screen([{"text": "Nvidia's scandal widens", "x": 300.0, "y": 420.0, "score": 353}], frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert (await ask(s, "Click on the Nvidia scandal article.", "The Nvidia Scandal"))["ok"] and clicks(d) == [(300.0, 420.0)]
    await r.mgr.stop_session()


class OneReading(Screen):
    """A daemon that looks for the user's words in the same reading (`also`)."""
    async def call(self, method, timeout=10.0, **kw):
        got = await super().call(method, timeout=timeout, **kw)
        if method == "ocr.find_text" and kw.get("also"):
            rest = {k: v for k, v in kw.items() if k != "also"}
            got = {**got, "also": [(await super().call(method, timeout=timeout, **{**rest, "query": w}))["matches"] for w in kw["also"]]}
            del self.calls[-len(kw["also"]):]                    # those were matched on the reading already made
        return got


def searches(d):
    return [p for m, p in d.calls if m == "ocr.find_text"]


async def test_the_models_words_and_the_users_are_looked_for_in_one_reading(rig):
    d = OneReading([{"text": "U.S. tightens chip export ban", "x": 300.0, "y": 420.0, "score": 500}], frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert (await ask(s, "Click on the article about the chip export ban.", "Semiconductor restrictions"))["ok"]
    assert clicks(d) == [(300.0, 420.0)]
    assert [(p["query"], p["also"]) for p in searches(d)] == [("Semiconductor restrictions", ["chip export ban"])]
    await r.mgr.stop_session()


async def test_words_that_are_nowhere_cost_one_reading(rig):
    d = OneReading(frames=[frame_meta("a")])
    r, s = await live(rig, d)
    out = await ask(s, "Click on the Nvidia scandal article.", "The Nvidia Scandal news")
    assert not out["ok"] and "'nvidia scandal'" in out["error"] and len(searches(d)) == 1
    await r.mgr.stop_session()


async def test_a_control_with_the_models_name_still_comes_before_the_users_words(rig):
    tree = [{"id": "e1", "role": "AXButton", "label": "Close", "enabled": True, "focused": False, "frame": [900, 40, 30, 30]}]
    d = OneReading([{"text": "the cross window", "x": 1.0, "y": 2.0, "score": 1000}], tree=tree, frames=[frame_meta("a")])
    r, s = await live(rig, d)
    assert (await ask(s, "Click the cross to shut the window.", "Close"))["ok"] and clicks(d) == [(915.0, 55.0)]
    await r.mgr.stop_session()


@pytest.mark.parametrize("stop", ["takeover", "kill"])
async def test_a_hand_on_the_mouse_or_the_kill_switch_during_the_reading_stops_the_click(rig, stop):
    class Stopped(OneReading):
        async def call(self, method, timeout=10.0, **kw):
            got = await super().call(method, timeout=timeout, **kw)
            if method == "ocr.find_text":
                if stop == "takeover":
                    r.orch.on_user_takeover({"reason": "mouse-move"})
                else:
                    # The socket delivers abort independently. Awaiting teardown from the
                    # action it cancels would create a circular wait with the action worker.
                    r.orch.on_aborted({"reason": "kill switch"})
                await asyncio.sleep(0)
            return got
    d = Stopped([{"text": "chip export ban", "x": 300.0, "y": 420.0, "score": 1000}], frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Click on the chip export ban.", status="IN_PROGRESS"))
    s.push(tool_call("click_text", {"text": "chip export ban"}, id="c1")); await spin(150)
    assert searches(d) and clicks(d) == []
    if stop == "kill":
        assert r.orch.paused and not r.mgr.active
        await asyncio.wait_for(asyncio.shield(r.mgr._teardown), timeout=1)
    await r.mgr.stop_session()
