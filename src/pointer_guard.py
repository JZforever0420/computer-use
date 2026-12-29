"""Local checks between a completed hover and the next pointer action.

The short-lived signature contains no full-screen or window image. No input is
sent here. Caller owns gesture lifetime, policy and the physical click itself.
"""

from __future__ import annotations

import threading
from copy import deepcopy
from dataclasses import dataclass, field

import numpy as np

Point = tuple[int, int]


@dataclass(frozen=True, repr=False)
class _Patch:
    offset: Point
    rgb: np.ndarray = field(compare=False)


@dataclass(frozen=True, repr=False)
class _State:
    backend: object
    point: Point
    identity: object
    patch: _Patch | None


def _identity(backend, point):
    if hasattr(backend, "check_foreground"):
        backend.check_foreground()
    if hasattr(backend, "check_points"):
        backend.check_points([point], "")
    if hasattr(backend, "pointer_identity"):
        # Native backends return immutable window, hit-test and focus keys.
        detail = backend.pointer_identity(point)
        if detail is None:
            raise RuntimeError("Pointer target unavailable. Observe again.")
        return deepcopy(detail)
    if hasattr(backend, "frame_identity"):
        return deepcopy(backend.frame_identity())
    if hasattr(backend, "_foreground"):
        return backend._foreground()
    if hasattr(backend, "_focused_window"):
        window = backend._focused_window()
        return window, backend._bounds(window) if window is not None else None
    return getattr(backend, "binding", None)


pointer_identity = _identity


def _patch(backend, point):
    if not hasattr(backend, "capture"):
        return None
    x, y = point
    image, (left, top) = backend.capture((x - 48, y - 28, 97, 57))
    if image is None:
        return None
    px, py = x - left, y - top
    if not (0 <= px < image.width and 0 <= py < image.height):
        raise RuntimeError("Pointer outside the captured control. Observe again.")
    # Bound memory even for adapters that return more than the requested crop.
    x0, y0 = max(0, px - 48), max(0, py - 28)
    crop = image.crop((x0, y0, min(px + 49, image.width), min(py + 29, image.height)))
    rgb = np.asarray(crop.convert("RGB"), dtype=np.uint8)
    return _Patch((px - x0, py - y0), rgb)


def _appearance_matches(before, after):
    if before is None or after is None:
        return before is after
    if before.offset != after.offset or before.rgb.shape != after.rgb.shape:
        return False
    # Smooth hover tints and subpixel text antialiasing are common. Compare
    # spatial support of larger changes, particularly at the intended tip.
    delta = np.max(np.abs(before.rgb.astype(np.int16) - after.rgb), axis=2)
    changed = delta > 44
    yy, xx = np.nonzero(changed)
    if not len(xx):
        return True
    # An isolated narrow blinking caret may cross directly under the pointer.
    if np.ptp(xx) <= 2 and 6 <= np.ptp(yy) <= 44:
        return True
    x, y = before.offset
    center = delta[max(0, y - 10) : y + 11, max(0, x - 12) : x + 13]
    if np.count_nonzero(center > 90) >= 16:
        return False
    if (center > 44).mean() > 0.08 or changed.mean() > 0.08:
        return False
    # A caption or icon can change without disturbing the rest of the button.
    return np.count_nonzero(delta > 90) < max(18, delta.size // 70)


def _sample(backend, point, previous=None, *, use_visual=True):
    try:
        if tuple(backend.position()) != point:
            raise RuntimeError("Pointer moved. Observe again before clicking.")
        identity = _identity(backend, point)
        if previous is not None and identity != previous.identity:
            raise RuntimeError("Window, focused control or pointer target changed. Observe again.")
        patch = _patch(backend, point) if use_visual else None
        if previous is not None and not _appearance_matches(previous.patch, patch):
            raise RuntimeError("Pointer target appearance changed. Observe again.")
        if identity != _identity(backend, point):
            raise RuntimeError(
                "Window, focused control or pointer target changed during verification."
            )
        if tuple(backend.position()) != point:
            raise RuntimeError("Pointer moved during verification. Observe again.")
        return _State(backend, point, identity, patch)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("Cannot verify pointer target. Observe again.") from exc


class PointerGuard:
    """Pin a physical landing without relying on the application's next UI snapshot."""

    def __init__(self, *, use_visual=True):
        self._use_visual = use_visual
        self._lock = threading.Lock()
        self._state: _State | None = None
        self._epoch = 0
        self._intervened = False

    def mark_dirty(self):
        """Record user intervention without storing input content or new coordinates."""
        self._intervened = True

    @property
    def point(self) -> Point | None:
        with self._lock:
            return self._state.point if self._state else None

    def clear(self) -> None:
        with self._lock:
            self._state = None
            self._epoch += 1

    def arm(self, backend, point: Point) -> None:
        with self._lock:
            self._state = None
            self._epoch += 1
            self._intervened = False
            epoch = self._epoch
        if (
            not isinstance(point, (tuple, list))
            or len(point) != 2
            or not all(type(c) is int for c in point)
        ):
            raise RuntimeError("Expected a physical pointer position [x,y].")
        state = _sample(backend, tuple(point), use_visual=self._use_visual)
        with self._lock:
            # A concurrent stop must never re-arm an in-flight capture.
            if self._intervened or epoch != self._epoch:
                raise RuntimeError("Pointer verification cancelled.")
            self._state = state

    def check(self, backend) -> None:
        with self._lock:
            state = self._state
        if not state:
            raise RuntimeError("No verified pointer position. Move or observe again.")
        try:
            if self._intervened:
                raise RuntimeError(
                    "Physical input after hover. Inspect the target again. No click."
                )
            if state.backend is not backend:
                raise RuntimeError("Desktop backend changed. Observe again.")
            _sample(backend, state.point, state, use_visual=self._use_visual)
            if self._intervened:
                raise RuntimeError("Physical input during verification. No click.")
        except RuntimeError:
            with self._lock:
                if self._state is state:
                    self._state = None
            raise
        with self._lock:
            if self._state is not state:
                raise RuntimeError("Pointer verification cancelled.")
