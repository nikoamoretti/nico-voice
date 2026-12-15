import socket
import time

import pytest

from voice_os.brain.phonetic import PhoneticAppIndex, installed_apps, phonetic_score
from voice_os.brain.tier0_aliases import Tier0
from voice_os.config import load_config

APPS = ["Google Chrome", "Safari", "Notes", "Slack", "Cursor", "Terminal", "Finder", "Visual Studio Code", "Messages", "Mail",
        "Music", "Calendar", "System Settings"]


@pytest.fixture()
def cfg():
    return load_config()


@pytest.fixture()
def t0(cfg):
    return Tier0(cfg.aliases, apps=APPS)


@pytest.fixture()
def blocked_network(monkeypatch):
    def refuse(*a, **k):
        raise OSError("airplane mode")
    monkeypatch.setattr(socket.socket, "connect", refuse)


def test_open_crumb_and_open_comb_resolve_to_google_chrome_offline(t0, blocked_network):
    for utterance in ("open crumb", "open comb", "hey please open crome", "launch krome"):
        m = t0.match(utterance)
        assert m and m.alias_id == "open_app" and m.slots == {"app": "Google Chrome"}, utterance
        assert 'Application("Google Chrome").activate()' in m.steps[0].args["script"]


def test_crumb_resolves_by_sound_alone_without_the_confusion_table():
    idx = PhoneticAppIndex(APPS)                     # no confusion/synonym tables
    hit = idx.resolve("crumb")
    assert hit and hit.app == "Google Chrome" and hit.how == "phonetic" and hit.score > 0.72


def test_resolution_is_fast_enough_for_tier0(t0):
    t0.match("open crumb")
    t = time.perf_counter()
    for _ in range(300):
        t0.match("open crumb"); t0.match("open comb"); t0.match("launch cursor")
    assert (time.perf_counter() - t) / 900 * 1000 < 5.0


def test_asr_slips_seen_on_accented_voices_are_recovered(t0):
    assert t0.match("open cosa").slots["app"] == "Cursor"          # Parakeet heard "Open COSA" for "open Cursor"
    assert t0.match("open crypto").slots["app"] == "Google Chrome"  # ... and "Open crypto" for "open Chrome"
    assert t0.match("switch to vs code").slots["app"] == "Visual Studio Code"


def test_unrelated_words_do_not_launch_apps(t0):
    for u in ("open banana", "open the pod bay doors", "launch zzzz"):
        assert t0.match(u) is None


def test_ambiguity_is_not_guessed():
    idx = PhoneticAppIndex(["Camera", "Chrome Remote", "Cam Scanner"])
    assert idx.resolve("cam") is None or idx.resolve("cam").how == "exact"


def test_exact_aliases_still_win_over_the_dynamic_path(t0):
    assert t0.match("battery").alias_id == "battery"
    assert t0.match("open chrome").alias_id == "open_chrome"
    assert 'Google Chrome' in t0.match("open chrome").steps[0].args["script"]


def test_phonetic_score_is_symmetric_enough_and_bounded():
    assert phonetic_score("chrome", "chrome") == pytest.approx(1.0, abs=0.05)
    assert phonetic_score("banana", "chrome") < 0.5


def test_installed_app_scan_finds_real_apps():
    apps = installed_apps()
    assert any(a in apps for a in ("Safari", "Finder"))


def test_stray_hands_free_speech_is_ignored_but_commands_pass(t0):
    from voice_os.main import is_stray_speech
    for noise in ("Thank you.", "you", "Okay.", "hmm", "Thanks for watching!", "so", "Yeah"):
        assert is_stray_speech(noise, t0), noise
    for cmd in ("battery", "undo last", "open crumb", "open Slack and Finder", "scroll down a bit please"):
        assert not is_stray_speech(cmd, t0), cmd
