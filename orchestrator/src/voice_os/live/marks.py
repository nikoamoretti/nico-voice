"""Numbers drawn beside the controls of the window in front, in a picture that answers the model's own call.

gemini-4-live recognises a control well and measures where it is badly (`aim.py`). With a number beside each control it only
has to say which: the Mac knows where that one is. The tags are in the model's picture only, never on the user's screen.

It reads the numbers when the picture has just come back as the answer to its call. Drawn on the running video instead, it
did not look: it said the number it had used before, or the next one of a row (21, 23, 24, 27, 28, "29"), or any (24 Dec 2026).
So a number is good for the request whose answer showed it and for nothing else, and numbers are drawn at random.
"""
from __future__ import annotations

import io
import random
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np

TAGGED_SIDE = 80.0      # up to this size a control is an icon or a small button; larger ones with a name have words to click on
FIELDS = frozenset({"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField", "AXPopUpButton", "AXSlider"})
LEAST_SIDE = 6.0
ROW = 10.0              # points between the middles of two controls that are still in one row
NAME = 30
KINDS = {"AXCheckBox": "checkbox", "AXRadioButton": "option", "AXTextField": "text field", "AXTextArea": "text field", "AXSearchField": "search field",
         "AXComboBox": "text field", "AXPopUpButton": "menu", "AXMenuButton": "menu", "AXLink": "link", "AXSlider": "slider", "AXSwitch": "switch"}
MOST = 60               # tags on one picture: past this they cover what they are beside, and there must be numbers to change to
FIRST, LAST = 10, 99    # with three digits it looked at the right button and read 520 for 530, 801 for 601
FONT_PX = 15
FONT = "/System/Library/Fonts/Helvetica.ttc"


@dataclass
class Mark:
    n: int
    role: str
    label: str
    frame: tuple[float, float, float, float]
    seems: str = ""         # its colour, and whether it is ticked
    among: Any = None       # the `shape` of the screen it was shown on

    @property
    def middle(self) -> tuple[float, float]:
        x, y, w, h = self.frame
        return x + w / 2, y + h / 2


def near(a: Any, b: Any, by: float) -> bool:
    return all(abs(p - q) <= by for p, q in zip(a, b))


def shape(world: dict[str, Any]) -> tuple[Any, ...]:
    """Which controls there are and where, whatever their state: a list that has scrolled or lost a row is another list."""
    return ((world.get("frontmost") or {}).get("name"), frozenset(
        (el.get("role"), str(el.get("label") or ""), *(round(v / 4) for v in el["frame"])) for el in world.get("tree", []) or []
        if len(el.get("frame") or []) == 4 and min(el["frame"][2:]) >= LEAST_SIDE))


def taggable(world: dict[str, Any], g: Any) -> list[dict[str, Any]]:
    """The controls worth a number: small ones, fields, and any without a name. A long named link has its words."""
    out: list[dict[str, Any]] = []
    for el in world.get("tree", []) or []:
        f = el.get("frame") or []
        if len(f) != 4 or not el.get("enabled", True) or min(f[2], f[3]) < LEAST_SIDE:
            continue
        x, y = f[0] + f[2] / 2, f[1] + f[3] / 2
        if not g.contains(x, y):            # the daemon lists only what shows; a menu or a popover may hang outside the window
            continue
        if max(f[2], f[3]) > TAGGED_SIDE and str(el.get("label") or "").strip() and el.get("role") not in FIELDS:
            continue
        if any(near(f, o["frame"], 4.0) for o in out):         # a link around a button: one thing to click
            continue
        out.append(el)
        if len(out) >= MOST:
            break
    return out


class Marks:
    """The numbers shown in this request, and which control each is beside."""
    def __init__(self, rng: random.Random | None = None) -> None:
        self.live: dict[int, Mark] = {}
        self.shown: list[int] = []          # those on the latest picture
        self.used: deque[int] = deque()     # every number out of play, the one used longest ago first
        self.rng = rng or random.Random()
        self.press: tuple[str, int] = ("left", 1)       # the button and clicks click_control was asked for

    def clear(self) -> None:
        """Another request: no number shown before is good any more, nor given to anything soon."""
        self.used.extend(self.live)
        self.live, self.shown, self.press = {}, [], ("left", 1)

    def _number(self) -> int:
        free = [n for n in range(FIRST, LAST + 1) if n not in self.live and n not in self.used]
        if free:
            return self.rng.choice(free)
        if self.used:
            return self.used.popleft()
        old = next(n for n in self.live if n not in self.shown)     # a third picture in one request: the first one's go
        del self.live[old]
        return old

    def assign(self, controls: list[dict[str, Any]], among: Any = None) -> list[Mark]:
        self.shown, out = [], []
        for el in controls:
            m = Mark(self._number(), str(el.get("role") or ""), str(el.get("label") or ""), tuple(float(v) for v in el["frame"]),
                     among=among)
            if m.role in ("AXCheckBox", "AXSwitch", "AXRadioButton") and str(el.get("value")) == "1":
                m.seems = "on"
            self.live[m.n] = m
            self.shown.append(m.n)
            out.append(m)
        return out

    def listing(self) -> str:
        """The same controls in words, row by row from the top and left to right in each: "Row 1: 12 “Search”, 55 button". The
        model reads this exactly, where in the picture it takes 56 for 86 or the icon beside the one it means."""
        rows: list[list[Mark]] = []
        for m in sorted((self.live[n] for n in self.shown), key=lambda m: m.middle[1]):
            if rows and abs(rows[-1][0].middle[1] - m.middle[1]) <= ROW:
                rows[-1].append(m)
            else:
                rows.append([m])

        def say(m: Mark) -> str:
            name = f"“{' '.join(m.label.split())[:NAME]}”" if m.label.strip() else KINDS.get(m.role, "button")
            return f"{m.n} {name}" + (f" {m.seems}" if m.seems else "")
        return ". ".join(f"Row {i}: " + ", ".join(say(m) for m in sorted(row, key=lambda m: m.middle[0])) for i, row in enumerate(rows, 1))

    def draw(self, jpeg: bytes, g: Any, world: dict[str, Any], quality: int = 78) -> bytes:
        """The picture with a number beside each control. Anything wrong with it and the picture goes as it was."""
        from PIL import Image, ImageDraw
        im = Image.open(io.BytesIO(jpeg)).convert("RGB")
        if not g or not g.width or not g.height:
            return jpeg
        marks = self.assign(taggable(world, g), shape(world))
        if not marks:
            return jpeg
        sx, sy = im.width / g.width, im.height / g.height
        d, font = ImageDraw.Draw(im), _font()
        boxes = [((m.frame[0] - g.x) * sx, (m.frame[1] - g.y) * sy, (m.frame[0] + m.frame[2] - g.x) * sx,
                  (m.frame[1] + m.frame[3] - g.y) * sy) for m in marks]
        for m, b in zip(marks, boxes):              # before anything is drawn on it
            m.seems = " ".join(filter(None, (colour(im.crop(tuple(round(v) for v in b))), m.seems)))
        taken: list[tuple[float, float, float, float]] = []
        for m, b in zip(marks, boxes):
            text = str(m.n)
            w, h = d.textlength(text, font=font) + 4, FONT_PX + 1
            spot = _place(b, w, h, [o for o in boxes if o is not b] + taken, im.width, im.height)
            taken.append(spot)
            d.rectangle(b, outline="#ffd400")
            d.rectangle(spot, fill="#ffd400")
            d.text((spot[0] + 2, spot[1] + h / 2), text, fill="black", font=font, anchor="lm")
        out = io.BytesIO()
        im.save(out, "JPEG", quality=quality)
        return out.getvalue()


HUES = ((15, "red"), (42, "orange"), (68, "yellow"), (165, "green"), (195, "teal"), (258, "blue"), (290, "purple"), (335, "pink"), (361, "red"))


def colour(im: Any) -> str:
    """The colour a control is, when most of what is drawn in it has one; nothing for a grey or a mixed one. With the names in the
    list the model goes by the list: asked for "the blue button" it took one that had been blue before (24 Dec 2026)."""
    if min(im.size) < 2:
        return ""
    small = np.asarray(im.convert("HSV").resize((16, 16))).reshape(-1, 3).tolist()
    counts: dict[str, int] = {}
    for h, s, v in small:
        if s > 90 and v > 60:
            name = next(n for top, n in HUES if h * 360 / 255 < top)
            counts[name] = counts.get(name, 0) + 1
    best = max(counts, key=lambda k: counts[k], default="")
    return best if best and counts[best] >= 0.35 * 256 and counts[best] >= 0.7 * sum(counts.values()) else ""


def _font() -> Any:
    from PIL import ImageFont
    global _FONT
    if _FONT is None:
        try:
            _FONT = ImageFont.truetype(FONT, FONT_PX, index=1)      # bold
        except OSError:
            _FONT = ImageFont.load_default(FONT_PX)
    return _FONT


_FONT: Any = None


def _place(b: tuple[float, ...], w: float, h: float, others: list[tuple[float, ...]], width: int, height: int) -> tuple[float, float, float, float]:
    """Where the tag goes: touching its control and on no other one, or else over the control's own corner."""
    x0, y0, x1, y1 = b
    mid = (x0 + x1) / 2 - w / 2
    for x, y in ((mid, y0 - h - 1), (mid, y1 + 1), (x0 - w - 1, y0), (x1 + 1, y0)):
        s = (x, y, x + w, y + h)
        if x >= 0 and y >= 0 and s[2] <= width and s[3] <= height and not any(
                s[0] < o[2] and o[0] < s[2] and s[1] < o[3] and o[1] < s[3] for o in others):
            return s
    x, y = min(max(0.0, x0), width - w), min(max(0.0, y0), height - h)
    return x, y, x + w, y + h
