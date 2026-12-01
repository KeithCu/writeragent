# WriterAgent - AI Writing Assistant for LibreOffice
# Copyright (c) 2026 KeithCu (modifications and relicensing)
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-Python colour parsing and manipulation helpers (no UNO dependency).

Used both by host UNO tools and directly by sandboxed user scripts as ``wa.color``.
"""

from __future__ import annotations

import colorsys
import re
from typing import Any

# CSS / X11 names used by chart, shape, and cell color args (flexible spacing/hyphens via normalize below).
_COLOR_NAMES: dict[str, int] = {
    "black": 0x000000,
    "silver": 0xC0C0C0,
    "gray": 0x808080,
    "white": 0xFFFFFF,
    "maroon": 0x800000,
    "red": 0xFF0000,
    "purple": 0x800080,
    "fuchsia": 0xFF00FF,
    "green": 0x008000,
    "lime": 0x00FF00,
    "olive": 0x808000,
    "yellow": 0xFFFF00,
    "navy": 0x000080,
    "blue": 0x0000FF,
    "teal": 0x008080,
    "aqua": 0x00FFFF,
    "cyan": 0x00FFFF,
    "magenta": 0xFF00FF,
    "orange": 0xFFA500,
    "pink": 0xFFC0CB,
    "gold": 0xFFD700,
    "brown": 0xA52A2A,
    "violet": 0xEE82EE,
    "indigo": 0x4B0082,
    "turquoise": 0x40E0D0,
    "lavender": 0xE6E6FA,
    "beige": 0xF5F5DC,
    "salmon": 0xFA8072,
    "olivedrab": 0x6B8E23,
    "darkgreen": 0x006400,
    "darkred": 0x8B0000,
    "darkblue": 0x00008B,
    "lightblue": 0xADD8E6,
    "lightgreen": 0x90EE90,
}

_RGB_RE = re.compile(r"^rgba?\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*[\d.]+\s*)?\)$")
_HEX_RE = re.compile(r"(?:0x|#*)([0-9a-f]{3}|[0-9a-f]{6})")

SCRIPT_HELPERS = ("hsl", "lerp", "ramp", "shade")


def _pack_rgb(r: int, g: int, b: int) -> int | None:
    if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
        return (r << 16) | (g << 8) | b
    return None


def parse_color_to_uno_int(color_val: Any) -> int | None:
    """Convert hex, named, rgb()/rgba(), non-negative int, or RGB tuple/list to a UNO RGB int.

    Returns ``None`` when *color_val* is None, empty, negative, or unparseable.
    Non-negative integers are masked to 24-bit RGB. Negatives are not colours;
    the style tools handle ``-1`` in ``style_color_to_uno``.
    """
    if isinstance(color_val, bool):
        # bool is a subclass of int; never treat True/False as colors.
        return None
    if isinstance(color_val, int):
        return color_val & 0xFFFFFF if color_val >= 0 else None
    if isinstance(color_val, (tuple, list)) and len(color_val) >= 3:
        try:
            r, g, b = int(color_val[0]), int(color_val[1]), int(color_val[2])
        except (TypeError, ValueError):
            return None
        return _pack_rgb(r, g, b)
    if not isinstance(color_val, str):
        return None

    color_str = color_val.strip().lower()
    norm_name = color_str.replace(" ", "").replace("_", "").replace("-", "")
    if norm_name in _COLOR_NAMES:
        return _COLOR_NAMES[norm_name]

    rgb_match = _RGB_RE.match(color_str)
    if rgb_match:
        return _pack_rgb(int(rgb_match.group(1)), int(rgb_match.group(2)), int(rgb_match.group(3)))

    # int(text, 16) alone accepts signs, underscores and spaces, so "-10000" would be a negative color.
    hex_match = _HEX_RE.fullmatch(color_str)
    if hex_match is None:
        return None
    digits = hex_match.group(1)
    return int(digits if len(digits) == 6 else "".join(c * 2 for c in digits), 16)


def _rgb(value: Any) -> tuple[int, int, int]:
    """Parse any supported colour value into an ``(r, g, b)`` tuple in 0..255."""
    uno_int = parse_color_to_uno_int(value)
    if uno_int is None:
        raise ValueError(f"Invalid color: {value!r}")
    return (uno_int >> 16) & 0xFF, (uno_int >> 8) & 0xFF, uno_int & 0xFF


def _hex(r: float, g: float, b: float) -> str:
    """Format RGB channels in 0..255 as ``#RRGGBB``, rounding half up."""
    ri = max(0, min(255, int(r + 0.5)))
    gi = max(0, min(255, int(g + 0.5)))
    bi = max(0, min(255, int(b + 0.5)))
    return f"#{ri:02X}{gi:02X}{bi:02X}"


def lerp(a: Any, b: Any, t: float) -> str:
    """Linearly interpolate between colours *a* and *b* at *t* (clamped to 0..1)."""
    ra, ga, ba = _rgb(a)
    rb, gb, bb = _rgb(b)
    tc = max(0.0, min(1.0, float(t)))
    return _hex(ra + (rb - ra) * tc, ga + (gb - ga) * tc, ba + (bb - ba) * tc)


def ramp(colors: list[Any] | tuple[Any, ...], n: int) -> list[str]:
    """Return *n* evenly spaced ``#RRGGBB`` colours along the path through *colors*."""
    if not colors:
        raise ValueError("colors must not be empty")
    if n < 0:
        raise ValueError(f"n must be non-negative, got {n}")
    if n == 0:
        return []
    parsed = [_rgb(c) for c in colors]
    if n == 1:
        return [_hex(*parsed[0])]
    if len(parsed) == 1:
        return [_hex(*parsed[0])] * n
    last = len(parsed) - 1
    out: list[str] = []
    for idx_step in range(n):
        pos = idx_step * last / (n - 1)
        seg = min(int(pos), last - 1)
        frac = pos - seg
        ra, ga, ba = parsed[seg]
        rb, gb, bb = parsed[seg + 1]
        out.append(_hex(ra + (rb - ra) * frac, ga + (gb - ga) * frac, ba + (bb - ba) * frac))
    return out


def shade(color: Any, amount: float) -> str:
    """Lighten (*amount* > 0) toward white or darken (*amount* < 0) toward black.

    *amount* is clamped to -1..1.
    """
    amt = max(-1.0, min(1.0, float(amount)))
    if amt < 0:
        return lerp(color, 0x000000, -amt)
    return lerp(color, 0xFFFFFF, amt)


def hsl(h: float, s: float, l: float) -> str:  # noqa: E741
    """Convert HSL (*h* in degrees mod 360, *s* and *l* in 0..1) to ``#RRGGBB``."""
    hue = (float(h) % 360.0) / 360.0
    sat = max(0.0, min(1.0, float(s)))
    lit = max(0.0, min(1.0, float(l)))
    r, g, b = colorsys.hls_to_rgb(hue, lit, sat)
    return _hex(r * 255.0, g * 255.0, b * 255.0)
