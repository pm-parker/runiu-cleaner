#!/usr/bin/env python3
"""Rasterise the in-app brand mark into fpk/ICON.PNG and fpk/ICON_256.PNG.

The app already has one brand mark: `.brand-mark` in index.html — a rounded
square with the gradient 145deg #3B8BFF -> #2B7AFB -> #165EE0 and a white
"sparkle" glyph (4 rays + 4 diagonals + a centre disc). The icons that shipped
until now were the fnpack create placeholder (a generic circle), i.e. the app
looked like one thing in the store listing and another thing once opened.

This renders THAT mark, from its own numbers, so store icon, sidebar and About
page are the same image. Output is deterministic for a given input (no
anti-aliasing RNG), so the build is reproducible.

No external deps: PIL only.  Usage: scripts/make_icons.py   (writes in place)
"""
from __future__ import annotations

import math
import os

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GRAD = ("#3B8BFF", "#2B7AFB", "#165EE0")     # .brand-mark background, 145deg
STOP = (0.0, 0.55, 1.0)
SUPER = 4                                   # supersample factor for clean edges


def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))
    return r, g, b


def _lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))  # type: ignore[return-value]


def _grad_color(t: float) -> tuple[int, int, int]:
    """Colour at position t (0..1) along the 3-stop gradient."""
    (t0, c0), (t1, c1), (t2, c2) = zip(STOP, map(_hex, GRAD))
    if t <= t1:
        return _lerp(c0, c1, (t - t0) / (t1 - t0))
    return _lerp(c1, c2, (t - t1) / (t2 - t1))


def _background(size: int) -> Image.Image:
    """Rounded square, 145deg gradient. CSS gradients run top-left -> bottom-right
    for 145deg; project every pixel onto that axis to get its position."""
    img = Image.new("RGB", (size, size))
    px = img.load()
    # 145deg in CSS: 0deg points up, angles run clockwise -> direction vector
    ang = math.radians(145.0 - 90.0)
    dx, dy = math.cos(ang), math.sin(ang)
    # project the 4 corners onto the axis; the gradient spans min..max projection
    corners = [(0, 0), (size, 0), (0, size), (size, size)]
    projs = [x * dx + y * dy for x, y in corners]
    lo, hi = min(projs), max(projs)
    px = img.load()
    assert px is not None
    for y in range(size):
        for x in range(size):
            t = ((x + 0.5) * dx + (y + 0.5) * dy - lo) / (hi - lo)
            px[x, y] = _grad_color(max(0.0, min(1.0, t)))
    return img


def _glyph(size: int) -> Image.Image:
    """The white sparkle, drawn from the SVG path's own coordinates (24-unit box):
       M12 2v4  m0 12v4   (vertical rays)
       M4.93 4.93l2.83 2.83  m8.48 8.48 2.83 2.83  m-11.31 0 2.83-2.83  m8.48-8.48 2.83-2.83
       M2 12h4  m12 0h4   (horizontal rays)
       <circle cx=12 cy=12 r=4/>
    Stroke width in the UI is 2 (ic-lg uses stroke-width 2 on a 24 box)."""
    S = size * SUPER
    img = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(img)
    k = S / 24.0
    w = max(1, round(2 * k))                  # stroke-width 2 in the 24-box

    def seg(x1, y1, x2, y2):
        d.line([(x1 * k, y1 * k), (x2 * k, y2 * k)], fill=255, width=w)

    # Axis rays (M12 2v4 m0 12v4 M2 12h4 m12 0h4): radius 6 -> 10.
    seg(12, 2, 12, 6);  seg(12, 18, 12, 22)
    seg(2, 12, 6, 12);  seg(18, 12, 22, 12)
    # Diagonals. The path resumes at ABSOLUTE M4.93 19.07 (lucide `loader`),
    # NOT relative to the previous segment — so all four diagonals are the
    # symmetric radius 6 -> 10 of an 8-ray sparkle:
    #   M4.93 4.93 l2.83 2.83 | m8.48 8.48 2.83 2.83
    #   M4.93 19.07 l2.83 -2.83 | m8.48 -8.48 2.83 -2.83
    seg(4.93, 4.93, 7.76, 7.76)
    seg(16.24, 16.24, 19.07, 19.07)
    seg(4.93, 19.07, 7.76, 16.24)
    seg(16.24, 7.76, 19.07, 4.93)
    # centre disc r=4, filled
    d.ellipse([(12 - 4) * k, (12 - 4) * k, (12 + 4) * k, (12 + 4) * k], fill=255)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def _rounded_mask(size: int, radius_ratio: float = 0.22) -> Image.Image:
    """iOS/fnOS-style squircle-ish rounded square. 0.22 of the side is what the
    fnpack placeholder and every installed app icon on the box use (the OS
    applies its own mask too; shipping it pre-rounded keeps the listing clean)."""
    S = size * SUPER
    m = Image.new("L", (S, S), 0)
    ImageDraw.Draw(m).rounded_rectangle([(0, 0), (S - 1, S - 1)], radius=round(S * radius_ratio), fill=255)
    return m.resize((size, size), Image.Resampling.LANCZOS)


def render(size: int) -> Image.Image:
    bg = _background(size)
    glyph = _glyph(size)
    # glyph occupies the inner ~86% so it doesn't touch the rounded corners
    pad = round(size * 0.07)
    g = glyph.resize((size - 2 * pad, size - 2 * pad), Image.Resampling.LANCZOS)
    out = bg.convert("RGBA")
    white = Image.new("RGBA", g.size, (255, 255, 255, 255))
    out.paste(white, (pad, pad), g)
    # transparent outside the rounded square
    out.putalpha(_rounded_mask(size))
    return out


def main() -> None:
    for name, size in (("ICON.PNG", 256), ("ICON_256.PNG", 256)):
        p = os.path.join(ROOT, "fpk", name)
        render(size).save(p, "PNG", optimize=True)
        print(f"  {os.path.relpath(p, ROOT)}  {size}x{size}  {os.path.getsize(p)} B")


if __name__ == "__main__":
    main()
