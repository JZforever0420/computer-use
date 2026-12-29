"""Arrange two real application windows on one monitor, with one local undo record.

SetWindowPos works in physical screen space. WINDOWPLACEMENT uses workspace
coordinates instead, so its saved normal rectangle must round-trip unchanged.
"""

from __future__ import annotations

import ctypes
import threading
import time
from dataclasses import dataclass

Rect = tuple[int, int, int, int]  # left, top, right, bottom


class _Gone(RuntimeError):
    """The original window was closed, so an undo cannot safely target it."""


@dataclass(frozen=True)
class _Window:
    hwnd: int
    identity: tuple[int, int, str]
    monitor: int
    work: Rect
    dpi: int
    outer: Rect
    frame: Rect
    placement: tuple
    normal: bool


class _Win32:
    def __init__(self):
        import win32api
        import win32con
        import win32gui
        import win32process

        from .win_dpi import enable_per_monitor_dpi

        enable_per_monitor_dpi()
        self.api, self.c, self.gui, self.process = win32api, win32con, win32gui, win32process

    def inspect(self, hwnd):
        from ctypes import wintypes

        from .app_switch import _cloaked

        g, c = self.gui, self.c
        if not g.IsWindow(hwnd):
            raise _Gone("Window closed")
        if (
            not g.IsWindowVisible(hwnd)
            or g.GetAncestor(hwnd, c.GA_ROOT) != hwnd
            or _cloaked(hwnd)
            or g.GetWindowLong(hwnd, c.GWL_EXSTYLE) & c.WS_EX_TOOLWINDOW
            or g.GetClassName(hwnd)
            in {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
        ):
            raise RuntimeError("Window unavailable or not an application window")
        if not g.IsWindowEnabled(hwnd) or ctypes.windll.user32.IsHungAppWindow(
            ctypes.c_void_p(hwnd)
        ):
            raise RuntimeError("Window disabled or unresponsive")
        tid, pid = self.process.GetWindowThreadProcessId(hwnd)
        monitor = self.api.MonitorFromWindow(hwnd, c.MONITOR_DEFAULTTONEAREST)
        work = self.api.GetMonitorInfo(monitor)["Work"]
        dx, dy = ctypes.c_uint(), ctypes.c_uint()
        if (
            ctypes.windll.shcore.GetDpiForMonitor(
                ctypes.c_void_p(int(monitor)), 0, ctypes.byref(dx), ctypes.byref(dy)
            )
            != 0
            or not dx.value
        ):
            raise RuntimeError("Cannot determine display DPI")
        outer = g.GetWindowRect(hwnd)
        frame = outer
        bounds = wintypes.RECT()
        # DWMWA_EXTENDED_FRAME_BOUNDS excludes the invisible resize margins.
        if (
            (
                ctypes.windll.dwmapi.DwmGetWindowAttribute(
                    ctypes.c_void_p(hwnd), 9, ctypes.byref(bounds), ctypes.sizeof(bounds)
                )
                == 0
            )
            and bounds.right > bounds.left
            and bounds.bottom > bounds.top
        ):
            frame = (bounds.left, bounds.top, bounds.right, bounds.bottom)
        placement = g.GetWindowPlacement(hwnd)
        normal = not g.IsIconic(hwnd) and not ctypes.windll.user32.IsZoomed(ctypes.c_void_p(hwnd))
        return _Window(
            hwnd,
            (tid, pid, g.GetClassName(hwnd)),
            int(monitor),
            work,
            dx.value,
            outer,
            frame,
            placement,
            normal,
        )

    def normalize(self, w):
        self.gui.ShowWindow(w.hwnd, self.c.SW_SHOWNOACTIVATE)

    def move(self, w, rect):
        # Lift the two selected windows above ordinary windows without taking
        # keyboard focus or changing their topmost flags.
        l, t, r, b = rect
        self.gui.SetWindowPos(
            w.hwnd,
            self.c.HWND_TOP,
            l,
            t,
            r - l,
            b - t,
            self.c.SWP_NOACTIVATE | self.c.SWP_NOOWNERZORDER,
        )

    def restore(self, w):
        self.gui.SetWindowPlacement(w.hwnd, w.placement)

    def settle(self):
        ctypes.windll.dwmapi.DwmFlush()
        time.sleep(0.08)


def _outer(w, desired):
    return tuple(p + o - f for p, o, f in zip(desired, w.outer, w.frame, strict=True))


def _near(actual, expected):
    return all(abs(a - b) <= 2 for a, b in zip(actual, expected, strict=True))


def _size(rect):
    l, t, r, b = rect
    return [l, t, r - l, b - t]


class WindowLayout:
    """A session's pending window placements. All titles and permissions are caller-owned."""

    def __init__(self, native=None):
        self._native = native
        self._saved = {}
        self._lock = threading.RLock()

    @property
    def handles(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(self._saved)

    def _live(self, saved):
        w = self._native.inspect(saved.hwnd)
        if w.identity != saved.identity:
            raise _Gone("Window identity changed. Refusing to move a replacement window.")
        return w

    def restore(self) -> str:
        with self._lock:
            if not self._saved:
                return "Restored 0 windows. No pending arrangement."
            n = self._native
            issues = []
            restored = 0
            for saved in list(self._saved.values()):
                try:
                    self._live(saved)
                    n.restore(saved)
                    n.settle()
                    w = self._live(saved)
                    if w.placement[1] != saved.placement[1] or not _near(
                        w.placement[4], saved.placement[4]
                    ):
                        raise RuntimeError("Application did not accept its previous placement")
                    if saved.normal and not _near(saved.frame, w.frame):
                        raise RuntimeError("Original visible frame was not restored")
                except _Gone as exc:
                    # Retaining this placement could move a recycled handle
                    # on a later restore and would block all new layouts.
                    del self._saved[saved.hwnd]
                    issues.append(str(exc))
                    continue
                except Exception as exc:  # noqa: BLE001 - recover the other window independently
                    issues.append(str(exc))
                    continue
                del self._saved[saved.hwnd]
                restored += 1
            if issues:
                raise RuntimeError(
                    f"Restored {restored} windows, {len(self._saved)} pending. {' / '.join(issues)}"
                )
            return f"Restored {restored} windows. Refresh window refs and images."

    def arrange(self, source_hwnd: int, target_hwnd: int) -> str:
        if not source_hwnd or not target_hwnd or source_hwnd == target_hwnd:
            raise ValueError("Choose two distinct application windows.")
        with self._lock:
            if self._saved and self.handles != (source_hwnd, target_hwnd):
                raise RuntimeError("Restore the pending layout before arranging another pair.")
            if self._native is None:
                self._native = _Win32()
            n = self._native
            if self._saved:
                pair = tuple(self._live(w) for w in self._saved.values())
            else:
                pair = n.inspect(source_hwnd), n.inspect(target_hwnd)
            target = pair[1]
            x, y, r, b = target.work
            gap = max(8, round(12 * target.dpi / 96))
            available = r - x - gap
            if available < 2 or y >= b:
                raise ValueError("Target monitor has no usable work area.")
            if not self._saved:
                self._saved = {w.hwnd: w for w in pair}
            try:
                for original in pair:
                    live = self._live(original)
                    if not live.normal:
                        n.normalize(live)
                        n.settle()
                width = available // 2
                for _ in range(3):
                    desired = (x, y, x + width, b), (x + width + gap, y, r, b)
                    before = [self._live(w) for w in pair]
                    if not all(w.normal for w in before):
                        raise RuntimeError("Could not restore minimized or maximized window.")
                    for original, rect in zip(pair, desired, strict=True):
                        w = self._live(original)
                        n.move(w, _outer(w, rect))
                    n.settle()
                    left, right = [self._live(w) for w in pair]
                    if any(
                        (w.monitor, w.work, w.dpi) != (target.monitor, target.work, target.dpi)
                        for w in (left, right)
                    ):
                        raise RuntimeError("Monitor, work area or DPI changed while arranging.")
                    if (
                        left.frame[2] <= right.frame[0]
                        and _near(left.frame, desired[0])
                        and _near(right.frame, desired[1])
                        and left.normal
                        and right.normal
                    ):
                        return (
                            f"Arranged at {target.dpi} DPI. Desktop [x,y,width,height]: "
                            f"source left {_size(left.frame)}, target right {_size(right.frame)}. "
                            "Refresh both views before dragging. Restore is available."
                        )
                    if any(
                        old.dpi != target.dpi or _outer(old, new.frame) != new.outer
                        for old, new in zip(before, (left, right), strict=True)
                    ):
                        # DWM may update frame margins even on the same screen
                        # after restoration or a border style transition.
                        continue
                    # Accommodate one application's enforced minimum width by
                    # taking the excess from its neighbour on the next pass.
                    left_w = _size(left.frame)[2]
                    right_w = _size(right.frame)[2]
                    if left_w > width + 2:
                        width = left_w
                    elif right_w > available - width + 2:
                        width = available - right_w
                    if not 0 < width < available:
                        break
                raise RuntimeError("Windows cannot fit side by side in this work area.")
            except Exception as failure:
                try:
                    recovered = self.restore()
                except RuntimeError as problem:
                    recovered = f"Recovery incomplete: {problem}"
                raise RuntimeError(f"Layout failed: {failure}. {recovered}") from failure
