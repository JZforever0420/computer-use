"""Visual indicator overlay: make every agent action obvious at a glance.

A borderless, click-through, always-on-top transparent layer that draws
the target highlight box, click ripples, and a status banner. It runs in
its own worker (Win32 layered windows on Windows, NSWindow on macOS) and receives
draw commands through a queue, so the agent loop never blocks on the UI.

The overlay window is titled ``computer-use-overlay`` and is filtered
out of accessibility snapshots so it never pollutes perception.
"""

from __future__ import annotations

import abc
import queue
import sys
import threading

OVERLAY_TITLE = "computer-use-overlay"


class Overlay(abc.ABC):
    """Draws transient indicators. All methods are thread-safe."""

    @abc.abstractmethod
    def start(self) -> None: ...

    @abc.abstractmethod
    def stop(self) -> None: ...

    @abc.abstractmethod
    def highlight(self, bounds: tuple[int, int, int, int], label: str = "") -> None:
        """Draw a highlight box around (x, y, w, h) for ~1.2s."""

    @abc.abstractmethod
    def ripple(self, x: int, y: int) -> None:
        """Draw an expanding click ripple at (x, y)."""

    @abc.abstractmethod
    def banner(self, text: str) -> None:
        """Show a status banner at the top of the screen."""

    @abc.abstractmethod
    def cursor(self, x: int, y: int) -> None:
        """Animate a spotlight to the target without moving the real mouse."""

    def dismiss(self, delay: float = 0.0) -> None:
        """Fade out after a brief hold. A new status cancels the fade."""


def create_overlay(hotkey: str = "esc") -> Overlay:
    label = "+".join(key.strip().capitalize() for key in hotkey.split("+"))
    if sys.platform == "win32":
        from .overlay_windows import WindowsOverlay

        return WindowsOverlay(label)
    if sys.platform == "darwin":
        from .overlay_macos import MacOSOverlay

        return MacOSOverlay(label)
    raise RuntimeError(f"overlay unsupported on {sys.platform}")


class _QueueOverlay(Overlay):
    """The GUI worker owns all native windows and receives timed commands."""

    def __init__(self, hotkey: str = "Esc") -> None:
        self.hotkey = hotkey
        self._queue: queue.Queue[tuple] = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._queue.put(("quit",))
        if self._thread:
            self._thread.join(timeout=2.0)

    def highlight(self, bounds, label=""):
        self._queue.put(("highlight", bounds, label))

    def ripple(self, x, y):
        self._queue.put(("ripple", x, y))

    def banner(self, text):
        self._queue.put(("banner", text))

    def cursor(self, x, y):
        self._queue.put(("cursor", x, y))

    def dismiss(self, delay=0.0):
        self._queue.put(("dismiss", delay))

    @abc.abstractmethod
    def _run(self) -> None: ...
