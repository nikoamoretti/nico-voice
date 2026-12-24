""""Close it" answered from memory: the tab was closed once, opened again, and Gemini says "already closed" without looking."""
import pytest

from live_fakes import server, tool_call
from skydive_rig import make_rig, spin


@pytest.fixture()
async def talk(cfg, tmp_path, monkeypatch):
    r = make_rig(cfg, tmp_path, monkeypatch)
    assert await r.mgr.start_session()
    await spin()
    s = r.conn.sessions[0]

    async def push(*msgs):
        for m in msgs:
            s.push(m)
        await spin()
    r.s, r.push = s, push
    r.spoken = lambda: [p for m, p in r.daemon.calls if m == "live_audio.play_chunk"]
    r.checks = lambda: s.realtime("text")
    return r


def said(text, audio=b"\1\0"):
    return server(output_text=text, audio=audio)


END = server(turn_complete=True)


async def test_a_claim_nothing_checked_is_not_spoken_and_gemini_is_sent_to_look(talk):
    r = talk
    await r.push(server(input_text="Close it."), said("I already closed that tab for you."))
    assert not r.spoken() and not any("already closed" in h[0] for h in r.daemon.huds)
    await r.push(END)
    assert len(r.checks()) == 1 and "close_tab" in r.checks()[0] and "Close it." in r.checks()[0]
    assert not r.spoken() and r.mgr.interaction == "busy"
    task = r.mgr.task
    await r.push(tool_call("close_tab", {}), said("Closed it."), END)
    assert r.mgr.task is task and task.utterance == "Close it."         # judged by the words that asked for it
    assert r.s.responses()[0].name == "close_tab" and len(r.checks()) == 1
    assert not r.spoken()                                               # closed for real this time: no sentence about it


async def test_it_is_asked_once_and_the_second_answer_is_spoken(talk):
    r = talk
    await r.push(server(input_text="Close New York Times."), said("That tab is already closed."), END)
    await r.push(said("I don't see it open."), END)
    assert len(r.checks()) == 1 and len(r.spoken()) == 1 and r.mgr.interaction == "idle"
    await r.push(server(input_text="Close it."), said("It is already closed."), END)
    assert len(r.checks()) == 2                                          # a new request is a new chance


@pytest.mark.parametrize("heard,reply", [
    ("Close the door when you leave.", "I can't reach the door, sorry."),
    ("Close it.", "Which tab do you want closed?"),
    ("Is the tab closed?", "Yes, it is closed."),
    ("Open New York Times.", "It is already open."),
])
async def test_everything_else_is_answered_as_before(talk, heard, reply):
    r = talk
    await r.push(server(input_text=heard), said(reply), END)
    assert not r.checks() and len(r.spoken()) == 1 and r.mgr.interaction == "idle"


async def test_a_real_close_is_neither_held_nor_checked(talk):
    r = talk
    await r.push(server(input_text="Close it."), tool_call("close_tab", {}), said("I've closed the tab."))
    await r.push(END)
    assert not r.checks() and not r.mgr._held and not r.spoken()        # nothing kept back; a close that worked is not talked about
    r.mgr.s.quiet_actions = False
    await r.push(server(input_text="Close it."), tool_call("close_tab", {}, id="c2"), said("I've closed the tab."), END)
    assert len(r.spoken()) == 1 and not r.checks()


async def test_talking_over_a_held_reply_drops_it(talk):
    r = talk
    await r.push(server(input_text="Close it."), said("It is already closed."), server(interrupted=True, turn_complete=True))
    await r.push(server(input_text="What time is it?"), said("It is noon."), END)
    assert not r.checks() and len(r.spoken()) == 1


async def test_a_check_that_cannot_be_sent_lets_the_reply_through(talk):
    r = talk

    async def dead(**kw):
        raise ConnectionError("gone")
    r.s.send_realtime_input = dead
    await r.push(server(input_text="Close it."), said("It is already closed."), END)
    assert len(r.spoken()) == 1 and r.mgr.interaction == "idle"


async def test_already_clicked_is_sent_back_to_look_as_well(talk):
    r = talk
    await r.push(server(input_text="Click the blue button."), said("It is already clicked, so I did not click again."), END)
    assert len(r.checks()) == 1 and "click it now" in r.checks()[0] and "close_tab" not in r.checks()[0]
    assert not r.spoken() and r.mgr.interaction == "busy"
    await r.push(said("I can't see a blue button."), END)
    assert len(r.checks()) == 1 and len(r.spoken()) == 1


@pytest.mark.parametrize("heard,reply", [
    ("Click the blue button.", "I can't see a blue button."), ("Click it.", "Which one do you want clicked?"),
    ("Did you click the blue button?", "Yes, it is already clicked."),
    ("Click the blue button.", "I don't see a blue button, so I haven't clicked anything."),
    ("Click the blue button.", "I don’t see one, nothing is selected."),
])
async def test_other_answers_about_clicking_are_spoken_as_they_are(talk, heard, reply):
    r = talk
    await r.push(server(input_text=heard), said(reply), END)
    assert not r.checks() and r.spoken()
