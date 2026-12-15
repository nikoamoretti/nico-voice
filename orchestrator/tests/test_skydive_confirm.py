"""A question in the middle of a conversation (who may answer it, and how), and the ways a conversation ends."""
import asyncio
from types import SimpleNamespace

import pytest

from voice_os.live.session_manager import ANSWER_SILENCE_S

from live_fakes import cancellation, server, tool_call, tool_calls
from skydive_rig import make_rig, spin


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    def make(**kw):
        return make_rig(cfg, tmp_path, monkeypatch, **kw)
    return make


async def live(rig, **kw):
    r = rig(**kw)
    assert await r.mgr.start_session()
    await spin()
    return r, r.conn.sessions[0]


async def asking(rig, model_hears=False, **kw):
    """A conversation with a real question on screen: the model wants to run curl, which is asked first."""
    r = rig(**kw)
    r.orch.confirmer.decider = None
    r.mgr.model_hears_answers = model_hears
    r.ran = []

    async def run(argv, *a, **k):
        r.ran.append(argv[0])
        return SimpleNamespace(returncode=0, as_dict=lambda: {"ok": True, "output": "fetched"})
    r.orch.drivers.cli.run = run
    assert await r.mgr.start_session()
    await spin()
    s = r.conn.sessions[0]
    s.push(server(input_text="fetch that page", status="IN_PROGRESS"))
    s.push(tool_call("cli_run", {"command": "curl https://example.com/x"}, id="a"))
    await spin(150)
    assert r.orch.confirmer.pending and r.ran == []
    return r, s


async def hear(r, s, *chunks, after=1.2):
    r.clock.advance(after)
    for c in chunks:
        s.push(server(input_text=c, status="IN_PROGRESS"))
    await spin(150)


async def test_the_question_says_what_and_how_to_answer(rig):
    r, _ = await asking(rig)
    title, style, _, detail = r.daemon.huds[-1]
    assert style == "confirm" and title.startswith("Confirm: Run curl")
    assert "\"confirm\"" in detail and "Return" in detail
    r.orch.confirmer.cancel()
    await r.mgr.stop_session()


async def test_the_return_key_approves_it(rig):
    r, s = await asking(rig)
    r.orch.confirmer.on_return({})
    await spin(150)
    assert r.ran == ["curl"] and s.responses()[0].response["ok"]
    await r.mgr.stop_session()


# -- without an on-device recogniser, the conversation's own transcript is the ear ----------------------------
@pytest.mark.parametrize("words", [("confirm",), ("Confirm.",), (" con", "firm")])
async def test_a_spoken_confirm_in_the_transcript_approves(rig, words):
    r, s = await asking(rig, model_hears=True)
    await hear(r, s, *words)
    assert r.ran == ["curl"] and s.responses()[0].response["ok"]
    await r.mgr.stop_session()


async def test_a_spoken_cancel_declines(rig):
    r, s = await asking(rig, model_hears=True)
    await hear(r, s, "cancel")
    assert r.ran == [] and "declined" in s.responses()[0].response["error"]
    await r.mgr.stop_session()


async def test_talk_in_the_room_neither_approves_nor_declines(rig):
    r, s = await asking(rig, model_hears=True)
    await hear(r, s, "did you see the game last night, they ", "really had to confirm it on video")
    assert r.orch.confirmer.pending and r.ran == [] and s.responses() == []
    await hear(r, s, "confirm", after=3)                          # a pause, then the answer on its own
    assert r.ran == ["curl"]
    await r.mgr.stop_session()


async def test_the_tail_of_the_request_is_not_an_answer(rig):
    r, s = await asking(rig, model_hears=True)
    await hear(r, s, "confirm", after=0.3)                        # still the sentence that asked for it
    assert r.orch.confirmer.pending and r.ran == []
    assert r.mgr.task.utterance == "fetch that page"              # an answer is not a new request either
    r.orch.confirmer.cancel()
    await r.mgr.stop_session()


async def test_with_a_recogniser_on_this_mac_the_model_cannot_answer(rig):
    r, s = await asking(rig)
    await hear(r, s, "confirm")
    assert r.orch.confirmer.pending and r.ran == []
    r.orch.confirmer.cancel()
    await r.mgr.stop_session()


async def test_no_new_action_starts_while_the_question_waits(rig):
    r, s = await asking(rig)
    s.push(tool_calls(("open_app", {"app_name": "Notes"}, "b"), ("cli_run", {"command": "curl https://example.com/x"}, "c")))
    await spin(150)
    answers = {x.id: x.response for x in s.responses()}
    assert set(answers) == {"b", "c"} and all("waiting for the user" in a["error"] for a in answers.values())
    r.orch.confirmer.on_return({})
    await spin(150)
    assert r.ran == ["curl"] and "app.open" not in r.daemon.names()
    await r.mgr.stop_session()


async def test_the_servers_withdrawal_cannot_eat_the_answer_it_heard(rig):
    """Speech over a pending tool makes the server cancel it. When the server is also the ear, the question must survive that."""
    r, s = await asking(rig, model_hears=True)
    s.push(cancellation("a")); await spin()
    await hear(r, s, "confirm")
    assert r.ran == ["curl"] and s.responses() == []
    assert any("was done" in kw["turns"].parts[0].text for k, kw in s.sent if k == "client_content")
    await r.mgr.stop_session()


def hold_silences(r):
    """The pause that ends an answer only elapses when the test says so."""
    gate = asyncio.Event()

    async def sleep(seconds):
        if seconds == ANSWER_SILENCE_S:
            await gate.wait()
        await asyncio.sleep(0)
    r.mgr._sleep = sleep
    return gate


@pytest.mark.parametrize("chunks", [("Confirm", " the dinner reservation for Friday."), ("Do it", " yourself tomorrow."),
                                    ("Confirmed", " cases rose again this week."), ("Confirm", "ation emails are on the way.")])
async def test_a_sentence_that_only_starts_like_an_answer_approves_nothing(rig, chunks):
    r, s = await asking(rig, model_hears=True)
    silence = hold_silences(r)
    await hear(r, s, chunks[0])
    assert r.orch.confirmer.pending and r.ran == []               # the sentence may not be over
    await hear(r, s, chunks[1], after=0.3)
    silence.set(); await spin(150)
    assert r.orch.confirmer.pending and r.ran == []
    r.orch.confirmer.cancel()
    await r.mgr.stop_session()


async def test_one_answer_never_answers_the_next_question(rig):
    r, s = await asking(rig, model_hears=True)
    s.push(tool_call("cli_run", {"command": "curl https://example.com/x"}, id="z"))      # refused while the first one waits
    await spin()
    silence = hold_silences(r)
    silence.set()
    await hear(r, s, "confirm")
    assert r.ran == ["curl"]
    s.push(tool_call("cli_run", {"command": "curl https://example.com/y"}, id="b")); await spin(150)
    assert r.orch.confirmer.pending
    await hear(r, s, " please", after=1.2)                       # still the tail of the same breath
    assert r.orch.confirmer.pending and r.ran == ["curl"]
    r.orch.confirmer.cancel()
    await r.mgr.stop_session()


# -- ending a conversation ----------------------------------------------------------------------------------
def paused(r):
    return not r.mgr.active and "live_audio.stop" in r.daemon.names() and r.daemon.huds[-1][0] == "Skydive paused"


@pytest.mark.parametrize("words", ["Goodbye.", "Go to sleep", "stop listening", "OK, goodbye"])
async def test_saying_goodbye_ends_it(rig, words):
    r, s = await live(rig)
    s.push(server(input_text=words, status="IN_PROGRESS"))
    s.push(server(output_text="Bye.", turn_complete=True, status="IDLE")); await spin(200)
    assert paused(r)


@pytest.mark.parametrize("words", ["say goodbye to them in the email", "open the go to sleep playlist", "good"])
async def test_a_sentence_that_only_mentions_it_does_not(rig, words):
    r, s = await live(rig)
    s.push(server(input_text=words, status="IN_PROGRESS"))
    s.push(server(output_text="Sure.", turn_complete=True, status="IDLE")); await spin(200)
    assert r.mgr.active
    await r.mgr.stop_session()


async def test_the_model_can_end_it(rig):
    r, s = await live(rig)
    s.push(server(input_text="that will be all for now", status="IN_PROGRESS"))
    s.push(tool_call("end_session", {}, id="e")); await spin(200)
    assert paused(r) and s.responses()[0].response["ok"]


async def test_the_toggle_pauses_it(rig):
    r, _ = await live(rig)
    await r.mgr.toggle_session()
    await spin()
    assert paused(r)
