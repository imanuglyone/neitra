"""Background-matched fill for hidden areas of raster pages and screenshots.

The colour is taken from a thin frame of source pixels just outside the hidden
rectangle, so a redaction on a grey table row, a highlighted line or a dark
theme blends in instead of leaving a white patch. The writer and the verifier
both call this function on the untouched source image *before* any drawing, so
they always agree on the exact pixels.
"""

from __future__ import annotations

from statistics import median

_GAP = 2        # pixels left between the rectangle and the sampled frame
_DEPTH = 3      # thickness of the sampled frame


def background_fill(image, rect: tuple[int, int, int, int]) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Return (fill, ink) for *rect*: the surrounding colour and a readable text colour."""
    left, top, right, bottom = rect
    width, height = image.size
    outer_l, outer_t = max(0, left - _GAP - _DEPTH), max(0, top - _GAP - _DEPTH)
    outer_r, outer_b = min(width, right + _GAP + _DEPTH), min(height, bottom + _GAP + _DEPTH)
    inner_l, inner_t = max(0, left - _GAP), max(0, top - _GAP)
    inner_r, inner_b = min(width, right + _GAP), min(height, bottom + _GAP)
    strips = (
        (outer_l, outer_t, outer_r, inner_t),      # above
        (outer_l, inner_b, outer_r, outer_b),      # below
        (outer_l, inner_t, inner_l, inner_b),      # left
        (inner_r, inner_t, outer_r, inner_b),      # right
    )
    samples: list[tuple[int, int, int]] = []
    for x0, y0, x1, y1 in strips:
        if x1 > x0 and y1 > y0:
            raw = image.crop((x0, y0, x1, y1)).convert("RGB").tobytes()
            samples.extend(zip(raw[0::3], raw[1::3], raw[2::3]))
    if not samples:
        return (255, 255, 255), (0, 0, 0)
    fill = tuple(int(median(pixel[channel] for pixel in samples)) for channel in range(3))
    luminance = 0.299 * fill[0] + 0.587 * fill[1] + 0.114 * fill[2]
    ink = (0, 0, 0) if luminance >= 140 else (255, 255, 255)
    return fill, ink  # type: ignore[return-value]
