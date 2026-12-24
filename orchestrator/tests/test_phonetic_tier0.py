import random
import socket
import time

import pytest
from rapidfuzz import fuzz

from voice_os.brain import phonetic as P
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
        assert (m.steps[0].driver, m.steps[0].op, m.steps[0].args) == ("app", "open", {"name": "Google Chrome"})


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
    assert t0.match("open chrome").steps[0].args == {"name": "Google Chrome"}


def test_phonetic_score_is_symmetric_enough_and_bounded():
    assert phonetic_score("chrome", "chrome") == pytest.approx(1.0, abs=0.05)
    assert phonetic_score("banana", "chrome") < 0.5


def test_installed_app_scan_finds_real_apps():
    apps = installed_apps()
    assert any(a in apps for a in ("Safari", "Finder"))


# The names are worked out once, when the index is built: the answers must be what working them out on every call gave.
def test_app_names_are_not_cleaned_and_encoded_again_on_every_request(monkeypatch):
    idx = PhoneticAppIndex([f"{a} {n}" for a in APPS for n in ("Alpha", "Beta", "Gamma")])
    calls = []
    real = P._clean
    monkeypatch.setattr(P, "_clean", lambda s: calls.append(s) or real(s))
    for ask in (idx.resolve, idx.suggest):
        calls.clear()
        ask("safary browser thing")
        assert len(calls) <= 3, f"{len(calls)} cleanings for one request over {len(idx.variants)} names"


def _plain_score(spoken, target):
    """The score worked out from the two strings alone, nothing kept."""
    sa, sb = P.phrase_codes(spoken)
    ta, tb = P.phrase_codes(target)
    if not (sa and ta):
        return 0.0
    code = max(fuzz.ratio(x, y) for x in {sa, sb} for y in {ta, tb}) / 100.0
    if sa[0] != ta[0] and sb[0] != tb[0] and sa[0] != tb[0] and sb[0] != ta[0]:
        code *= 0.6
    score = 0.75 * code + 0.25 * (fuzz.ratio(P._clean(spoken), P._clean(target)) / 100.0)
    for x in {sa, sb}:
        for y in {ta, tb}:
            if len(P._clean(spoken).replace(' ', '')) >= 4 and len(x) >= 2 and len(y) == len(x) + 1 and x[0] == y[0] and P._is_subseq(x, y):
                score = max(score, 0.74)
    return score


def _plain_best(idx, spoken, skip_parts):
    s = " ".join(t for t in P._clean(spoken).split() if t not in P._STOP)
    said, best = s.split(), {}
    for text, app in idx.variants:
        if skip_parts and text != P._clean(app) and text in said and len(said) > 1:
            continue
        sc = _plain_score(s, text)
        if not skip_parts and set(said) & set(text.split()):
            sc = max(sc, 0.7)
        if sc > best.get(app, 0.0):
            best[app] = sc
    return s, best


def test_scores_are_the_same_as_working_every_name_out_afresh():
    r = random.Random(3)
    words = "Safari Chrome Café Zoë Studio Code Pro 2 3D X OmniPlan iTerm Note Mail Photo Desk Ürün Kit".split()
    apps = APPS + ["", "X", "7", "OmniPlan 3", "Café Zoë", "ÉcranNoir", "Safari"] + [" ".join(r.sample(words, r.randint(1, 3))) for _ in range(40)]
    idx = PhoneticAppIndex(apps, {"crumb": "Google Chrome"}, {"browser": "Safari"})
    idx.apps.append("Added Later")
    idx.variants.append(("added later", "Added Later"))             # added after building: still scored
    asked = ["", "a", "7", "the app", "added layter", "browzer", "kafe zoe"]
    for _ in range(300):
        s = list(" ".join(r.choice(apps + words) for _ in range(r.choice((1, 1, 2, 30)))))
        for _ in range(r.randint(0, 3)):
            if s:
                s[r.randrange(len(s))] = r.choice("aeiouckmnrstéh ")
        asked.append("".join(s))
    for q in asked:
        s, best = _plain_best(idx, q, skip_parts=False)
        ranked = [a for a, sc in sorted(best.items(), key=lambda kv: (-kv[1], len(kv[0]))) if sc >= 0.58]
        assert idx.suggest(q) == (ranked[:5] if s else []), q
        s, best = _plain_best(idx, q, skip_parts=True)
        hit = idx.resolve(q)
        if hit is None or hit.how == "phonetic":
            top = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
            second = top[1][1] if len(top) > 1 else 0.0
            sure = len(s.replace(" ", "")) >= 2 and top and top[0][1] >= idx.THRESHOLD and top[0][1] - second >= idx.MARGIN
            assert (hit and (hit.app, hit.score, hit.runner_up)) == ((top[0][0], top[0][1], second) if sure else None), q
    assert idx.resolve("added layter").app == "Added Later"
