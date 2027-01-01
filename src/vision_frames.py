"""Transient desktop images for a vision model, with reversible pixel coordinates.

Only geometry, identity and optional tile digests survive a capture. PNGs are never
written to disk or cached between tool calls.
"""

from __future__ import annotations

import ctypes
import io
import math
import secrets
import sys
import time
from dataclasses import dataclass

from PIL import Image, ImageDraw

Rect = tuple[int, int, int, int]  # x, y, width, height


def _ints(values, size):
    if (
        not isinstance(values, (list, tuple))
        or len(values) != size
        or not all(type(v) is int for v in values)
    ):
        raise ValueError(f"Expected {size} integer coordinates")
    return tuple(values)


def _rect(values) -> Rect:
    x, y, w, h = _ints(values, 4)
    if w < 1 or h < 1:
        raise ValueError("Region width and height must be positive")
    return x, y, w, h


def window_identity(backend):
    """Include geometry. The same handle can move between differently scaled screens."""
    if hasattr(backend, "frame_identity"):
        return backend.frame_identity()
    if hasattr(backend, "_foreground") and sys.platform == "win32":
        import win32api
        import win32con
        import win32gui
        import win32process

        hwnd = backend._foreground()
        if not hwnd or win32gui.IsIconic(hwnd):
            raise RuntimeError("No visible foreground window")
        monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        screen = win32api.GetMonitorInfo(monitor)["Monitor"]
        dpi = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(hwnd))
        return (
            hwnd,
            win32process.GetWindowThreadProcessId(hwnd),
            win32gui.GetWindowRect(hwnd),
            hash(win32gui.GetWindowText(hwnd)),
            dpi,
            screen,
        )
    if hasattr(backend, "_focused_window"):
        window = backend._focused_window()
        if window is None:
            raise RuntimeError("No visible foreground window")
        return window, backend._bounds(window)
    # A custom backend may instead implement only remember_window/check_foreground.
    return getattr(backend, "binding", None)


def check_window(backend, identity):
    """Reject any result assembled across different windows or display geometry."""
    if hasattr(backend, "check_foreground"):
        backend.check_foreground()
    if identity != window_identity(backend):
        raise RuntimeError("Window or geometry changed. Capture a new frame.")


def _display(backend, identity, region):
    """Capture just the monitor containing the foreground window."""
    if hasattr(backend, "capture_display"):
        return backend.capture_display(region)
    from PIL import ImageGrab

    if sys.platform == "win32" and hasattr(backend, "_foreground"):
        left, top, right, bottom = identity[-1]
        options = {"all_screens": True, "include_layered_windows": True}
    elif sys.platform == "darwin" and hasattr(backend, "_focused_window"):
        from AppKit import NSScreen

        screens = NSScreen.screens()
        primary_h = screens[0].frame().size.height
        x, y, w, h = identity[1]
        rects = [s.frame() for s in screens]
        f = next(
            (
                r
                for r in rects
                if r.origin.x <= x + w / 2 < r.origin.x + r.size.width
                and r.origin.y <= primary_h - y - h / 2 < r.origin.y + r.size.height
            ),
            rects[0],
        )
        left, bottom = round(f.origin.x), round(primary_h - f.origin.y)
        right, top = left + round(f.size.width), bottom - round(f.size.height)
        options = {}
    else:
        raise RuntimeError("This backend does not support monitor capture")
    if region:
        x, y, w, h = region
        if x < left or y < top or x + w > right or y + h > bottom:
            raise ValueError("The requested region extends outside the selected display")
        left, top, right, bottom = x, y, x + w, y + h
    image = ImageGrab.grab(bbox=(left, top, right, bottom), **options)
    # macOS pointer coordinates use points rather than Retina backing pixels.
    size = right - left, bottom - top
    if image.size != size:
        image = image.resize(size)
    return image, (left, top)


def _grid(image):
    """Annotate in returned-image space only. No OCR or secondary model is needed."""
    import cv2
    import numpy as np

    rgb = np.asarray(image)
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    mask = cv2.inRange(hsv, (0, 85, 65), (179, 255, 255))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    hints = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if min(w, h) < 12 or max(w, h) > 5 * min(w, h):
            continue
        area = cv2.contourArea(contour)
        if area < 0.35 * w * h or area > image.width * image.height * 0.4:
            continue
        hints.append((area, x, y, w, h, contour))
    hints = sorted(hints, key=lambda c: -c[0])[:12]
    draw = ImageDraw.Draw(image, "RGBA")
    step = max(25, round(max(image.size) / 250) * 25)
    for axis in (0, 1):
        for pos in range(step, image.size[axis], step):
            start = (pos, 0) if not axis else (0, pos)
            end = (pos, image.height) if not axis else (image.width, pos)
            draw.line((start, end), (28, 72, 128, 70))
            draw.text(start, str(pos), fill="white", stroke_width=1, stroke_fill="#243449")
    lines = [f"Grid step {step} px. Numbered hints are estimates in image pixels."]
    for i, (_, x, y, w, h, contour) in enumerate(hints, 1):
        px, py = x + w // 2, y + h // 2
        sx, sy = (px, py) if mask[py, px] else contour[0, 0]
        color = rgb[sy, sx]
        vertices = len(cv2.approxPolyDP(contour, 0.025 * cv2.arcLength(contour, True), True))
        shape = {3: "triangle", 4: "quad"}.get(vertices, "round" if vertices >= 7 else "shape")
        draw.text((x, max(0, y - 10)), str(i), fill="white", stroke_width=2, stroke_fill="#8b2468")
        lines.append(f"{i} {shape} #{bytes(color).hex()} center [{px},{py}] size {w}x{h}")
    return "\n".join(lines)


@dataclass(frozen=True)
class _Frame:
    id: str
    expires: float
    backend: object
    identity: object
    bounds: Rect
    size: tuple[int, int]
    display: bool
    track: tuple | None = None
    tiles: dict | None = None


class VisionFrames:
    def __init__(self, *, ttl=120.0, clock=time.monotonic, fingerprint=None, image_hint=None):
        self._fingerprint = fingerprint
        self._image_hint = image_hint
        self._clock = clock
        self._ttl = ttl
        self._frame: _Frame | None = None

    @property
    def last_id(self) -> str:
        return self._frame.id if self._frame else ""

    @property
    def last_display(self) -> bool:
        return bool(self._frame and self._frame.display)

    def clear(self):
        self._frame = None

    _guard = staticmethod(check_window)

    def capture(
        self, backend, *, region=None, display=False, max_side=1440, grid=False, source_frame="", hints=True
    ) -> tuple[str, bytes]:
        previous = self._current(backend, source_frame) if source_frame else None
        self.clear()
        if type(max_side) is not int or not 1 <= max_side <= 4096:
            raise ValueError("max_side must be between 1 and 4096")
        if region is not None:
            region = _rect(region)
        if hasattr(backend, "remember_window"):
            backend.remember_window()
        identity = window_identity(backend)
        if previous and (identity != previous.identity or display != previous.display):
            raise RuntimeError("Zoom context changed. Capture a new frame.")
        image, origin = (
            _display(backend, identity, region)
            if display
            else getattr(backend, "capture_visual", backend.capture)(region)
        )
        self._guard(backend, identity)
        x, y = _ints(origin, 2)
        w, h = image.size
        if min(w, h) <= 0:
            raise ValueError("Empty frame")
        if region:
            rx, ry, rw, rh = region
            if x < rx or y < ry or x + w > rx + rw or y + h > ry + rh:
                raise ValueError("Captured pixels lie outside the requested region")
        # Optional local integrity check on the original window, before resizing or drawing.
        tiles = self._fingerprint(image) if self._fingerprint else None
        if max(w, h) > max_side:
            factor = max_side / max(w, h)
            size = max(1, round(w * factor)), max(1, round(h * factor))
            image = image.resize(size, Image.Resampling.LANCZOS, reducing_gap=2)
        image = image.convert("RGB")
        token = "f" + secrets.token_hex(4)
        width, height = image.size
        scope = "display" if display else "window"
        text = (
            f"frame={token} {scope} image={width}x{height}. "
            f"Use returned-image pixels with this frame: [0,0] top left to [{width - 1},{height - 1}] bottom right. "
            f"Zoom region [x,y,width,height]. Desktop bounds [{x},{y},{w},{h}]."
        )
        if previous:
            text += " Zoom replaces the previous frame. Use only this image for coordinates."
        if hints and not display:
            from .path_hints import stroke_hint

            if hint := stroke_hint(image):
                text += "\n" + hint
        track = None
        if hints and region and max(image.size) <= 1400:
            from .track_hints import detect_track

            track = detect_track(image)
            if track:
                thumb, low, high = track
                text += f"\nTrack detected. Thumb {thumb}, travel {low} to {high}. Optional drag with track_fraction=0..1 if consistent with the image."
        if self._image_hint is not None:
            # Measure before grid labels and after resizing. Optional hints must
            # never suppress the raw image or change the points the model chose.
            try:
                if hint := self._image_hint(image):
                    text += "\n" + hint
            except Exception:
                pass
        if grid:
            text += "\n" + _grid(image)
        with io.BytesIO() as buf:
            image.save(buf, format="PNG", compress_level=3)
            blob = buf.getvalue()
        self._guard(backend, identity)
        self._frame = _Frame(
            token,
            self._clock() + self._ttl,
            backend,
            identity,
            (x, y, w, h),
            image.size,
            display,
            track,
            tiles,
        )
        return text, blob

    def _current(self, backend, frame):
        state = self._frame
        if state is None or frame != state.id or backend is not state.backend:
            raise RuntimeError("Unknown or replaced frame. Capture again.")
        if self._clock() >= state.expires:
            self.clear()
            raise RuntimeError("Frame expired. Capture again.")
        try:
            self._guard(backend, state.identity)
        except Exception:
            self.clear()
            raise
        return state

    def map_points(self, backend, frame, points) -> list[tuple[int, int]]:
        state = self._current(backend, frame)
        left, top, w, h = state.bounds
        width, height = state.size
        mapped = []
        for point in points:
            x, y = _ints(point, 2)
            if not (0 <= x < width and 0 <= y < height):
                raise ValueError(f"Point {point} outside {width}x{height} frame")
            # Map pixel centers, using each axis's true integer resize ratio.
            mapped.append(
                (left + ((2 * x + 1) * w) // (2 * width), top + ((2 * y + 1) * h) // (2 * height))
            )
        return mapped

    def track_points(self, backend, frame, fraction):
        from .track_hints import detect_track

        state = self._current(backend, frame)
        if not state.track or not 0 <= fraction <= 1:
            raise ValueError(
                "No unique track. No input. Capture a new image and use visible handle and end points."
            )
        capture = (
            _display(backend, state.identity, state.bounds)
            if state.display
            else getattr(backend, "capture_visual", backend.capture)(state.bounds)
        )
        image, origin = capture
        if (*origin, *image.size) != state.bounds:
            raise ValueError("Slider area changed. Zoom again.")
        current = detect_track(
            image.resize(state.size, Image.Resampling.LANCZOS, reducing_gap=2)
            if image.size != state.size
            else image
        )
        if current != state.track:
            raise ValueError("Slider changed. Inspect before dragging.")
        handle, low, high = state.track
        target = tuple(round(a + fraction * (b - a)) for a, b in zip(low, high, strict=True))
        return self.map_points(backend, frame, [handle, target])

    def map_region(self, backend, frame, region) -> list[int]:
        state = self._current(backend, frame)
        left, top, w, h = state.bounds
        width, height = state.size
        x, y, rw, rh = _rect(region)
        if x < 0 or y < 0 or x + rw > width or y + rh > height:
            raise ValueError("Zoom extends outside the frame")
        x0, y0 = x * w // width, y * h // height
        x1, y1 = math.ceil((x + rw) * w / width), math.ceil((y + rh) * h / height)
        return [left + x0, top + y0, x1 - x0, y1 - y0]
