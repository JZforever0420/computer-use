"""Per-pixel-alpha, non-activating Windows overlays in virtual desktop pixels.

Keep a DIB for each small sprite or edge strip. A pulse updates its blend
factor, not the pixels of an entire virtual desktop.
"""

from __future__ import annotations

import ctypes
import math
import queue
import struct
import time

import win32api
import win32con as wc
import win32gui as gui

from .overlay import OVERLAY_TITLE, _QueueOverlay
from .overlay_art import FADE, Layer, Point, Scene
from .win_dpi import enable_per_monitor_dpi

_create_dib = ctypes.windll.gdi32.CreateDIBSection
_create_dib.restype = ctypes.c_void_p
_create_dib.argtypes = (
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_uint,
    ctypes.POINTER(ctypes.c_void_p),
    ctypes.c_void_p,
    ctypes.c_uint,
)


def monitor_at(point: Point):
    handle = win32api.MonitorFromPoint(point, wc.MONITOR_DEFAULTTONEAREST)
    rect = win32api.GetMonitorInfo(handle)["Monitor"]
    x, y = ctypes.c_uint(96), ctypes.c_uint(96)
    ctypes.windll.shcore.GetDpiForMonitor(
        ctypes.c_void_p(int(handle)), 0, ctypes.byref(x), ctypes.byref(y)
    )
    return rect, max(0.75, (x.value or 96) / 96)


class _Surface:
    """Own one never-focused, input-transparent sprite and its backing store."""

    def __init__(self):
        style = (
            wc.WS_EX_LAYERED
            | wc.WS_EX_TRANSPARENT
            | wc.WS_EX_NOACTIVATE
            | wc.WS_EX_TOOLWINDOW
            | wc.WS_EX_TOPMOST
        )
        self.hwnd = gui.CreateWindowEx(
            style, "Static", OVERLAY_TITLE, wc.WS_POPUP, 0, 0, 1, 1, 0, 0, 0, None
        )
        # Best effort. WDA_EXCLUDEFROMCAPTURE keeps the indicator out of captures.
        ctypes.windll.user32.SetWindowDisplayAffinity(ctypes.c_void_p(self.hwnd), 0x11)
        self.dc = gui.CreateCompatibleDC(0)
        self.bits = ctypes.c_void_p()
        self.bitmap = self.original = self.image = self.last = None

    def draw(self, layer: Layer):
        pos = (layer.left, layer.top)
        image = layer.image
        if self.image is image and self.last == (pos, layer.opacity):
            return
        if self.image is None or self.image.size != image.size:
            w, h = image.size
            # Top-down 32-bit BI_RGB DIB, no scanline padding.
            header = struct.pack("<IiiHH6I", 40, w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
            bmp = _create_dib(self.dc, header, 0, ctypes.byref(self.bits), None, 0)
            if not bmp:
                raise ctypes.WinError()
            old = gui.SelectObject(self.dc, bmp)
            if self.bitmap:
                gui.DeleteObject(self.bitmap)
            else:
                self.original = old
            self.bitmap = bmp
        if self.image is not image:
            pixels = image.convert("RGBa").tobytes("raw", "BGRa")  # premultiplied BGRA
            ctypes.memmove(self.bits, pixels, len(pixels))
            self.image = image
        gui.UpdateLayeredWindow(
            self.hwnd,
            0,
            pos,
            image.size,
            self.dc,
            (0, 0),
            0,
            (0, 0, layer.opacity, 1),
            wc.ULW_ALPHA,
        )
        if self.last is None:
            gui.ShowWindow(self.hwnd, wc.SW_SHOWNOACTIVATE)
        self.last = (pos, layer.opacity)

    def close(self):
        gui.DestroyWindow(self.hwnd)
        if self.bitmap:
            gui.SelectObject(self.dc, self.original)
            gui.DeleteObject(self.bitmap)
        gui.DeleteDC(self.dc)


ACTIVITY_TIMEOUT = 300.0


class WindowsScene(Scene):
    """The one halo follows the physical pointer, including during model turns."""

    prominent_edges = True

    def __init__(self, hotkey="Esc"):
        super().__init__(hotkey)
        self.deadline = None

    def update(self, cmd, now, mouse):
        if not self.active(now):
            self.deadline = None
        if cmd[0] == "activity":
            if cmd[2] <= now:
                return
            self.deadline = cmd[2]
            cmd = ("banner", cmd[1])
        elif cmd[0] == "dismiss":
            self.deadline = None
            if not cmd[1]:
                self.focus = None
                self.ripples.clear()
        super().update(cmd, now, mouse)
        if self.deadline is not None:
            self.until = min(self.until, self.deadline)
        self.origin = self.target = None

    def interval(self, now):
        return (
            1 / 60
            if self.ripples or now - self.started < 0.3 or now >= self.until - FADE
            else 1 / 30
        )


class WindowsOverlay(_QueueOverlay):
    def activity(self, label, *, busy=False):
        deadline = math.inf if busy else time.monotonic() + ACTIVITY_TIMEOUT
        self._queue.put(("activity", "正在使用电脑  ·  " + label, deadline))

    def finish(self):
        self.dismiss()

    def _run(self):
        enable_per_monitor_dpi()
        scene = WindowsScene(self.hotkey)
        surfaces: dict[str, _Surface] = {}
        next_frame = 0.0
        try:
            while True:
                now = time.monotonic()
                # No windows, timers or cursor polling between sessions.
                timeout = max(0.0, next_frame - now) if surfaces or scene.active(now) else None
                try:
                    cmd = self._queue.get(timeout=timeout)
                except queue.Empty:
                    cmd = None
                now = time.monotonic()
                gui.PumpWaitingMessages()
                try:
                    mouse = win32api.GetCursorPos()
                except win32api.error:
                    mouse = (0, 0)  # secure desktop
                while cmd:
                    if cmd[0] == "quit":
                        return
                    scene.update(cmd, now, mouse)
                    try:
                        cmd = self._queue.get_nowait()
                    except queue.Empty:
                        break
                monitor, dpi = monitor_at(scene.target or mouse)
                visible = set()
                for layer in scene.layers(now, monitor, dpi, mouse):
                    if layer.name not in surfaces:
                        surfaces[layer.name] = _Surface()
                    surfaces[layer.name].draw(layer)
                    visible.add(layer.name)
                for name in surfaces.keys() - visible:
                    surfaces.pop(name).close()
                next_frame = now + scene.interval(now)
        finally:
            for surface in surfaces.values():
                surface.close()
