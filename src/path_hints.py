"""Cheap geometry for prominent, isolated strokes in the returned image."""

from __future__ import annotations

import cv2
import numpy as np


def _centerline(mask, vertical):
    if vertical:
        mask = mask.T
    height, width = mask.shape
    # A single-valued stroke has one narrow band in every column.
    lo = mask.argmax(axis=0)
    hi = height - 1 - mask[::-1].argmax(axis=0)
    if (lo > hi).any() or (hi - lo).max() > max(10, height * 0.16):
        return
    y = (lo + hi) // 2
    path = np.column_stack((np.arange(width), y)).astype(np.int32)
    corners = cv2.approxPolyDP(path, max(1.8, min(width, height) * 0.025), False)[:, 0]
    if not 2 <= len(corners) <= 10:
        return
    return corners[:, ::-1] if vertical else corners


def stroke_hint(image) -> str:
    """No OCR or persisted data. Skip filled shapes, ambiguous paths and noisy scenes."""
    if min(image.size) < 60 or image.width * image.height > 3_000_000:
        return ""
    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    # Thin strokes are mixed with the page background during downsampling.
    background = int(np.median(gray[::16, ::16]))
    foreground = (
        gray > max(48, background + 36) if background < 128 else gray < min(210, background - 36)
    )
    mask = foreground.astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if n > 6000:
        return ""
    candidates = []
    for i in range(1, n):
        x, y, w, h, ink = map(int, stats[i])
        if (
            min(w, h) < 28
            or w * h < image.width * image.height * 0.018
            or ink > w * h * 0.16
            or ink < max(w, h)
            or x < 2
            or y < 2
            or x + w >= image.width - 1
            or y + h >= image.height - 1
        ):
            continue
        candidates.append((w * h, i, x, y, w, h))
    for _, i, x, y, w, h in sorted(candidates, reverse=True)[:4]:
        pixels = labels[y : y + h, x : x + w] == i
        points = _centerline(pixels, h > w)
        if points is None:
            continue
        coords = [(x + int(a), y + int(b)) for a, b in points]
        return (
            f"Possible stroke in image pixels: bounds [{x},{y},{w},{h}], "
            f"width/height ~{w / h:.2f}, estimated vertices {coords}. "
            "Check the image. For similar shapes scale both axes equally."
        )
    return ""
