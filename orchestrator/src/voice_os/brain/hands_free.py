"""Decides whether something heard by the always-on microphone was said *to* the computer.

The microphone hears phone calls, TV and dictation. A classifier that must pick one of N intents will always find one, so the test
comes first and is purely lexical: the sentence has to be shaped like a command. Anything else is dropped in silence: no sound,
no HUD, no model. Even a sentence that passes is handled on this Mac only: hands-free speech never reaches a cloud model, with or
without a screenshot. A Skydive conversation bypasses this file entirely.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from difflib import SequenceMatcher
from typing import Any

from .tier0_aliases import Tier0, normalize

MAX_WORDS = 9
# One-word aliases that people also say to each other all day ("time", "stop", "notes") need a second word when hands-free.
SINGLE_WORD_OK = {"battery", "batterie", "mute", "unmute", "louder", "quieter", "pause", "screenshot", "undo"}
_POLITE = re.compile(r"^(hey |ok |okay |please |computer |can you |could you |would you |will you |now |just )+")
_OPEN = re.compile(r"^(open|launch|switch to|go to|focus|activate|visit)\s+(up\s+|the\s+|my\s+)?(?P<rest>.+)$")
_CLICK = re.compile(r"^(?P<verb>click|press|tap|select|hit)\s+(on\s+)?(the\s+)?(?P<what>.+?)(\s+(button|link|tab|menu|checkbox))?$")
# Shapes the local router may finish (each names its object: "turn the oven down" must not pass for "turn the volume down").
_LOCAL = re.compile(
    r"^(turn|set|make|raise|lower|increase|decrease|put)\b.*\b(volume|sound|dark mode|light mode)\b"
    r"|^(turn|make) it (a bit |a little |much )?(louder|quieter|softer|up|down)$"
    r"|^(check|show|whats|what is|how much|hows)\b.*\b(battery|charge|git|branch|commits?)\b"
    r"|^(where is|find)\b.*\b(defined|todos|symbol|function|class)\b"
    r"|^(new|close|reload|next|previous|reopen)\b.*\b(tab|page|track|song)$"
    r"|^(take|capture)\b.*\bscreen(shot)?$")


def _plain(text: str) -> str:
    t = re.sub(r"[^a-z0-9. ]+", "", text.lower().replace("’", "'").replace("'", "")).strip(" .")
    return _POLITE.sub("", re.sub(r"\s+", " ", t))


def click_target(text: str) -> str | None:
    """'click the Export button' -> 'export'. Resolved against the front window's own controls, on this Mac."""
    m = _CLICK.match(_plain(text))
    return m["what"] if m and len(m["what"].split()) <= 4 else None


def find_control(target: str, tree: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The one enabled control with that name, or None when there is none or more than one."""
    rows = [(e, _plain(str(e.get("label") or ""))) for e in tree if e.get("enabled", True)]
    for hits in ([e for e, lab in rows if lab == target], [e for e, lab in rows if re.search(rf"\b{re.escape(target)}\b", lab)]):
        if hits:
            return hits[0] if len(hits) == 1 else None
    return None


def is_command(text: str, tier0: Tier0, known_apps: Iterable[str] = ()) -> bool:
    """`known_apps`: the only apps a sound-alike may open hands-free ("open the box" must not launch Books)."""
    if text.count(",") > 1 or re.search(r"[.?!]\s+\w", text):       # more than one sentence: that is talk
        return False
    t = _plain(text)
    words = t.split()
    if not words or len(words) > MAX_WORDS:
        return False
    if len(words) == 1:
        return t in SINGLE_WORD_OK
    m = tier0.match(text, allow_fuzzy=False)
    if m and m.alias_id not in ("open_app", "open_site"):
        return True
    o = _OPEN.match(t)
    if o:                                                           # "open <something this Mac or the site list knows>"
        if m and len(o["rest"].split()) <= 4:
            return m.exact or m.slots.get("app") in set(known_apps)
        name = re.search(r"\b(?:open|launch)\s+([A-Z][\w-]+)\W*$", text, re.I)      # a proper noun we don't know is worth a quiet
        return bool(name and name[1][0].isupper())                                 # "not installed"; "open season" is not
    return click_target(text) is not None or (bool(_LOCAL.match(t)) and len(words) <= 7)


def supports_intent(text: str, intent: str, tier0: Tier0, intent_words: dict[str, list[str]] | None = None) -> bool:
    """The small router is over-confident ("it's time to meet" -> `time`). Its pick counts only if the sentence contains a word that
    belongs to that intent."""
    if intent in ("open_app", "navigate", "find_symbol", "ax_press"):
        return True                                                 # checked against real inventories when the step is built
    said = set(normalize(text))
    own = {w for ph, aid in tier0.phrases if aid == intent for w in ph.split()} | set((intent_words or {}).get(intent, []))
    return bool(said & (own - {"what", "check", "show", "open", "which", "current"}))


def means_resume(text: str) -> bool:
    """Only asked while everything is paused, so a near miss of the word ("Reçume.") is enough."""
    t = _plain(text.replace("ç", "s"))
    return t in ("resume", "carry on", "continue", "wake up") or (len(t.split()) <= 2 and SequenceMatcher(None, t.split()[0] if t else "", "resume").ratio() >= 0.7)


def friendly(alias_id: str, output: Any) -> str | None:
    """Plain answer for the two questions people actually ask out loud."""
    out = str(output or "")
    if alias_id == "battery" and (m := re.search(r"(\d+)%;\s*([a-z ]+)", out)):
        state = {"discharging": "on battery", "charged": "plugged in", "finishing charge": "almost full", "AC attached": "plugged in"}.get(m[2], m[2])
        left = re.search(r"(\d+):(\d\d) remaining", out)
        more = f", {int(left[1])} h {left[2]} left" if left and m[2] == "discharging" and left[0] != "0:00 remaining" else ""
        return f"Battery {m[1]}%, {state}{more}"
    if alias_id == "time" and (m := re.search(r"\d{1,2}:\d\d", out)):
        return f"It's {m[0]}"
    return None
