"""Local geometric hints for a single slider in a cropped, unmarked frame."""

from __future__ import annotations

import cv2
import numpy as np
from PIL import Image

Point = tuple[int, int]


def _along_axis(component):
    """Measure cross sections. Each must be a thin rail or part of one wider thumb."""
    thickness, length = component.shape
    top = np.argmax(component, axis=0)
    bottom = thickness - 1 - np.argmax(component[::-1], axis=0)
    span = bottom - top + 1
    rail = int(np.median(span))
    if not 1 <= rail <= 0.72 * thickness:
        return None
    # A thumb is a single, connected widening of a continuous centered rail.
    high = np.flatnonzero(span >= (thickness + rail) / 2)
    if not high.size or np.any(np.diff(high) > 1):
        return None
    start, stop = int(high[0]), int(high[-1]) + 1
    mid = (start + stop) // 2
    width = stop - start
    if not 0.22 * thickness <= width <= min(4 * thickness, length * 0.32):
        return None
    # For a round thumb the threshold run is a chord, not the diameter.
    flat = np.mean(span[start:stop] >= thickness - 1) > 0.92
    if not flat:
        if not 0.48 * thickness <= width <= 1.1 * thickness:
            return None
        width = thickness
    low, high = width // 2, length - (width + 1) // 2
    if mid < low - 1 or mid > high + 1:
        return None
    center = thickness // 2
    # Exclude the rounded end caps and the knob. Remaining sections need
    # the same height, axis and two continuous borders, including thin outlines.
    offset = np.arange(length)
    regular = (
        (offset >= rail // 2)
        & (offset < length - rail // 2)
        & (np.abs(offset - mid) > width / 2 + 1)
    )
    if regular.sum() < max(12, length * 0.36):
        return None
    if np.max(np.abs(span[regular] - rail)) > 1:
        return None
    if np.max(np.abs(top + bottom - (thickness - 1))) > max(2, 0.15 * thickness):
        return None
    # Reject text/dividers, arrows and partial controls aligned by chance.
    if np.count_nonzero(component[:, start:stop]) < 0.60 * thickness * (stop - start):
        return None
    return (min(max(mid, low), high), center), (low, center), (high, center)


def detect_track(image: Image.Image) -> tuple[Point, Point, Point] | None:
    """Return thumb center and estimated limits of *center travel*, in image pixels.

    Works with horizontal/vertical rails and high-contrast round or rectangular
    thumbs. A crop needs margin around the rail and a dominant flat background.
    If there is more than one plausible control, return no hint.
    """
    w, h = image.size
    if min(w, h) < 10 or max(w, h) < 42:
        return None
    # Estimate the most common background cheaply. Do not infer rails from
    # natural imagery, textured surfaces or screenshots with high entropy.
    sample = image.resize((min(w, 128), min(h, 128)), Image.Resampling.NEAREST).convert("RGB")
    count, bg = max(sample.getcolors(sample.width * sample.height))
    if count < sample.width * sample.height * 0.25:
        return None
    rgb = np.asarray(image.convert("RGB"))
    mask = cv2.bitwise_not(
        cv2.inRange(rgb, tuple(max(0, v - 9) for v in bg), tuple(min(255, v + 9) for v in bg))
    )
    if cv2.countNonZero(mask) > 0.55 * w * h:
        return None
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    result = None
    for index, rect in enumerate(stats[1:], 1):
        x, y, bw, bh, area = map(int, rect)
        size, length = min(bw, bh), max(bw, bh)
        if size < 8 or length < max(40, 4 * size) or area < length:
            continue
        if x == 0 or y == 0 or x + bw >= w or y + bh >= h:
            continue
        pixels = labels[y : y + bh, x : x + bw] == index
        points = _along_axis(pixels.T if bw < bh else pixels)
        if not points:
            continue
        # Reject a nearby detached extension of the same rail. A broken
        # track could otherwise look like a valid but shorter control.
        ox, oy, ow, oh = stats[1:, :4].T
        if bw < bh:
            ox, oy, ow, oh = oy, ox, oh, ow
        start, top = (y, x) if bw < bh else (x, y)
        gap = np.maximum(start - ox - ow, ox - start - length)
        if np.any(
            (gap >= 0)
            & (gap < 2 * size)
            & (np.abs(2 * (oy - top) + oh - size) <= 3)
            & (ow >= size)
            & (oh < size)
            & (ow > 2 * oh)
        ):
            return None
        if result is not None:
            return None
        result = tuple((x + v, y + u) if bw < bh else (x + u, y + v) for u, v in points)
    return result
