"""Dirty-frame suppression: a screen frame identical to the last one the model saw is never uploaded again."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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
