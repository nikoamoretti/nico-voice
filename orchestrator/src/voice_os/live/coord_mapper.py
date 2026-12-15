"""Model coordinates (normalised 0..1000, origin top-left of the frame it was shown) -> macOS logical points.

CGEvent clicks use the logical (point) space of the global display arrangement, not Retina pixels, so the mapping needs
only the display's logical origin and size. Backing scale is carried for pixel-space consumers (screenshots, OCR boxes).
"""
from __future__ import annotations

from dataclasses import dataclass

NORM = 1000.0


@dataclass(frozen=True)
class DisplayGeometry:
    x: float          # logical origin (negative for a display left of / above the main one)
    y: float
    width: float      # logical points
    height: float
    scale: float = 2.0   # backingScaleFactor: 1.0 external, 2.0 Retina, 3.0 some iOS-class panels

    @classmethod
    def from_frame_meta(cls, meta: dict) -> "DisplayGeometry":
        d = meta["display"]
        return cls(float(d["x"]), float(d["y"]), float(d["width"]), float(d["height"]), float(d.get("scale", 2.0)))

    def to_points(self, nx: float, ny: float) -> tuple[float, float]:
        nx = min(max(float(nx), 0.0), NORM)
        ny = min(max(float(ny), 0.0), NORM)
        # keep the click strictly inside the display: the last logical point is width-1
        px = self.x + nx / NORM * (self.width - 1)
        py = self.y + ny / NORM * (self.height - 1)
        return round(px, 2), round(py, 2)

    def to_pixels(self, nx: float, ny: float) -> tuple[int, int]:
        px, py = self.to_points(nx, ny)
        return round((px - self.x) * self.scale), round((py - self.y) * self.scale)

    def to_normalised(self, px: float, py: float) -> tuple[float, float]:
        return ((px - self.x) / max(1.0, self.width - 1) * NORM, (py - self.y) / max(1.0, self.height - 1) * NORM)

    def contains(self, px: float, py: float) -> bool:
        return self.x <= px <= self.x + self.width and self.y <= py <= self.y + self.height
