"""Several actions asked for in one sentence: the host does not wait for a picture nobody is waiting for.

Measured 23 Dec 2026 with the real model: "click on quick preset, then on Llama 4 Mini, then on continue on battery, then on the
full preset" came as four calls at once, and the host put 0.78 s between the clicks (0.4 s for the screen to settle, 0.35 s more
because it had not changed), every bit of it its own waiting: the next call was already decided.
"""
import pytest

from fakes import FakeDaemon, frame_meta
from live_fakes import cancellation, server, tool_call, tool_calls
from skydive_rig import make_rig, spin

LINES = [{"text": "Quick preset: 50 steps", "x": 218.0, "y": 378.0, "score": 1000},
         {"text": "Llama 4 Mini", "x": 171.5, "y": 218.0, "score": 1000},
         {"text": "Continue on battery", "x": 204.5, "y": 538.0, "score": 1000},
         {"text": "Full preset: 400 steps overnight", "x": 344.5, "y": 338.0, "score": 1000}]
SAID = "Click on quick preset, then on Llama 4 Mini, then on continue on battery, then on the full preset."


class Screen(FakeDaemon):
    """A window with `lines`; a line listed in `late` is only there from its second search on (a menu still opening)."""
    def __init__(self, lines, late=(), **kw):
        super().__init__(**kw)
        self.lines, self.late, self.searched = list(lines), set(late), []

    async def call(self, method, timeout=10.0, **kw):
        if method != "ocr.find_text":
            return await super().call(method, timeout=timeout, **kw)
        self.calls.append((method, kw))
        q = kw["query"].lower()
        self.searched.append(q)
        hits = [m for m in self.lines if q in m["text"].lower() and not (m["text"] in self.late and self.searched.count(q) < 2)]
        return {"ok": bool(hits), "matches": hits, "count": len(hits)}


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    return lambda **kw: make_rig(cfg, tmp_path, monkeypatch, **kw)


async def live(rig, daemon):
    r = rig(daemon=daemon)
    assert await r.mgr.start_session()
    await spin()
    r.sleeps.clear()
    return r, r.conn.sessions[0]


def clicks(d):
    return [(p["x"], p["y"]) for m, p in d.calls if m == "hid.click"]


def four(names=("Quick preset", "Llama 4 Mini", "Continue on battery", "Full preset")):
    return tool_calls(*[("click_text", {"text": n}, f"c{i}") for i, n in enumerate(names)])


def waits(r):
    """How often the host waited for the screen to settle, looked a second time, and only gave it a moment to react."""
    s = r.mgr.s
    chain = s.chain_settle_ms / 1000.0
    settle, again = s.post_action_settle_ms / 1000.0 - chain, s.settle_retry_ms / 1000.0
    return r.sleeps.count(settle), r.sleeps.count(again), r.sleeps.count(chain) - r.sleeps.count(settle)


async def test_four_clicks_asked_for_at_once_wait_for_the_screen_only_after_the_last(rig):
    d = Screen(LINES, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text=SAID, status="IN_PROGRESS"))
    s.push(four()); await spin(400)
    assert clicks(d) == [(m["x"], m["y"]) for m in LINES]
    assert [x.response["ok"] for x in s.responses()] == [True] * 4
    settle, again, chain = waits(r)
    assert chain == 3                       # a moment for the screen to react, between actions
    assert settle == 1 and again <= 1       # and one look at the result, after the last
    assert r.mgr.s.chain_settle_ms < r.mgr.s.post_action_settle_ms / 2
    await r.mgr.stop_session()


async def test_one_action_still_waits_for_the_screen_to_settle(rig):
    d = Screen(LINES, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Click on Llama 4 Mini.", status="IN_PROGRESS"))
    s.push(tool_call("click_text", {"text": "Llama 4 Mini"})); await spin(200)
    assert clicks(d) == [(171.5, 218.0)]
    settle, _, chain = waits(r)
    assert settle == 1 and chain == 0
    await r.mgr.stop_session()


async def test_words_not_there_yet_in_a_chain_are_looked_for_once_more_after_the_usual_wait(rig):
    d = Screen(LINES, late={"Llama 4 Mini"}, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Click on quick preset, then on Llama 4 Mini.", status="IN_PROGRESS"))
    s.push(four(("Quick preset", "Llama 4 Mini"))); await spin(400)
    assert clicks(d) == [(218.0, 378.0), (171.5, 218.0)]
    assert [x.response["ok"] for x in s.responses()] == [True, True]
    assert d.searched.count("llama 4 mini") == 2
    await r.mgr.stop_session()


async def test_words_that_never_appear_are_still_not_found_and_only_two_looks_are_taken(rig):
    d = Screen(LINES[:1], front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Click on quick preset, then on the export button.", status="IN_PROGRESS"))
    s.push(four(("Quick preset", "Export button"))); await spin(400)
    assert clicks(d) == [(218.0, 378.0)]
    last = s.responses()[-1].response
    assert not last["ok"] and "not found" in last["error"]
    assert d.searched.count("export button") == 2
    await r.mgr.stop_session()


async def test_a_lone_click_on_words_that_are_not_there_is_not_looked_for_twice(rig):
    d = Screen(LINES[:1], front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Click on the export button now.", status="IN_PROGRESS"))
    s.push(tool_call("click_text", {"text": "Export button"})); await spin(200)
    assert clicks(d) == [] and d.searched.count("export button") == 1
    await r.mgr.stop_session()


async def test_a_next_action_the_user_talked_over_does_not_count_as_waiting(rig):
    d = Screen(LINES, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Click on quick preset, then on Llama 4 Mini.", status="IN_PROGRESS"))
    s.push(four(("Quick preset", "Llama 4 Mini")))
    s.push(cancellation("c1")); await spin(400)
    assert clicks(d) == [(218.0, 378.0)]
    settle, _, chain = waits(r)
    assert settle == 1 and chain == 0
    await r.mgr.stop_session()


async def test_typing_after_a_click_still_waits_for_the_screen(rig):
    d = Screen(LINES, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Click on Llama 4 Mini and type hello.", status="IN_PROGRESS"))
    s.push(tool_calls(("click_text", {"text": "Llama 4 Mini"}, "c0"), ("type_text", {"text": "hello"}, "c1"))); await spin(400)
    assert clicks(d) == [(171.5, 218.0)]
    settle, _, chain = waits(r)
    assert chain == 0 and settle >= 1       # typing goes to whatever is in front: it must be the right thing by then
    await r.mgr.stop_session()


async def test_a_click_after_opening_an_app_still_waits_for_the_screen(rig):
    d = Screen(LINES, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Open Notes and click on Llama 4 Mini.", status="IN_PROGRESS"))
    s.push(tool_calls(("open_app", {"app_name": "Notes"}, "c0"), ("click_text", {"text": "Llama 4 Mini"}, "c1"))); await spin(400)
    assert [x.response["ok"] for x in s.responses()][:1] == [True]
    settle, _, chain = waits(r)
    assert chain == 0 and settle >= 1
    await r.mgr.stop_session()


async def test_scrolling_three_times_in_one_sentence_does_not_wait_between(rig):
    d = Screen(LINES, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    s.push(server(input_text="Scroll down three times.", status="IN_PROGRESS"))
    s.push(tool_calls(*[("scroll_xy", {"x": 500, "y": 500, "dy": -500}, f"c{i}") for i in range(3)])); await spin(400)
    assert [x.response["ok"] for x in s.responses()] == [True] * 3
    settle, _, chain = waits(r)
    assert chain == 2 and settle == 1
    await r.mgr.stop_session()


async def test_a_next_action_that_arrives_a_moment_later_cuts_the_wait_short(rig):
    """Measured with the real model: the first call alone, the next two 0.1 s behind it."""
    d = Screen(LINES, front="Antigravity", frames=[frame_meta("a")])
    r, s = await live(rig, d)
    plain, sent = r.mgr._sleep, []

    async def sleep(t):
        if t == r.mgr.s.chain_settle_ms / 1000.0 and not sent:
            sent.append(1)
            s.push(tool_call("click_text", {"text": "Llama 4 Mini"}, id="c1")); await spin(30)
        await plain(t)

    r.mgr._sleep = sleep
    s.push(server(input_text="Click on quick preset, then on Llama 4 Mini.", status="IN_PROGRESS"))
    s.push(tool_call("click_text", {"text": "Quick preset"}, id="c0")); await spin(400)
    assert clicks(d) == [(218.0, 378.0), (171.5, 218.0)]
    settle, _, chain = waits(r)
    assert chain == 1 and settle == 1       # no settling after the first click, the usual look after the second
    await r.mgr.stop_session()
