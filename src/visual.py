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


class OcrLocator(VisualLocator):
    """Text-based locating via local OCR (RapidOCR, CPU).

    Best for text targets (button labels, menu items, chat titles) that
    the accessibility tree cannot see. Returns the center of the best
    fuzzy match above ``min_score``.
    """

    def __init__(self, *, min_score: float = 0.5, min_confidence: float = 0.5) -> None:
        self._engine = None
        self._min_score = min_score
        self._min_confidence = min_confidence

    def _get_engine(self):
        if self._engine is None:
            from rapidocr_onnxruntime import RapidOCR

            self._engine = RapidOCR()
        return self._engine

    def locate(self, screenshot: Path, query: str) -> tuple[int, int] | None:
        from rapidfuzz import fuzz

        result, _ = self._get_engine()(str(screenshot))
        best: tuple[float, tuple[int, int]] | None = None
        for box, text, confidence in result or []:
            if confidence < self._min_confidence:
                continue
            score = fuzz.partial_ratio(query.lower(), text.lower())
            if score >= self._min_score * 100:
                xs = [p[0] for p in box]
                ys = [p[1] for p in box]
                center = (int(sum(xs) / len(xs)), int(sum(ys) / len(ys)))
                if best is None or score > best[0]:
                    best = (score, center)
        return best[1] if best else None


class TemplateLocator(VisualLocator):
    """Icon locating via OpenCV template matching.

    ``query`` is a path to a template image (e.g. a captured button icon).
    Returns the center of the best match above ``threshold``.
    """

    def __init__(self, *, threshold: float = 0.85) -> None:
        self._threshold = threshold

    def locate(self, screenshot: Path, query: str) -> tuple[int, int] | None:
        import cv2

        template = cv2.imread(query, cv2.IMREAD_GRAYSCALE)
        image = cv2.imread(str(screenshot), cv2.IMREAD_GRAYSCALE)
        if template is None or image is None:
            return None
        result = cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if max_val < self._threshold:
            return None
        return (max_loc[0] + template.shape[1] // 2,
                max_loc[1] + template.shape[0] // 2)


class VisualLocatorChain(VisualLocator):
    """Try locators cheapest-first; return the first hit."""

    def __init__(self, locators: list[VisualLocator]) -> None:
        self._locators = locators

    def locate(self, screenshot: Path, query: str) -> tuple[int, int] | None:
        for locator in self._locators:
            hit = locator.locate(screenshot, query)
            if hit is not None:
                return hit
        return None


def default_chain() -> VisualLocatorChain:
    """OCR first (text targets dominate), templates for icon-only targets."""
    return VisualLocatorChain([OcrLocator(), TemplateLocator()])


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
