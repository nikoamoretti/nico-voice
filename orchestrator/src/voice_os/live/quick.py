"""Commands the Mac runs itself in a conversation, about 0.3 s after the last sound instead of Gemini's 0.8 s.

Three small parts. `ShortUtterance` finds where a short sentence ends in the microphone's chunks, by loudness alone. The
daemon's recogniser turns that clip into words. `quick_command` looks the whole sentence up in the Tier-0 alias list and
accepts only the few that are harmless to do too early or twice: scrolling, the tab beside this one, back and forward, and
opening an app that is named exactly. Everything else, and anything longer, is Gemini's as before. Gemini still hears the
same words and usually asks for the same action a moment later: `same_action` is how the host knows not to do it again.
"""
from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import numpy as np


# alias id (config/aliases.yaml) -> the conversation's own tool call, as Gemini makes it for the same words
BY_ALIAS: dict[str, tuple[str, dict[str, Any]]] = {
    "scroll_down": ("scroll_xy", {"x": 500, "y": 500, "dy": -500}),
    "scroll_up": ("scroll_xy", {"x": 500, "y": 500, "dy": 500}),
    "next_tab": ("switch_tab", {"direction": "next"}),
    "previous_tab": ("switch_tab", {"direction": "previous"}),
    "go_back": ("browser_nav", {"action": "back"}),
    "go_forward": ("browser_nav", {"action": "forward"}),
}
OPENERS = ("open", "launch")            # "go Chrome", "get Notes" and "show Finder" are not said to open an app
FAR = 1000                              # a scroll further than this is a different request ("to the bottom")
ALREADY = "already done by the Mac the moment the user stopped speaking: do not do it again, and say nothing about it"


@dataclass(frozen=True)
class QuickCommand:
    name: str
    args: dict[str, Any] = field(compare=False)
    key: str = ""                       # what makes two of them the same request

    @staticmethod
    def of(name: str, args: dict[str, Any]) -> "QuickCommand":
        return QuickCommand(name, args, f"{name}:{sorted(args.items())}")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, QuickCommand) and self.key == other.key

    def __hash__(self) -> int:
        return hash(self.key)


def quick_command(tier0: Any, said: str) -> QuickCommand | None:
    """The whole sentence is one of the quick commands, or None. Never a guess: no fuzzy phrases, no app that only sounds alike."""
    if tier0 is None or not said or len(said) > 60:
        return None
    try:
        m = tier0.match(said, allow_fuzzy=False)
    except Exception:  # noqa: BLE001
        return None
    if m is None or not m.exact:
        return None
    if m.alias_id in BY_ALIAS:
        name, args = BY_ALIAS[m.alias_id]
        return QuickCommand.of(name, dict(args))
    # "open Chrome", by a fixed alias or by the installed app's exact name; "Chrome" or "Notes" alone is just a word in a room
    step = m.steps[0] if len(m.steps) == 1 else None
    if step is not None and step.driver == "app" and step.op == "open" and words(said)[:1] and words(said)[0] in OPENERS:
        app = str(m.slots.get("app") or step.args.get("name") or "")
        return QuickCommand.of("open_app", {"app_name": app}) if app else None
    return None


def words(said: str) -> list[str]:
    """Every word, lower case: unlike the alias list's own reading, "to" and "the" count here."""
    return re.findall(r"[a-z0-9']+", said.lower().replace("’", "'"))


def same_action(done: QuickCommand, name: str, args: dict[str, Any] | None, phonetic: Any = None) -> bool:
    """Gemini is asking for what the Mac has just done for the same words."""
    a = args or {}
    if name != done.name:
        return False
    try:
        if name == "scroll_xy":
            dy, want = int(a.get("dy", 0)), int(done.args["dy"])
            return not int(a.get("dx", 0) or 0) and dy * want > 0 and abs(dy) <= FAR
        if name == "switch_tab":
            return not str(a.get("name") or "").strip() and str(a.get("direction") or "").strip().lower() == done.args["direction"]
        if name == "browser_nav":
            return str(a.get("action") or "").strip().lower() == done.args["action"]
        if name == "open_app":
            asked, did = str(a.get("app_name") or "").strip(), str(done.args["app_name"])
            if asked.lower() == did.lower():
                return True
            hit = phonetic.resolve(asked) if phonetic is not None and asked else None
            return bool(hit and hit.app == did)
    except (TypeError, ValueError):
        return False
    return False


def starts_like(so_far: str, whole: str) -> bool:
    """Gemini's transcript, as far as it has come, is the beginning of what the Mac heard, and no more than that."""
    a, b = words(so_far), words(whole)
    return bool(a) and a == b[:len(a)]


def loudness(pcm: bytes) -> float:
    """How loud a 16-bit chunk is: its root mean square, or that of its sample-to-sample change when that is larger. The second
    is what an "s" or a "t" has: measured by level alone, "open notes" ended at "note" and "next tab" fell in two."""
    n = len(pcm) - len(pcm) % 2
    if n < 4:
        return 0.0
    x = np.frombuffer(pcm[:n], dtype="<i2").astype(np.float32)
    d = np.diff(x)
    return float(max(np.dot(x, x) / x.size, np.dot(d, d) / d.size) ** 0.5)


class ShortUtterance:
    """Where a short sentence ends, from loudness alone. `feed` returns the clip (a little before the first sound, the speech,
    the quiet after it) once `silence_ms` of quiet has followed between `min_ms` and `max_ms` of speech. Longer speech is a
    sentence for Gemini and gives nothing. The room's own level is followed, so a fan does not count as someone talking."""

    QUIET = 250.0                       # 16-bit units: under this nothing is speech, whatever the room
    OVER_ROOM = 3.5
    ONSET = 2                           # loud chunks in a row before it counts: a click or a key is one

    def __init__(self, silence_ms: int = 200, min_ms: int = 240, max_ms: int = 2500, chunk_ms: int = 40, lead_ms: int = 200):
        self.chunk_ms = chunk_ms
        self.need_quiet = max(1, round(silence_ms / chunk_ms))
        self.min_chunks, self.max_chunks = max(1, round(min_ms / chunk_ms)), round(max_ms / chunk_ms)
        self.lead: deque[bytes] = deque(maxlen=round(lead_ms / chunk_ms) + self.ONSET)    # the quiet before, and the first sound
        self.room = 100.0
        self.floor = 100.0              # the same, but never raised by speech: a long sentence is not taken for the room
        self.sound_at = 0.0             # when there was last a sound over the floor, two chunks or more
        self.sounds = 0                 # how many such chunks in a row, up to now
        self.onsets = 0                 # how many times speech has started: a caller compares it to know someone went on
        self.speaking = False
        self.last_loud_at = 0.0
        self._clip: list[bytes] = []
        self._loud_run = self._quiet_run = self._spoken = 0
        self._too_long = False

    def feed(self, pcm: bytes, now: float) -> bytes | None:
        level = loudness(pcm)
        loud = level > max(self.QUIET, self.room * self.OVER_ROOM)
        over = level > max(self.QUIET, self.floor * self.OVER_ROOM)
        self.sounds = self.sounds + 1 if over else 0
        if self.sounds >= self.ONSET:
            self.sound_at = now
        if not over and not self.speaking:
            self.floor = level if level < self.floor else self.floor + (level - self.floor) * 0.05
        if not self.speaking:
            if not loud:                # the room is learnt from what is not speech; the first word must not raise the bar for the rest
                self.room = level if level < self.room else self.room + (level - self.room) * 0.05
            self._loud_run = self._loud_run + 1 if loud else 0
            self.lead.append(pcm)
            if self._loud_run >= self.ONSET:
                self.speaking, self._too_long = True, False
                self.onsets += 1
                self._clip = list(self.lead)
                self._spoken, self._quiet_run = self._loud_run, 0
                self.last_loud_at = now
                self.lead.clear()
            return None
        if not self._too_long:
            self._clip.append(pcm)
        if loud:
            self._spoken += self._quiet_run + 1
            self._quiet_run = 0
            self.last_loud_at = now
            if self._spoken > self.max_chunks:
                self._too_long, self._clip = True, []
                self.room += (level - self.room) * 0.02     # a noise that never stops becomes the room, or nothing would ever end
            return None
        self._quiet_run += 1
        if self._quiet_run < self.need_quiet:
            return None
        clip, short = b"".join(self._clip), not self._too_long and self._spoken >= self.min_chunks
        self.speaking, self._clip, self._loud_run = False, [], 0
        return clip if short else None
