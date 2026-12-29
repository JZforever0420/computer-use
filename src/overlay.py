"""Visual indicator overlay: make every agent action obvious at a glance.

A borderless, click-through, always-on-top transparent layer that draws
the target highlight box, click ripples, and a status banner. It runs in
its own thread (tkinter on Windows, NSWindow on macOS) and receives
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
        """Move the persistent indicator cursor to (x, y). Stays visible
        until the next cursor call; makes it obvious the agent is driving."""


def create_overlay() -> Overlay:
    if sys.platform == "win32":
        from .overlay_windows import WindowsOverlay

        return WindowsOverlay()
    if sys.platform == "darwin":
        from .overlay_macos import MacOSOverlay

        return MacOSOverlay()
    raise RuntimeError(f"overlay unsupported on {sys.platform}")


class _QueueOverlay(Overlay):
    """Base: GUI thread polls a command queue every 50ms."""

    def __init__(self) -> None:
        self._queue: queue.Queue[tuple] = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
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

    @abc.abstractmethod
    def _run(self) -> None: ...
