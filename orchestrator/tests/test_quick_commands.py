"""Commands the Mac runs itself in a conversation: "scroll down", "next tab", "go back", "open Chrome".

With Gemini the first action comes about 0.8 s after the last sound, 0.5 s of it spent making sure the sentence is over. The
Mac's own recogniser needs about 0.1 s for a short command, so for these few it acts after 0.2 s of quiet. Gemini still hears
the same words and usually asks for the same thing a moment later: that call is answered "already done" and never run again.
Everything here uses made-up audio (a tone for speech) and a pretend recogniser.
"""
import asyncio
import base64
import math
import os
import struct

import pytest

from fakes import FakeDaemon, frame_meta
from live_fakes import server, tool_call
from skydive_rig import APPS, make_rig, spin
from voice_os.brain.tier0_aliases import Tier0
from voice_os.live.quick import ALREADY, QuickCommand, ShortUtterance, quick_command, same_action
from voice_os.live.session_manager import WAKE_IDLE_S, WAKE_RETRY_S, WAKE_SLOW_S

CHUNK = 640                                     # 40 ms at 16 kHz


def tone(level=4000):
    return struct.pack(f"<{CHUNK}h", *[int(level * math.sin(i * 0.3)) for i in range(CHUNK)])


LOUD, QUIET = tone(), bytes(CHUNK * 2)


def feed(ear, chunks, t=0.0):
    """Feed chunks 40 ms apart; the clips that came out, and after how many chunks each did."""
    out = []
    for i, c in enumerate(chunks):
        clip = ear.feed(c, t + i * 0.04)
        if clip is not None:
            out.append((i + 1, clip))
    return out


# -- where a short sentence ends -------------------------------------------------------------------------------------
def test_a_short_sentence_is_over_after_200_ms_of_quiet():
    ear = ShortUtterance(silence_ms=200)
    out = feed(ear, [QUIET] * 10 + [LOUD] * 15 + [QUIET] * 10)
    assert [n for n, _ in out] == [10 + 15 + 5]                         # five quiet chunks after the last sound, not ten
    clip = out[0][1]
    assert len(clip) == (5 + 15 + 5) * CHUNK * 2                        # a little before the first sound, the speech, the quiet after
    assert ear.onsets == 1 and not ear.speaking


def test_a_gap_inside_a_word_does_not_end_it():
    ear = ShortUtterance(silence_ms=200)
    out = feed(ear, [QUIET] * 5 + [LOUD] * 6 + [QUIET] * 3 + [LOUD] * 6 + [QUIET] * 6)       # "next ... tab", 120 ms between
    assert len(out) == 1 and ear.onsets == 1


def test_a_long_sentence_is_left_to_gemini():
    ear = ShortUtterance(silence_ms=200, max_ms=2500)
    assert feed(ear, [QUIET] * 5 + [LOUD] * 80 + [QUIET] * 10) == []
    assert len(feed(ear, [LOUD] * 12 + [QUIET] * 6)) == 1               # and the next short one is heard again


def test_a_click_or_a_key_is_not_speech():
    ear = ShortUtterance()
    assert feed(ear, [QUIET] * 5 + [LOUD] + [QUIET] * 10 + [LOUD] + [QUIET] * 10) == [] and ear.onsets == 0
    assert feed(ear, [LOUD] * 3 + [QUIET] * 10) == []                   # 120 ms: too short to be a command


def test_a_fan_is_not_someone_talking_and_speech_over_it_is_still_heard():
    ear, fan = ShortUtterance(), tone(300)
    assert feed(ear, [fan] * 200) == [] and not ear.speaking            # the room's level is followed
    assert len(feed(ear, [LOUD] * 12 + [fan] * 6)) == 1


def test_a_noise_that_never_stops_does_not_leave_it_deaf():
    ear, drill = ShortUtterance(), tone(1500)
    assert feed(ear, [drill] * 700) == [] and not ear.speaking          # half a minute of it, and it has become the room
    assert len(feed(ear, [tone(12000)] * 12 + [drill] * 6)) == 1


def test_the_first_word_does_not_raise_the_bar_for_the_rest():
    """ "Next tab" in a test voice: loud, three quieter chunks, 80 ms of nearly nothing, loud again. It came out as "Tab"."""
    ear = ShortUtterance()
    out = feed(ear, [LOUD] * 4 + [tone(900)] * 3 + [tone(60)] * 2 + [LOUD] * 8 + [QUIET] * 6)
    assert len(out) == 1 and len(out[0][1]) == (17 + 5) * CHUNK * 2


def test_a_hiss_at_the_end_of_a_word_is_still_the_word():
    """ "Open notes": the "ts" is quiet by level and busy by change. Measured by level alone the clip ended at "note". """
    hiss = struct.pack(f"<{CHUNK}h", *[(180 if i % 2 else -180) for i in range(CHUNK)])
    ear = ShortUtterance()
    out = feed(ear, [LOUD] * 10 + [QUIET] + [hiss] * 4 + [QUIET] * 6)
    assert [n for n, _ in out] == [10 + 1 + 4 + 5]


def test_going_on_talking_is_counted():
    ear = ShortUtterance()
    feed(ear, [LOUD] * 10 + [QUIET] * 5)
    feed(ear, [LOUD] * 4)
    assert ear.onsets == 2 and ear.speaking


# -- which sentences ---------------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def tier0(cfg):
    return Tier0(cfg.aliases, apps=APPS)


@pytest.mark.parametrize("said, name, args", [
    ("Scroll down.", "scroll_xy", {"x": 500, "y": 500, "dy": -500}),
    ("scroll up", "scroll_xy", {"x": 500, "y": 500, "dy": 500}),
    ("Could you scroll down, please?", "scroll_xy", {"x": 500, "y": 500, "dy": -500}),
    ("Next tab.", "switch_tab", {"direction": "next"}),
    ("Go to the previous tab.", "switch_tab", {"direction": "previous"}),
    ("Go back.", "browser_nav", {"action": "back"}),
    ("Go forward.", "browser_nav", {"action": "forward"}),
    ("Open Chrome.", "open_app", {"app_name": "Google Chrome"}),
    ("Open Notes", "open_app", {"app_name": "Notes"}),
])
def test_the_few_commands_the_mac_runs_itself(tier0, said, name, args):
    cmd = quick_command(tier0, said)
    assert cmd is not None and (cmd.name, cmd.args) == (name, args)


@pytest.mark.parametrize("said", [
    "Scroll down to the comments.", "Next time.", "Close tab.", "Close this tab.", "Open the pod bay doors.", "Open Slak.",
    "Go to Chrome.", "Show Finder.", "Open youtube.com", "Delete this.", "Send it.", "Undo that.", "Scroll.", "", "Go back to the inbox.",
    "Reload.", "What's on my screen?", "Open Chrome and search for trains.", "Chrome.", "Notes", "Downloads."])
def test_everything_else_is_left_to_gemini(tier0, said):
    assert quick_command(tier0, said) is None


def test_the_same_action_asked_for_again_is_recognised(tier0):
    down, nxt = quick_command(tier0, "scroll down"), quick_command(tier0, "next tab")
    back, chrome = quick_command(tier0, "go back"), quick_command(tier0, "open chrome")
    ph = tier0.phonetic
    assert same_action(down, "scroll_xy", {"x": 500, "y": 500, "dy": -500})
    assert same_action(down, "scroll_xy", {"x": 400, "y": 400, "dy": -800, "dx": 0})
    assert not same_action(down, "scroll_xy", {"x": 500, "y": 500, "dy": 500})          # the other way
    assert not same_action(down, "scroll_xy", {"x": 500, "y": 500, "dy": -3000})        # "to the bottom": another request
    assert not same_action(down, "scroll_xy", {"x": 500, "y": 500})                     # no distance: that call fails by itself
    assert not same_action(down, "scroll_xy", {"x": 500, "y": 500, "dy": -500, "dx": 300})
    assert same_action(nxt, "switch_tab", {"direction": "next"})
    assert not same_action(nxt, "switch_tab", {"direction": "previous"})
    assert not same_action(nxt, "switch_tab", {"name": "Gmail", "direction": "next"})
    assert same_action(back, "browser_nav", {"action": "back"}) and not same_action(back, "browser_nav", {"action": "reload"})
    assert same_action(chrome, "open_app", {"app_name": "Chrome"}, ph) and same_action(chrome, "open_app", {"app_name": "Google Chrome"}, ph)
    assert not same_action(chrome, "open_app", {"app_name": "Safari"}, ph)
    assert not same_action(down, "click_xy", {"x": 500, "y": 500})
    assert quick_command(tier0, "Scroll down.") == QuickCommand.of("scroll_xy", {"x": 500, "y": 500, "dy": -500})


# -- in a conversation -------------------------------------------------------------------------------------------------
class Ears(FakeDaemon):
    """A daemon whose recogniser hears `text` in every clip it is given. `during` runs while it is reading one."""
    def __init__(self, text="Scroll down.", during=None, deaf=False, **kw):
        super().__init__(**kw)
        self.text, self.during, self.deaf, self.clips = text, during, deaf, []
        self.wakes = []                                     # the clips of pure silence that only wake the recogniser

    async def call(self, method, timeout=10.0, **kw):
        if method != "speech.transcribe_pcm":
            return await super().call(method, timeout=timeout, **kw)
        if self.deaf:
            raise RuntimeError("method not found: speech.transcribe_pcm")
        pcm = base64.b64decode(kw["pcm_b64"])
        if not any(pcm):
            self.wakes.append(pcm)
            return {"text": self.text}
        self.clips.append(pcm)
        if self.during:
            self.during()
        return {"text": self.text, "confidence": 0.98, "audio_ms": len(self.clips[-1]) // 32, "asr_ms": 90}


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(os, "getloadavg", lambda: (1.0, 1.0, 1.0), raising=False)     # a quiet Mac, whatever this one is doing
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    def make(daemon=None, **kw):
        r = make_rig(cfg, tmp_path, monkeypatch, daemon=daemon or Ears(frames=[frame_meta("a")]), **kw)
        r.orch.tier0 = Tier0(cfg.aliases, apps=APPS)
        r.mgr.router.phonetic = r.orch.tier0.phonetic
        return r
    return make


async def live(rig, **kw):
    r = rig(**kw)
    assert await r.mgr.start_session()
    await spin()
    if hasattr(r.daemon, "wakes"):                          # the start's own wake-up is over, and long enough ago
        r.daemon.wakes.clear()
        r.clock.advance(WAKE_IDLE_S)
    return r, r.conn.sessions[0]


def mic(pcm):
    return {"pcm_b64": base64.b64encode(pcm).decode(), "rate": 16000}


def say(r, chunks=12, quiet=5, step=0.04):
    """A short sentence into the microphone: sound, then quiet, 40 ms a chunk on the session's clock."""
    for pcm in [LOUD] * chunks + [QUIET] * quiet:
        r.clock.advance(step)
        r.mgr.on_mic_chunk(mic(pcm))


def scrolls(d):
    return [p["dy"] for m, p in d.calls if m == "hid.scroll"]


def ticks(d):
    return d.earcons.count("exec")


def opened(d):
    return [p["name"] for m, p in d.calls if m == "app.open"]


async def test_scroll_down_is_done_by_the_mac_before_gemini_has_answered(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    assert scrolls(r.daemon) == [-500]                      # 0.2 s of quiet, one look at the clip, done
    assert s.responses() == []                              # Gemini asked for nothing, so it is told nothing
    assert r.mgr.task.utterance == "Scroll down." and r.mgr.stats.quick == 1
    assert 150 <= r.mgr.stats.quick_ms <= 260               # on the session's clock: the quiet that was waited for
    assert ticks(r.daemon) == 1
    await r.mgr.stop_session()


async def test_geminis_own_call_for_the_same_words_is_answered_and_not_run_again(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    s.push(server(input_text="Scroll down.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1")); await spin(200)
    assert scrolls(r.daemon) == [-500]                      # once
    (resp,) = s.responses()
    assert resp.id == "g1" and resp.response["ok"] is True and resp.response["note"] == ALREADY
    assert r.mgr.stats.quick_matched == 1
    s.push(server(output_text="Scrolled down.", audio=b"\x01\x02" * 400, turn_complete=True, status="IDLE")); await spin(200)
    assert r.mgr.stats.audio_played == 0                    # and nothing is said about it
    assert ticks(r.daemon) == 1                     # one tick, when it was done, not a second at the end
    assert not r.mgr._failed() and len(r.mgr._did) == 1
    await r.mgr.stop_session()


async def test_it_is_one_request_whichever_arrives_first_the_words_or_the_call(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    first = r.mgr.task
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1")); await spin(200)
    s.push(server(input_text="Scroll down.", status="IN_PROGRESS")); await spin(50)
    assert r.mgr.task is first and first.utterance == "Scroll down." and scrolls(r.daemon) == [-500]
    await r.mgr.stop_session()


async def test_a_second_scroll_gemini_asks_for_is_still_done(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    s.push(server(input_text="Scroll down.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g2")); await spin(300)
    assert scrolls(r.daemon) == [-500, -500]                # only the first is the one already done
    assert [x.response.get("note") for x in s.responses()] == [ALREADY, None]
    await r.mgr.stop_session()


async def test_said_twice_and_done_twice_not_three_times(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    r.clock.advance(0.6)
    say(r); await spin(200)                                 # again, before Gemini has answered the first
    assert scrolls(r.daemon) == [-500, -500] and r.mgr.stats.quick == 2
    s.push(server(input_text="Scroll down. Scroll down.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g2")); await spin(300)
    assert scrolls(r.daemon) == [-500, -500]
    assert [x.response.get("note") for x in s.responses()] == [ALREADY, ALREADY]
    await r.mgr.stop_session()


async def test_what_the_mac_did_is_forgotten_after_a_few_seconds(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    r.clock.advance(6.0)                                    # Gemini never asked; this is a new wish
    s.push(server(input_text="Scroll down.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1")); await spin(200)
    assert scrolls(r.daemon) == [-500, -500] and "note" not in s.responses()[0].response
    await r.mgr.stop_session()


async def test_an_app_the_gate_refuses_is_left_to_the_one_refusal(rig, monkeypatch):
    d = Ears("Open Notes.", frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    monkeypatch.setattr(r.orch.gate, "is_denied_app", lambda name: name == "Notes")
    say(r); await spin(200)
    assert opened(d) == [] and r.mgr.task is None and not r.mgr._failed()
    await r.mgr.stop_session()


async def test_a_short_sentence_that_is_no_command_is_logged_as_a_word_count(rig, tmp_path):
    d = Ears("That is not what I meant.", frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    r.orch.activity_log = str(tmp_path / "activity.log")
    say(r); await spin(200)
    line = (tmp_path / "activity.log").read_text()
    assert "quick" in line and "ignored, 6 words" in line and "meant" not in line
    await r.mgr.stop_session()


async def test_a_far_scroll_is_another_request_and_is_run(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    s.push(server(input_text="Scroll down to the bottom.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -4000}, id="g1")); await spin(200)
    assert scrolls(r.daemon) == [-500, -4000]
    await r.mgr.stop_session()


async def test_a_reply_without_a_call_is_not_spoken_either(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    s.push(server(input_text="Scroll down.", status="IN_PROGRESS"))
    s.push(server(output_text="Okay, scrolling down.", audio=b"\x01\x02" * 400, turn_complete=True, status="IDLE")); await spin(200)
    assert scrolls(r.daemon) == [-500] and r.mgr.stats.audio_played == 0 and ticks(r.daemon) == 1
    await r.mgr.stop_session()


async def test_open_an_app_by_its_exact_name(rig):
    d = Ears("Open Notes.", frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    say(r); await spin(200)
    assert opened(d) == ["Notes"]
    s.push(server(input_text="Open Notes.", status="IN_PROGRESS"))
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="g1")); await spin(200)
    assert opened(d) == ["Notes"] and s.responses()[0].response["note"] == ALREADY
    await r.mgr.stop_session()


@pytest.mark.parametrize("heard", ["Scroll down to the comments.", "Scroll down to the", "That is not what I meant.", "Next time.", "Chrome.", ""])
async def test_any_other_sentence_is_left_alone(rig, heard):
    d = Ears(heard, frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    say(r); await spin(200)
    assert len(d.clips) == 1 and scrolls(d) == [] and r.mgr.task is None and r.mgr.stats.quick == 0
    assert d.huds == [h for h in d.huds if heard[:10] not in h[0] or not heard]      # nothing of it is shown
    s.push(server(input_text="Scroll down to the comments.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1")); await spin(200)
    assert scrolls(d) == [-500] and "note" not in s.responses()[0].response           # Gemini's call runs as it always did
    await r.mgr.stop_session()


async def test_going_on_talking_means_it_was_a_pause_not_the_end(rig):
    d = Ears(frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)

    def goes_on():                                          # "scroll down ... to the comments": more sound while the clip is read
        d.during = None
        for _ in range(3):
            r.clock.advance(0.04)
            r.mgr.on_mic_chunk(mic(LOUD))
    d.during = goes_on
    say(r); await spin(200)
    assert len(d.clips) == 1 and scrolls(d) == [] and r.mgr.task is None
    await r.mgr.stop_session()


async def test_quiet_and_long_speech_never_reach_the_recogniser(rig):
    r, s = await live(rig)
    for _ in range(100):
        r.mgr.on_mic_chunk(mic(QUIET))
    say(r, chunks=90); await spin(100)
    assert r.daemon.clips == [] and scrolls(r.daemon) == []
    assert len(s.realtime("audio")) > 0                     # Gemini still hears all of it
    await r.mgr.stop_session()


async def test_nothing_while_a_question_is_on_screen(rig, monkeypatch):
    r, s = await live(rig)
    monkeypatch.setattr(r.mgr, "_asking", lambda: True)     # "scroll down" must never get past a confirmation
    say(r); await spin(200)
    assert r.daemon.clips == [] and scrolls(r.daemon) == []
    await r.mgr.stop_session()


async def test_nothing_after_a_hand_on_the_mouse_or_the_kill_switch(rig):
    r, s = await live(rig)
    r.mgr._halted = True
    say(r); await spin(200)
    r.mgr._halted, r.orch.paused = False, True
    say(r); await spin(200)
    assert r.daemon.clips == [] and scrolls(r.daemon) == []
    await r.mgr.stop_session()


async def test_nothing_while_gemini_is_in_the_middle_of_its_own_actions(rig):
    r, s = await live(rig)
    r.mgr.inflight = 1
    say(r); await spin(200)
    assert r.daemon.clips == [] and scrolls(r.daemon) == []
    r.mgr.inflight = 0
    await r.mgr.stop_session()


async def test_words_gemini_already_wrote_down_differently_win(rig):
    r, s = await live(rig)
    s.push(server(input_text="Scroll down to the", status="IN_PROGRESS")); await spin(50)
    say(r); await spin(200)                                 # the Mac heard only "scroll down"; Gemini has more of the sentence
    assert scrolls(r.daemon) == []
    await r.mgr.stop_session()


async def test_words_gemini_has_half_written_down_are_the_same_sentence(rig):
    r, s = await live(rig)
    s.push(server(input_text="Scroll", status="IN_PROGRESS")); await spin(50)
    first = r.mgr.task
    say(r); await spin(200)
    assert scrolls(r.daemon) == [-500] and r.mgr.task is first
    s.push(server(input_text=" down.")); await spin(50)
    assert r.mgr.task is first and first.utterance == "Scroll down."
    await r.mgr.stop_session()


async def test_a_command_the_mac_could_not_run_leaves_no_trace(rig):
    r, s = await live(rig)
    r.mgr.router.geometry = None                            # no picture yet: a scroll has nowhere to go
    say(r); await spin(200)
    assert scrolls(r.daemon) == [] and r.mgr._did == [] and not r.mgr._failed() and r.mgr.stats.quick == 0
    assert ticks(r.daemon) == 0 and not r.mgr._quick_done
    await r.mgr.stop_session()


async def test_a_daemon_that_cannot_read_clips_is_asked_twice_and_no_more(rig):
    d = Ears(deaf=True, frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    for _ in range(4):
        say(r, quiet=12); await spin(100)
    assert [m for m, _ in d.calls].count("speech.transcribe_pcm") == 0 and r.mgr._quick_errors == 2
    s.push(server(input_text="Scroll down.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1")); await spin(200)
    assert scrolls(d) == [-500]                             # the conversation is what it was
    await r.mgr.stop_session()


async def test_switched_off_in_the_settings(rig):
    r = rig()
    r.mgr._ear = None                                       # quick_commands: false
    assert await r.mgr.start_session()
    await spin()
    say(r); await spin(200)
    assert r.daemon.clips == [] and scrolls(r.daemon) == []
    await r.mgr.stop_session()


async def test_the_activity_log_says_the_mac_did_it_and_how_soon(rig, tmp_path):
    r, s = await live(rig)
    r.orch.activity_log = str(tmp_path / "activity.log")
    say(r); await spin(200)
    s.push(server(input_text="Scroll down.", status="IN_PROGRESS"))
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id="g1")); await spin(200)
    s.push(server(turn_complete=True, status="IDLE")); await spin(200)
    line = (tmp_path / "activity.log").read_text()
    assert "'Scroll down.'" in line and "on the Mac" in line and "ms after the last sound, ok" in line and line.count("scroll_xy") == 1
    await r.mgr.stop_session()


# -- waking the recogniser ----------------------------------------------------------------------------------------------
def onset(r, chunks=2):
    """Speech starts and has not ended yet."""
    for _ in range(chunks):
        r.clock.advance(0.04)
        r.mgr.on_mic_chunk(mic(LOUD))


def hush(r, seconds=0.4):
    for _ in range(round(seconds / 0.04)):
        r.clock.advance(0.04)
        r.mgr.on_mic_chunk(mic(QUIET))


async def test_speech_starting_after_a_pause_wakes_the_recogniser_before_the_clip_is_over(rig):
    r, s = await live(rig)
    onset(r); await spin(100)
    assert len(r.daemon.wakes) == 1 and r.daemon.clips == []
    await r.mgr.stop_session()


async def test_what_the_wake_up_hears_is_nothing(rig, tmp_path):
    """The pretend recogniser "hears" a command in the silence: nothing is done, logged or counted."""
    r, s = await live(rig)
    r.orch.activity_log = str(tmp_path / "activity.log")
    onset(r); await spin(100)
    assert len(r.daemon.wakes) == 1
    assert scrolls(r.daemon) == [] and r.mgr.task is None and r.mgr.stats.quick_read == 0 and not r.mgr._quick_done
    assert not (tmp_path / "activity.log").exists() and ticks(r.daemon) == 0
    await r.mgr.stop_session()


async def test_a_recogniser_that_has_just_read_is_not_woken(rig):
    r, s = await live(rig)
    say(r); await spin(200)
    say(r); await spin(200)
    assert len(r.daemon.wakes) == 1 and len(r.daemon.clips) == 2
    r.clock.advance(WAKE_IDLE_S)
    say(r); await spin(200)
    assert len(r.daemon.wakes) == 2
    await r.mgr.stop_session()


async def test_a_noisy_room_wakes_it_once_per_idle_period_and_no_more(rig):
    """Ten minutes of something that starts "talking" every half second, on the session's clock."""
    r, s = await live(rig)
    for _ in range(1200):
        onset(r, chunks=3)                                  # 120 ms: an onset, never a clip worth reading
        hush(r, 0.4)
        await spin(3)
    await spin(100)
    assert r.daemon.clips == [] and 600 / (WAKE_IDLE_S + 1) <= len(r.daemon.wakes) <= 624 / WAKE_IDLE_S + 1
    await r.mgr.stop_session()


async def test_one_wake_up_at_a_time_and_it_holds_nothing_up(rig):
    class Stuck(Ears):
        stuck = False

        async def call(self, method, timeout=10.0, **kw):
            if method == "speech.transcribe_pcm" and self.stuck and not any(base64.b64decode(kw["pcm_b64"])):
                self.wakes.append(b"")
                await asyncio.Event().wait()                # the daemon never answers the wake-up
            return await super().call(method, timeout=timeout, **kw)
    d = Stuck(frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    d.stuck = True
    onset(r); hush(r); await spin(50)
    r.clock.advance(WAKE_IDLE_S * 3)
    say(r); await spin(200)
    assert len(d.wakes) == 1 and len(d.clips) == 1 and scrolls(d) == [-500]      # the real clip did not wait for it
    assert len(s.realtime("audio")) > 0
    await r.mgr.stop_session()


async def test_a_wake_up_that_fails_is_silent_and_costs_nothing(rig):
    class NoWake(Ears):
        async def call(self, method, timeout=10.0, **kw):
            if method == "speech.transcribe_pcm" and not any(base64.b64decode(kw["pcm_b64"])):
                self.wakes.append(b"")
                raise ConnectionError("daemon restarting")
            return await super().call(method, timeout=timeout, **kw)
    d = NoWake(frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    for _ in range(3):
        onset(r); hush(r); await spin(100)
        r.clock.advance(WAKE_IDLE_S)
    assert len(d.wakes) == 3 and r.mgr._quick_errors == 0
    say(r); await spin(200)
    assert scrolls(d) == [-500]
    await r.mgr.stop_session()


@pytest.mark.parametrize("state", ["question", "halted", "paused", "deaf", "no_recogniser", "off", "stopped"])
async def test_no_wake_up_when_the_mac_is_not_listening_for_commands(rig, monkeypatch, state):
    r, s = await live(rig)
    if state == "question":
        monkeypatch.setattr(r.mgr, "_asking", lambda: True)
    elif state == "halted":
        r.mgr.halt()                                        # the kill switch, or a hand on the mouse
    elif state == "paused":
        r.orch.paused = True
    elif state == "deaf":
        r.mgr._quick_errors = 2
    elif state == "no_recogniser":
        r.mgr.model_hears_answers = True
    elif state == "off":
        r.mgr.s.quick_commands = False
    else:
        await r.mgr.abort()
    onset(r); await spin(100)
    assert r.daemon.wakes == []
    await r.mgr.stop_session()


async def test_a_wake_up_cancelled_before_it_began_does_not_stop_the_next_ones(rig):
    r, s = await live(rig)
    onset(r)
    for t in list(r.mgr._spawned):                          # the conversation ends in the same instant
        t.cancel()
    hush(r); await spin(50)
    assert r.daemon.wakes == []
    r.clock.advance(WAKE_IDLE_S)
    onset(r); await spin(100)
    assert len(r.daemon.wakes) == 1
    await r.mgr.stop_session()


async def test_reads_missed_while_a_wake_up_runs_do_not_switch_the_macs_own_commands_off(rig):
    """A busy Mac (25 Dec 2026): the wake-up took 3 s, the command beside it timed out, and two of those ended it for good."""
    class Busy(Ears):
        slow = False

        async def call(self, method, timeout=10.0, **kw):
            if method == "speech.transcribe_pcm" and self.slow:
                if not any(base64.b64decode(kw["pcm_b64"])):
                    self.wakes.append(b"")
                    await asyncio.Event().wait()            # still running when the command comes
                raise TimeoutError
            return await super().call(method, timeout=timeout, **kw)
    d = Busy(frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    d.slow = True
    for _ in range(3):
        say(r); await spin(100)
        r.clock.advance(1.0)
    assert len(d.wakes) == 1 and r.mgr._quick_errors == 0 and scrolls(d) == []
    d.slow = False
    say(r); await spin(200)
    assert scrolls(d) == [-500]
    await r.mgr.stop_session()


async def test_a_recogniser_that_fails_with_no_wake_up_running_is_still_given_up_on(rig):
    d = Ears(frames=[frame_meta("a")], deaf=True)
    r, s = await live(rig, daemon=d)
    for _ in range(3):
        say(r); await spin(100)
    assert r.mgr._quick_errors == 2
    await r.mgr.stop_session()


async def test_a_conversation_tries_the_recogniser_once_as_it_starts(rig):
    r = rig()
    assert await r.mgr.start_session()
    await spin(100)
    names = r.daemon.names()
    assert len(r.daemon.wakes) == 1 and "ocr.warm" in names
    await r.mgr.stop_session()


class Timed(Ears):
    """Each wake-up takes `took` seconds of the session's clock."""
    took, clock = 0.1, None

    async def call(self, method, timeout=10.0, **kw):
        if method == "speech.transcribe_pcm" and not any(base64.b64decode(kw["pcm_b64"])):
            self.clock.advance(self.took)
        return await super().call(method, timeout=timeout, **kw)


async def test_after_a_slow_wake_up_speech_starts_none_until_a_quiet_one_is_fast(rig):
    """A busy Mac: a wake-up still running when the command comes makes it miss its time, so speech starts none."""
    d = Timed(frames=[frame_meta("a")])
    r, s = await live(rig, daemon=d)
    d.clock, d.took = r.clock, WAKE_SLOW_S + 0.5
    onset(r); hush(r); await spin(100)
    assert len(d.wakes) == 1
    for _ in range(3):
        r.clock.advance(WAKE_IDLE_S)
        onset(r); hush(r); await spin(100)
        await r.mgr.tick(); await spin(100)                 # too soon for another try
    assert len(d.wakes) == 1
    r.clock.advance(WAKE_RETRY_S)
    onset(r)
    await r.mgr.tick(); await spin(100)
    assert len(d.wakes) == 1                                # not while someone is talking
    hush(r)
    d.took = 0.1
    await r.mgr.tick(); await spin(100)                     # in silence: the Mac is quiet again
    assert len(d.wakes) == 2
    r.clock.advance(WAKE_IDLE_S)
    onset(r); await spin(100)
    assert len(d.wakes) == 3
    await r.mgr.stop_session()


async def test_a_quiet_mac_is_not_probed(rig):
    r, s = await live(rig)
    for _ in range(5):
        r.clock.advance(WAKE_RETRY_S)
        r.mgr.on_mic_chunk(mic(QUIET))
        await r.mgr.tick(); await spin(50)
    assert r.daemon.wakes == []
    await r.mgr.stop_session()


def load_is(monkeypatch, how):
    def fails():
        raise OSError("no load average")
    if how == "missing":
        monkeypatch.delattr(os, "getloadavg")
    elif how == "failing":
        monkeypatch.setattr(os, "getloadavg", fails)
    elif how == "no core count":
        monkeypatch.setattr(os, "cpu_count", lambda: None)
    else:
        monkeypatch.setattr(os, "getloadavg", lambda: (how, how, how))


@pytest.mark.parametrize("how, woken", [(23.9, 1), (24.0, 0), (162.0, 0), ("missing", 0), ("failing", 0), ("no core count", 0)])
async def test_no_wake_up_of_any_kind_on_a_very_busy_mac(rig, monkeypatch, how, woken):
    """Two per core (12 cores here): at speech onset, as a conversation starts, and the retry after a slow one."""
    load_is(monkeypatch, how)
    r = rig()
    assert await r.mgr.start_session()
    await spin(100)
    assert len(r.daemon.wakes) == woken                     # the start's own
    r.clock.advance(WAKE_IDLE_S)
    onset(r); hush(r); await spin(100)
    assert len(r.daemon.wakes) == 2 * woken
    r.mgr._wake_slow = True
    r.clock.advance(WAKE_RETRY_S)
    await r.mgr.tick(); await spin(100)
    assert len(r.daemon.wakes) == 3 * woken
    await r.mgr.stop_session()


async def test_a_very_busy_mac_still_reads_the_command_itself(rig, monkeypatch):
    load_is(monkeypatch, 162.0)
    r, s = await live(rig)
    say(r); await spin(200)
    assert r.daemon.wakes == [] and len(r.daemon.clips) == 1 and scrolls(r.daemon) == [-500]
    await r.mgr.stop_session()
