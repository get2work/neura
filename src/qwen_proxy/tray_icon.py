"""Neura's menu and launcher artwork. image() needs Pillow, importing this module does not."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image

__all__ = ["image"]

_INK = "#041417"
_COLORS = {
    "running": "#4fcfe0",
    "external": "#91baff",
    "starting": "#ffce69",
    "stopping": "#ff995f",
    "stopped": "#a2afb7",
    "error": "#ff7478",
}


@lru_cache(maxsize=1)
def _artwork() -> Image:
    from PIL import Image

    with Image.open(Path(__file__).with_name("neura-icon.png")) as source:
        return source.convert("RGBA")


def image(state: str | None = "running", size: int = 64) -> Image:
    """Use the bare mark for launchers and a status badge for the tray."""
    from PIL import Image, ImageDraw

    if state is None:
        return _artwork().resize((size, size), Image.Resampling.LANCZOS)

    # Keep the outline a pixel wide even on a 16px tray.
    scale = max(4, (size * 4 + 31) // 32)
    side = 32 * scale
    icon = _artwork().resize((side, side), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(icon)
    badge = (20 * scale, 0, side - 1, 12 * scale - 1)
    color = _COLORS.get(state, _COLORS["running"])
    radius = (2 if state == "stopped" else 6) * scale
    draw.rounded_rectangle(badge, radius, fill=color, outline=_INK, width=2 * scale)
    if state == "error":
        draw.ellipse((24 * scale, 4 * scale, 28 * scale - 1, 8 * scale - 1), fill=_INK)
    return icon.resize((size, size), Image.Resampling.BOX)
