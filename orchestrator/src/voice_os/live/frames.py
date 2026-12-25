"""Dirty-frame suppression: a screen frame identical to the last one the model saw is never uploaded again. And pacing: while
nobody speaks or acts a changing screen is worth a picture now and then, not one a second."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .quick import ShortUtterance

CALM_FIRST_S = 4.0                      # nobody speaks or acts: this long after the last picture the next one may go
CALM_MOST_S = 20.0                      # then twice as long each time while the screen keeps changing, up to this
NOISE = 3                               # this many sounds in a row that brought no words: the room is noisy
LASTS_S = 0.4                           # and there a sound has to last this long to be taken for someone talking
LATE_WORDS_S = 3.0                      # Gemini's transcript of a sound comes well within this


@dataclass
class FrameGate:
    last_hash: str | None = None
    sent: int = 0
    suppressed: int = 0
    last_meta: dict[str, Any] = field(default_factory=dict)

    def offer(self, meta: dict[str, Any]) -> bool:
        """True if the frame should be sent. `meta` is the daemon's screen.capture_frame answer."""
        h = meta.get("frame_hash")
        has_pixels = bool(meta.get("jpeg_b64"))
        if "display" in meta:
            self.last_meta = {k: meta[k] for k in ("display", "width", "height") if k in meta}
        if not has_pixels or meta.get("changed") is False or (h is not None and h == self.last_hash):
            self.suppressed += 1
            return False
        self.last_hash = h
        self.sent += 1
        return True

    def reset(self) -> None:
        self.last_hash = None


class Pace:
    """When an automatic picture is worth taking. Someone talking or something being done: whenever the loop asks, as it always
    was. Otherwise `due` spaces them out, and `hear` says that a sentence has just begun: the moment for a new one, since the
    model aims from the picture it has when the sentence ends. Speech is found by loudness, with or without quick commands. A
    voice it does not notice would leave the model with an old picture, so nothing is held back until it has noticed one."""

    def __init__(self, silence_ms: int = 500, notices: bool = False):
        self.voice = ShortUtterance()
        self.pause = silence_ms / 1000.0        # quiet for this long ends a sentence for Gemini
        self.gap = CALM_FIRST_S
        self.sounds = 0                         # how many have begun since words last came
        self.talk = False                       # the newest one was taken for someone talking
        self.notices = notices                  # the last words Gemini heard had been noticed here, as sound, before they came
        self.calm = False                       # the last `due` found nobody speaking or acting
        self._began = self._talked_at = 0.0

    def hear(self, pcm: bytes, now: float) -> bool:
        """One microphone chunk. True once for each sentence, as it begins."""
        v = self.voice
        onsets, last = v.onsets, v.last_loud_at
        v.feed(pcm, now)
        if v.onsets != onsets:
            self._began = now
            if now - last >= self.pause:
                self.sounds, self.talk = self.sounds + 1, False
        starts = not self.talk and v.speaking and (not self.noisy or now - self._began >= LASTS_S)
        self.talk = self.talk or starts
        if self.talk:
            self._talked_at = v.last_loud_at
        return starts

    @property
    def noisy(self) -> bool:
        return self.sounds > NOISE

    def words(self, now: float) -> bool:
        """Gemini heard words. True if `hear` missed them, for the first time: the picture may be an old one."""
        noticed, self.sounds = self.notices, 0
        self.notices = now - self._talked_at <= LATE_WORDS_S
        return noticed and not self.notices

    def talking(self, now: float) -> bool:
        return self.talk and (self.voice.speaking or now - self._talked_at < self.pause)

    def due(self, now: float, last: float, acting: bool) -> bool:
        """`last`: when the newest picture was sent."""
        self.calm = self.notices and not (acting or self.talking(now))
        if not self.calm:
            self.gap = CALM_FIRST_S
        return not self.calm or now - last >= self.gap

    def sent(self, now: float, last: float) -> None:
        """One has gone, `last` being the one before. A screen that had been still for long starts from the short gap again."""
        if self.calm:
            self.gap = CALM_FIRST_S if now - last > 2 * CALM_MOST_S else min(2 * self.gap, CALM_MOST_S)
