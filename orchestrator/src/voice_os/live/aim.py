"""Where a click on a point really goes. Host code: the model names a point, the Mac checks it against the screen.

Measured with gemini-4-live (23 and 24 Dec 2026, `evals/click_test.py`, `evals/live_e2e.py aim`): the first point of a
conversation is within 2 points of its target. After that the model sends the numbers of its earlier click again, whatever
pictures it has been sent since, and once told that it missed it lands about 30 points beside the target. So:

- `nearest`: a point on nothing, with nothing drawn under it, right beside one control: the click goes onto that control.
  Off unless `click_snap` is set: on the real screen it fired twice and both times onto a wrong button (24 Dec 2026).
- `Spots`: a point clicked before (or another point of the same control), where the screen has changed since: not clicked.
  The answer carries the screen as it is now and the places that changed, in the model's own units; it copies numbers far
  better than it reads them off a picture. The same when that earlier click changed nothing anywhere on the screen.

Never a guess: with two controls about as near, or something drawn under the point, the click goes where the model put it.
"""
from __future__ import annotations

import io
import math
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

REACH = 24.0        # points from the edge of a control; the near misses measured were 12 outside a 40-point square
CLEAR = 10.0        # the next control must be this much further away, or nothing says which one was meant
SAME = 8.0          # a click this near an earlier one is the same spot
SMALL = 64.0        # a control up to this size is clicked in its middle; a larger one (a field, a slider) at its nearest point
INSET = 8.0
FLAT = 20           # nothing drawn: the brightness of the whole patch within this much (JPEG noise is under 10)
TINT = 60           # and each colour within this much: a saturated edge 10 points away still bleeds 30 into a JPEG's blue
LUMA = np.array([0.299, 0.587, 0.114])
MOVED = 12.0        # mean change of a patch, 0..255, that is a different picture and not the same one scaled again
CELL = 16           # pixels: the grid on which changed places are found
KEEP_S = 600.0
ANSWER_S = 20.0     # the same point again this soon after being told is the model's answer: it is clicked


def pixels(jpeg: bytes | None) -> np.ndarray | None:
    if not jpeg:
        return None
    try:
        from PIL import Image
        return np.asarray(Image.open(io.BytesIO(jpeg)).convert("RGB"), dtype=np.int16)
    except Exception:  # noqa: BLE001  a picture that will not open decides nothing
        return None


def patch(img: np.ndarray | None, g: Any, px: float, py: float, half: float) -> np.ndarray | None:
    """The square of `half` points around a point of the display, cut from a picture of that display."""
    if img is None or g is None or not g.width or not g.height:
        return None
    sx, sy = img.shape[1] / g.width, img.shape[0] / g.height
    x0, x1 = round((px - g.x - half) * sx), round((px - g.x + half) * sx)
    y0, y1 = round((py - g.y - half) * sy), round((py - g.y + half) * sy)
    out = img[max(0, y0): max(0, y1), max(0, x0): max(0, x1)]
    return out if out.size else None


def flat(p: np.ndarray | None) -> bool:
    """Nothing is drawn there. An unknown patch is not flat: without the picture nothing is moved."""
    if p is None:
        return False
    light = p @ LUMA
    return float(light.max() - light.min()) < FLAT and int((p.max(axis=(0, 1)) - p.min(axis=(0, 1))).max()) < TINT


def moved(a: np.ndarray | None, b: np.ndarray | None) -> bool:
    if a is None or b is None or a.shape != b.shape:
        return False
    return float(np.abs(a - b).mean()) > MOVED


def control_at(tree: list[dict[str, Any]], px: float, py: float) -> dict[str, Any] | None:
    best = None
    for el in tree or []:
        f = el.get("frame") or []
        if len(f) == 4 and min(f[2], f[3]) > 0 and f[0] <= px <= f[0] + f[2] and f[1] <= py <= f[1] + f[3]:
            if best is None or f[2] * f[3] < best[0]:
                best = (f[2] * f[3], el)
    return best[1] if best else None


@dataclass(frozen=True)
class Snap:
    x: float
    y: float
    label: str
    by: float           # how far the click was moved, in points


def nearest(tree: list[dict[str, Any]], px: float, py: float) -> Snap | None:
    """The one control right beside a point that is on none. None when there is no such control, or two."""
    found: list[tuple[float, dict[str, Any]]] = []
    for el in tree or []:
        f = el.get("frame") or []
        if len(f) != 4 or min(f[2], f[3]) <= 0 or not el.get("enabled", True):
            continue
        d = math.hypot(max(f[0] - px, 0.0, px - f[0] - f[2]), max(f[1] - py, 0.0, py - f[1] - f[3]))
        if d == 0:
            return None                         # it is on a control: nothing to correct
        if d <= REACH + CLEAR:
            found.append((d, el))
    found.sort(key=lambda t: t[0])
    if not found or found[0][0] > REACH or (len(found) > 1 and found[1][0] - found[0][0] < CLEAR):
        return None
    x, y, w, h = found[0][1]["frame"]
    cx = x + w / 2 if w <= SMALL else min(max(px, x + INSET), x + w - INSET)
    cy = y + h / 2 if h <= SMALL else min(max(py, y + INSET), y + h - INSET)
    return Snap(round(cx, 2), round(cy, 2), str(found[0][1].get("label") or ""), round(math.hypot(cx - px, cy - py), 1))


def _cells(before: np.ndarray, after: np.ndarray, g: Any = None, window: Any = None) -> np.ndarray:
    """The 16-pixel cells in which two pictures of the display differ; with a window (x, y, width, height in points), only
    the cells that lie wholly inside it. The menu bar's clock changes every second, and so does a spinner in another app."""
    h, w = before.shape[0] // CELL, before.shape[1] // CELL
    d = np.abs(before[: h * CELL, : w * CELL] - after[: h * CELL, : w * CELL]).max(axis=2)
    cells = d.reshape(h, CELL, w, CELL).mean(axis=(1, 3)) > MOVED
    if window is not None and g is not None and len(window) == 4 and g.width and g.height:
        sx, sy = before.shape[1] / g.width / CELL, before.shape[0] / g.height / CELL
        x0, y0 = math.ceil((window[0] - g.x) * sx), math.ceil((window[1] - g.y) * sy)
        x1, y1 = math.floor((window[0] + window[2] - g.x) * sx), math.floor((window[1] + window[3] - g.y) * sy)
        inside = np.zeros_like(cells)
        inside[max(0, y0): max(0, y1), max(0, x0): max(0, x1)] = True
        cells &= inside
    return cells


def unchanged(before: np.ndarray | None, after: np.ndarray | None, g: Any = None, window: Any = None) -> bool:
    """Two pictures with nothing different in them, anywhere or (given one) in the window. Unknown is not unchanged."""
    return before is not None and after is not None and before.shape == after.shape and not _cells(before, after, g, window).any()


def changed_places(before: np.ndarray | None, after: np.ndarray | None, g: Any = None, window: Any = None,
                   limit: int = 4) -> list[tuple[int, int]]:
    """Middles of the few small places where two pictures of the display differ, in 0..1000 units; given a window, only
    inside it. None when the whole of it moved (a page loaded): then there is nothing short to say."""
    if before is None or after is None or before.shape != after.shape:
        return []
    cells = _cells(before, after, g, window)
    h, w = cells.shape
    if not cells.any() or cells.mean() > 0.08:
        return []
    seen = np.zeros_like(cells)
    out: list[tuple[int, tuple[int, int]]] = []
    for y0, x0 in zip(*np.nonzero(cells)):
        if seen[y0, x0]:
            continue
        stack, box = [(int(y0), int(x0))], [int(y0), int(x0), int(y0), int(x0)]
        seen[y0, x0] = True
        n = 0
        while stack:
            y, x = stack.pop()
            n += 1
            box = [min(box[0], y), min(box[1], x), max(box[2], y), max(box[3], x)]
            for yy in range(max(0, y - 1), min(h, y + 2)):
                for xx in range(max(0, x - 1), min(w, x + 2)):
                    if cells[yy, xx] and not seen[yy, xx]:
                        seen[yy, xx] = True
                        stack.append((yy, xx))
        cy, cx = (box[0] + box[2] + 1) / 2 * CELL, (box[1] + box[3] + 1) / 2 * CELL
        out.append((n, (round(cx / before.shape[1] * 1000), round(cy / before.shape[0] * 1000))))
    if len(out) > limit:
        return []
    return [p for _, p in sorted(out, key=lambda t: -t[0])]


@dataclass
class Spot:
    x: float
    y: float
    seen: bytes | None      # the screen just before that click, taken without the mouse pointer
    at: float
    told: float | None = None       # when the model was last told that this place is not what it was


class Spots:
    """The points clicked in this conversation, each with the screen as the model knew it then."""
    def __init__(self, keep: int = 24):
        self.all: deque[Spot] = deque(maxlen=keep)

    def clear(self) -> None:
        self.all.clear()

    def at(self, px: float, py: float, now: float, on: dict[str, Any] | None = None) -> Spot | None:
        """The latest click at this point, or anywhere on the control this point is on."""
        f = (on or {}).get("frame") or []
        for s in reversed(self.all):
            if now - s.at > KEEP_S:
                continue
            if math.hypot(s.x - px, s.y - py) <= SAME or (len(f) == 4 and f[0] <= s.x <= f[0] + f[2] and f[1] <= s.y <= f[1] + f[3]):
                return s
        return None

    def forget(self, spot: Spot) -> None:
        try:
            self.all.remove(spot)
        except ValueError:
            pass

    def add(self, px: float, py: float, seen: bytes | None, now: float) -> None:
        old = self.at(px, py, now)
        if old is not None:
            self.forget(old)
        self.all.append(Spot(px, py, seen, now))
