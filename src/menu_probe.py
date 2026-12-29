"""Recognize an owned native context menu even when it occludes its opener."""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Menu:
    window: object
    point: tuple[int, int]
    identity: tuple
    expires: float

    def current(self, backend):
        if time.monotonic() >= self.expires:
            return False
        result = detect(backend, self.window, self.point)
        return result is not None and result.identity == self.identity


def _menu_root(auto, x, y, process):
    """Walk only a few ancestors under the pointer. Do not collect menu text."""
    control = auto.ControlFromPoint(x, y)
    for _ in range(7):
        if not control or control.ProcessId != process:
            return None
        if control.ControlTypeName == "MenuControl":
            if control.IsOffscreen:
                return None
            rect = control.BoundingRectangle
            runtime = tuple(control.GetRuntimeId() or ())
            if runtime and rect.left <= x < rect.right and rect.top <= y < rect.bottom:
                return runtime, (rect.left, rect.top, rect.right, rect.bottom)
            return None
        control = control.GetParentControl()
    return None


def detect(backend, window, point):
    """Only accept a popup next to the click and in the exact foreground process."""
    import win32gui

    from .app_switch import _describe

    x, y = point
    if win32gui.GetForegroundWindow() != window.hwnd or _describe(window.hwnd) != window:
        return None
    for dx, dy in ((20, 24), (-20, 24), (20, -24), (-20, -24)):
        identity = _menu_root(backend._auto, x + dx, y + dy, window.pid)
        if identity and win32gui.GetForegroundWindow() == window.hwnd:
            return Menu(window, point, identity, time.monotonic() + 90)
    return None


def menu_origin(backend):
    from .app_switch import _describe

    return _describe(backend._foreground())
