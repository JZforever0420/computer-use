"""Visual fallback layer: pluggable local strategies, no tree required.

Strategy chain (cheapest first), each implementing ``VisualLocator``:

1. Template matching  - OpenCV matchTemplate against known icon/button
                        templates. Best for stable, repeated UI chrome.
2. OCR                - local OCR (e.g. PP-OCR) finds text regions; the
                        model then picks among text candidates instead of
                        reasoning over raw pixels.
3. Shape / pixel analysis - edges, contours, color clustering to segment
                        control-like rectangles when no text exists.
4. Local grounding model - a small VLM (Qwen3-VL, ShowUI, UI-TARS-1.5)
                        run locally, only when the above fail.

``ScreenshotDiffer`` is model-free feedback: compare two screenshots to
tell whether an action changed the screen, so the agent can retry or
re-plan without spending an inference call.
"""

from __future__ import annotations

import abc
from pathlib import Path

import numpy as np
from PIL import Image


class VisualLocator(abc.ABC):
    """Locates a target on a screenshot. Returns (x, y) or None."""

    @abc.abstractmethod
    def locate(self, screenshot: Path, query: str) -> tuple[int, int] | None:
        """Find the center of ``query`` (text or description) in the image."""


class ScreenshotDiffer:
    """Pixel-level change detection between two screenshots."""

    @staticmethod
    def changed_ratio(before: Path, after: Path, *, threshold: int = 24) -> float:
        """Fraction of pixels whose brightness changed by > ``threshold``."""
        a = np.asarray(Image.open(before).convert("L"), dtype=np.int16)
        b = np.asarray(Image.open(after).convert("L"), dtype=np.int16)
        if a.shape != b.shape:
            return 1.0  # resolution changed: definitely a different screen
        return float(np.mean(np.abs(a - b) > threshold))

    @staticmethod
    def changed(before: Path, after: Path, *, min_ratio: float = 0.002) -> bool:
        return ScreenshotDiffer.changed_ratio(before, after) >= min_ratio
