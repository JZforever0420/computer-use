"""Local visual locators. EdgeView selects icons or OCR for live frames.
The file-based locator and screenshot differ APIs also work offline.
"""

from __future__ import annotations

import abc
import hashlib
import sys
from pathlib import Path

import numpy as np
from PIL import Image


class VisualLocator(abc.ABC):
    """Locates a target on a screenshot. Returns (x, y) or None."""

    @abc.abstractmethod
    def locate(self, screenshot: Path, query: str) -> tuple[int, int] | None:
        """Find the center of ``query`` (text or description) in the image."""


class OcrLocator(VisualLocator):
    """Text-based locating via local OCR (Windows OCR or RapidOCR, CPU).

    Best for text targets (button labels, menu items, chat titles) that
    the accessibility tree cannot see. Returns the center of the best
    fuzzy match above ``min_score``. Images are downscaled to
    ``max_width`` on the long edge, then coordinates are scaled back.
    """

    def __init__(
        self,
        *,
        min_score: float = 0.5,
        min_confidence: float = 0.5,
        max_width: int = 1600,
        engine: str = "auto",
    ) -> None:
        self._engine = None
        self.engine = engine
        self.using_native = False
        self._fallback = None
        self._min_score = min_score
        self._min_confidence = min_confidence
        self._max_width = max_width
        self._cache: tuple[tuple, list] | None = None

    def _get_engine(self):
        if self._engine is None:
            if self.engine == "windows" or (self.engine == "auto" and sys.platform == "win32"):
                try:
                    from .windows_ocr import WindowsOCR

                    self._engine = WindowsOCR()
                    self.using_native = True
                    return self._engine
                except (ImportError, RuntimeError, OSError):
                    if self.engine == "windows":
                        raise
            from rapidocr_onnxruntime import RapidOCR

            # Upright desktop text doesn't need an orientation classifier.
            # Avoid enlarging a small region to the default minimum of 736px.
            self._engine = RapidOCR(
                use_cls=False,
                det_limit_type="max",
                det_limit_side_len=self._max_width,
                intra_op_num_threads=4,
                inter_op_num_threads=1,
            )
        return self._engine

    def warmup(self) -> None:
        """Load the model once so the first real call is not slow."""
        self._get_engine()

    def recognize(self, screenshot: Path) -> list[dict]:
        """All recognized texts with centers, in original image coordinates."""
        with Image.open(screenshot) as image:
            return self.read(image)

    def read(self, image: Image.Image, origin: tuple[int, int] = (0, 0)) -> list[dict]:
        """Recognize in memory and translate image centers to desktop coordinates."""
        img = image.convert("RGB") if image.mode != "RGB" else image
        if max(img.size) > self._max_width:
            scale = self._max_width / max(img.size)
            img = img.resize(
                (max(1, round(img.width * scale)), max(1, round(img.height * scale))),
                Image.Resampling.BILINEAR,
            )
        # Cache one model input, independent of filename, position and timestamps.
        key = (img.size, hashlib.blake2s(img.tobytes(), digest_size=16).digest())
        if not self._cache or self._cache[0] != key:
            try:
                result, _ = self._get_engine()(img)
            except (RuntimeError, OSError, ImportError):
                if self.engine != "auto" or not self.using_native:
                    raise
                self._engine = None
                self.using_native = False
                self.engine = "rapidocr"
                result, _ = self._get_engine()(img)
            hits = []
            for box, text, confidence in result or []:
                if confidence is None or float(confidence) >= self._min_confidence:
                    x, y = np.mean(box, axis=0)
                    hits.append((text, None if confidence is None else float(confidence), x, y))
            self._cache = (key, hits)
        return [
            {
                "text": text,
                "confidence": confidence,
                "center": (
                    origin[0] + int(x * image.width / img.width),
                    origin[1] + int(y * image.height / img.height),
                ),
            }
            for text, confidence, x, y in self._cache[1]
        ]

    def search(self, image: Image.Image, origin: tuple[int, int], needle: str):
        """Retry a missing label with the bundled OCR, never run both on a hit."""

        def matching(hits):
            return [h for h in hits if needle in "".join(h["text"].casefold().split())]

        hits = matching(self.read(image, origin))
        if not hits and self.engine == "auto" and self.using_native:
            if self._fallback is None:
                self._fallback = OcrLocator(
                    engine="rapidocr",
                    max_width=self._max_width,
                    min_confidence=self._min_confidence,
                )
            hits = matching(self._fallback.read(image, origin))
        return hits

    def locate(self, screenshot: Path, query: str) -> tuple[int, int] | None:
        from rapidfuzz import fuzz

        best: tuple[float, tuple[int, int]] | None = None
        for item in self.recognize(screenshot):
            score = fuzz.partial_ratio(query.lower(), item["text"].lower())
            if score >= self._min_score * 100 and (best is None or score > best[0]):
                best = (score, item["center"])
        return best[1] if best else None


class TemplateLocator(VisualLocator):
    """Icon locating via OpenCV template matching.

    ``query`` is a path to a template image (e.g. a captured button icon).
    Returns the center of the best match above ``threshold``.
    """

    def __init__(self, *, threshold: float = 0.85) -> None:
        self._threshold = threshold

    def locate(self, screenshot: Path, query: str) -> tuple[int, int] | None:
        with Image.open(screenshot) as image:
            return self.find(image, Path(query))

    def find(self, image: Image.Image, path: Path) -> tuple[int, int] | None:
        import cv2

        with Image.open(path) as icon:
            template = np.asarray(icon.convert("L"))
        scene = np.asarray(image.convert("L"))
        h, w = template.shape
        if w > image.width or h > image.height or template.std() < 1:
            return None  # constant templates have undefined normalized correlation
        result = cv2.matchTemplate(scene, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if max_val < self._threshold:
            return None
        x, y = max_loc
        result[max(0, y - h // 2) : y + h // 2 + 1, max(0, x - w // 2) : x + w // 2 + 1] = -1
        if result.max() >= self._threshold:
            return None  # repeated icon, request a smaller region
        return x + w // 2, y + h // 2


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
