"""Execution: act on tree elements first, coordinates as fallback.

Element actions (press / set_value) go through the native accessibility
APIs and do not need pixel coordinates. Coordinate actions use pyautogui
and are only a fallback for targets missing from the tree.
"""

from __future__ import annotations

import abc


def tab_focus(backend, keys):
    """Snapshot only a standalone Tab or Shift+Tab, never the focused value."""
    if not hasattr(backend, "focus_token") or not keys:
        return None
    if {k.lower() for k in keys} not in ({"tab"}, {"shift", "tab"}):
        return None
    try:
        return backend.focus_token()
    except (OSError, RuntimeError, LookupError, AttributeError, ValueError):
        return None


def tab_feedback(backend, before, wait) -> str:
    if before is None:
        return ""
    try:
        wait(0.08)
        after = backend.focus_token()
    except InterruptedError:
        return " STOPPED after dispatch. Wait for user instruction."
    except (OSError, RuntimeError, LookupError, AttributeError, ValueError):
        after = None
    if after is None:
        return " Focus change unverified. Inspect before typing."
    if before == after:
        return (
            " Keyboard focus unchanged after Tab. Check for a popup or another field before typing."
        )
    return " Keyboard focus changed. Verify the destination before typing."


class TargetUnavailable(RuntimeError):
    """The requested target action has not been dispatched. The model may reconsider."""


class PointerRequired(RuntimeError):
    """A control has no native invoke pattern. Verify a pointer click instead."""


class ExecutionBackend(abc.ABC):
    """Performs actions. Implementations are platform-specific."""

    @abc.abstractmethod
    def invoke(self, element_id: str) -> None:
        """Press / activate a tree element (AXPress / UIA Invoke)."""

    @abc.abstractmethod
    def set_value(self, element_id: str, text: str) -> None:
        """Set the value of an editable tree element."""

    @abc.abstractmethod
    def click(self, x: int, y: int) -> None:
        """Coordinate click (visual fallback)."""

    @abc.abstractmethod
    def type_text(self, text: str) -> None:
        """Type text at the current keyboard focus."""

    @abc.abstractmethod
    def press(self, keys: list[str]) -> None:
        """Press a key combination, e.g. ["ctrl", "l"] or ["enter"].

        Always pass a list, never a bare string: iterating a string yields
        its characters, which would type them as separate keys.
        """

    @abc.abstractmethod
    def scroll(self, x: int, y: int, amount: int) -> None:
        """Scroll at a point; positive amount scrolls down."""
