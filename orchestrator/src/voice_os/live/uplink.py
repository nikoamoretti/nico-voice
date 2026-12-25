"""How far behind the line to Gemini is. Voice and video share one socket, and a send returns once the bytes are buffered: on a
slow uplink pictures piled up in front of the voice. A ping goes behind each picture, and its round trip says when the other end
has read it (24 Dec 2026)."""
from __future__ import annotations

import asyncio
from typing import Any

from .gemini_live_client import ping_behind

FRAME_ACK_S = 10.0      # a picture whose pong is not back by then is not waited for any longer
BEHIND_S = 0.25         # a round trip this much over the line's best one: pictures are waiting on the line


class Uplink:
    """One socket's. It never waits for anything: a ping that raises or never returns holds up neither a picture nor an answer."""

    def __init__(self, session: Any):
        self.session = session
        self.best: float | None = None          # the shortest round trip seen: the line with next to nothing on it
        self.last: float | None = None          # the newest picture's
        self._out: list[tuple[asyncio.Future[float], float]] = []   # pictures not yet read: round trip, when sent
        self._first = ping_behind(session)      # nothing but this on the line yet

    def sent(self, now: float) -> None:
        """A picture has just been handed to the socket."""
        self._read(now)
        trip = ping_behind(self.session)
        if trip is not None:
            self._out.append((trip, now))

    def behind(self, now: float) -> bool:
        """Should the next automatic picture wait? Far is not slow: on a line a long way off, one more may follow the last
        while that one is no later than the line's own distance makes it. Never more than two, and only one until the line has
        shown that it keeps up."""
        self._read(now)
        if len(self._out) != 1:
            return bool(self._out)
        if self.best is None or self.last is None:
            return True
        limit = self.best + BEHIND_S
        return self.last > limit or now - self._out[0][1] > limit

    def _read(self, now: float) -> None:
        if self._first is not None and self._first.done():
            self._time(self._first)
            self._first = None
        waiting = []
        for trip, at in self._out:
            if trip.done():
                self.last = self._time(trip)
            elif now - at < FRAME_ACK_S:
                waiting.append((trip, at))
            else:
                self.last = None
        self._out = waiting

    def _time(self, trip: "asyncio.Future[float]") -> float | None:
        if trip.cancelled() or trip.exception() is not None or not isinstance(trip.result(), (int, float)):
            return None
        took = trip.result()
        self.best = took if self.best is None else min(self.best, took)
        return took
