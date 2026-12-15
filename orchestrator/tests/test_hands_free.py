"""The open microphone: only sentences said to the computer act, and nothing it hears leaves this Mac."""
import os
import stat

import pytest

from voice_os.brain.hands_free import click_target, find_control, friendly, is_command, supports_intent
from voice_os.brain.tier0_aliases import Tier0
from voice_os.brain.tier1_local import Tier1Result
from voice_os.main import build

from fakes import FakeDaemon
from hands_free_samples import CHATTER, COMMANDS, TRICKY

APPS = ["Google Chrome", "Safari", "Notes", "Finder", "Cursor", "Spotify", "WhatsApp", "Obsidian", "Tor Browser", "Books", "Heylo", "Paired Devices"]
TREE = [{"id": "e1", "role": "AXButton", "label": "Save draft", "enabled": True}, {"id": "e2", "role": "AXButton", "label": "Export", "enabled": True},
        {"id": "e3", "role": "AXButton", "label": "Delete account", "enabled": True}]


class LiveSpy:
    def __init__(self): self.turns = []
    def available(self): return True
    async def text_turn(self, text): self.turns.append(text); raise AssertionError("hands-free speech reached the cloud tier")


class CloudSpy:
    def __init__(self): self.plans = []
    def available(self): return True
    async def plan(self, u, w): self.plans.append(u); raise AssertionError("hands-free speech reached the cloud planner")


@pytest.fixture()
def t0(cfg): return Tier0(cfg.aliases, apps=APPS)


@pytest.fixture()
def rig(cfg, tmp_path, t0):
    asked = []

    async def no(diff): asked.append(diff); return False
    d = FakeDaemon(front="Notes", title="Report", tree=TREE)
    o = build(cfg, d, confirm_decider=no, use_llama=False, traces_path=str(tmp_path / "t.db"), snapshot_dir=str(tmp_path / "s"))
    o.tier0, o.tier1, o.live, o.tier2, o.tier3 = t0, None, LiveSpy(), CloudSpy(), None
    o.activity_log = str(tmp_path / "activity.log")
    return type("R", (), dict(o=o, d=d, asked=asked, acts=lambda s: [c for c in d.calls if c[0].split(".")[0] in ("app", "ax", "hid", "jxa")]))()


@pytest.mark.parametrize("text", CHATTER + TRICKY)
def test_conversation_is_not_a_command(cfg, t0, text):
    assert not is_command(text, t0, cfg.allowed_apps)


@pytest.mark.parametrize("text", COMMANDS + ["Open crumb", "Open Slack.", "Scroll down a bit.", "Go to GitHub."])
def test_commands_pass(cfg, t0, text):
    assert is_command(text[0].upper() + text[1:] if text == "open Slack" else text, t0, cfg.allowed_apps)


@pytest.mark.parametrize("text", ["click the save icon", "where is the parse function defined", "press on regardless", "how much charge is left"])
async def test_unresolved_hands_free_speech_never_reaches_the_cloud(rig, text):
    r = await rig.o.handle(text, "handsfree")
    assert not r.ok and rig.o.live.turns == [] and rig.o.tier2.plans == [] and rig.acts() == []
    assert rig.d.earcons == []                                    # and makes no sound


async def test_click_is_resolved_on_this_mac_and_still_gated(rig):
    r = await rig.o.handle("Click Export.", "handsfree")
    assert r.ok and [c[0] for c in rig.acts()] == ["ax.perform"] and rig.acts()[0][1]["element"] == "e2"
    r = await rig.o.handle("Click delete account.", "handsfree")
    assert not r.ok and len(rig.asked) == 1 and len(rig.acts()) == 1   # asked, declined, not pressed


def test_ambiguous_names_are_not_guessed():
    two = [{"id": "e1", "label": "Open file", "enabled": True}, {"id": "e2", "label": "Open folder", "enabled": True}]
    assert find_control("open", two) is None and find_control("open file", two)["id"] == "e1"
    assert click_target("click the Export button") == "export" and click_target("type of thing") is None


async def test_open_goes_to_the_foreground_for_any_installed_app(rig):
    assert (await rig.o.handle("open WhatsApp", "handsfree")).ok
    assert (await rig.o.handle("go to github.com", "handsfree")).ok
    assert rig.acts() == [("app.open", {"name": "WhatsApp"}), ("app.open_url", {"url": "https://github.com"})]


async def test_opening_an_app_grants_no_control_over_it(rig):
    rig.d.front = "WhatsApp"                                       # installed, but not in allowed_apps
    assert not (await rig.o.handle("Click Export.", "handsfree")).ok
    assert not (await rig.o.handle("close tab", "handsfree")).ok
    assert rig.acts() == []


def test_small_router_needs_a_word_from_the_intent(cfg, t0):
    w = cfg.aliases["intent_words"]
    assert not supports_intent("It's time to me quick to the four four dis", "battery", t0, w)
    assert supports_intent("how much charge is left", "battery", t0, w)


async def test_activity_log_keeps_commands_but_only_counts_other_speech(rig):
    await rig.o.handle("open Notes", "handsfree")
    rig.o.note("handsfree", "my secret plan is this", why="not a command")
    text = open(rig.o.activity_log).read()
    assert "open Notes" in text and "secret" not in text and "ignored, 5 words" in text
    assert stat.S_IMODE(os.stat(rig.o.activity_log).st_mode) == 0o600


def test_plain_answers():
    assert friendly("battery", " -InternalBattery-0 (id=1)\t81%; discharging; 4:10 remaining present: true") == "Battery 81%, on battery, 4 h 10 left"
    assert friendly("time", "15:55\n") == "It's 15:55"


async def test_unusual_addresses_still_need_a_yes(rig):
    from voice_os.plan import Step
    from voice_os.main import TaskRun
    task = TaskRun("x", "x")
    for url in ("https://evil.example/?q=data", "http://evil.example", "https://me@evil.example"):
        with pytest.raises(Exception):
            await rig.o.run_step(task, Step(id="s", driver="app", op="open_url", args={"url": url}, mutating=True))
    assert rig.acts() == []


def test_resume_survives_an_accent_but_not_any_word():
    from voice_os.brain.hands_free import means_resume
    assert all(means_resume(x) for x in ("Resume.", "Rezume.", "Reçum", "Receume.", "resume three.", "carry on"))
    assert not any(means_resume(x) for x in ("Received a letter today", "Okay.", "Thank you.", "he resumed", "rest", ""))
