"""Read-only, window-bound OCR. Never fall back to reading the desktop behind a window."""

from __future__ import annotations

import ctypes
import threading

from PIL import Image, ImageStat


def crop_box(region, size):
    if len(region) != 4 or not all(type(n) is int for n in region):
        raise ValueError("Use [x,y,width,height] per thousand")
    x, y, w, h = region
    if min(x, y, w - 1, h - 1) < 0 or x + w > 1000 or y + h > 1000:
        raise ValueError("Relative bounds must stay in 0..1000")
    return (
        x * size[0] // 1000,
        y * size[1] // 1000,
        ((x + w) * size[0] + 999) // 1000,
        ((y + h) * size[1] + 999) // 1000,
    )


def native_frame(hwnd):
    """One frame of a selected HWND from Windows Graphics Capture, including GPU views."""
    from windows_capture import WindowsCapture

    capture = WindowsCapture(window_hwnd=hwnd, cursor_capture=False)
    ready = threading.Event()
    result = []

    @capture.event
    def on_frame_arrived(frame, control):
        try:
            result.append(
                Image.frombytes(
                    "RGB", (frame.width, frame.height), frame.frame_buffer.tobytes(), "raw", "BGRX"
                )
            )
        finally:
            control.stop()
            ready.set()

    @capture.event
    def on_closed():
        ready.set()

    worker = capture.start_free_threaded()
    if not ready.wait(timeout=3):
        worker.stop()
        raise TimeoutError("Window capture timed out")
    worker.wait()
    if not result:
        raise RuntimeError("No frame available for this window")
    return result[0]


def choose_bounds(size, rects):
    # Window borders and shadow margins vary with DPI and maximization.
    for left, top, right, bottom in rects:
        if (right - left, bottom - top) == size:
            return (left, top, right, bottom)
    raise ValueError("Unknown window geometry. Capture discarded.")


def window_image(hwnd):
    from ctypes import wintypes

    import win32gui

    full = win32gui.GetWindowRect(hwnd)
    client = win32gui.GetClientRect(hwnd)
    rects = [
        full,
        (*win32gui.ClientToScreen(hwnd, client[:2]), *win32gui.ClientToScreen(hwnd, client[2:])),
    ]
    outer = wintypes.RECT()
    if (
        ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), 9, ctypes.byref(outer), ctypes.sizeof(outer)
        )
        == 0
    ):
        rects.insert(0, (outer.left, outer.top, outer.right, outer.bottom))
    image = native_frame(hwnd)
    return image, choose_bounds(image.size, rects)


def locate(agent, hwnd, query, region):
    import win32gui

    from .app_switch import _describe, foreground_diagnostic

    if not query.strip() or not agent.view.enabled:
        raise ValueError("Supply an exact label and enable local visual fallback")

    def identity():
        return _describe(hwnd), win32gui.GetWindowRect(hwnd)

    original = identity()
    agent.backend.check_access("read", hwnd)
    if win32gui.IsIconic(hwnd):
        return "UNAVAILABLE: minimized. Switch to the window first."
    try:
        img, (x, y, _r, _b) = window_image(hwnd)
    except (ValueError, RuntimeError, OSError) as exc:
        return f"UNAVAILABLE: {exc}. No desktop fallback."
    box = crop_box(region or [0, 0, 1000, 1000], img.size)
    img = img.crop(box)
    if max(ImageStat.Stat(img).stddev) < 1:
        return "UNAVAILABLE: blank window capture. Switch to the window first."
    hits = agent.view.ocr.search(img, (x + box[0], y + box[1]), "".join(query.casefold().split()))
    if original != identity():
        raise RuntimeError("Window changed. Result discarded.")
    pts = [t["center"] for t in hits if t["text"].strip() == query.strip()]
    return f"{foreground_diagnostic(hwnd)}. Exact matches={len(pts)}, centers={pts[:8]}. Read only; recheck foreground before acting."
