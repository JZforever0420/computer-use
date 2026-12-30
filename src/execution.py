"""Execution: act on tree elements first, coordinates as fallback.

Element actions (press / set_value) go through the native accessibility
APIs and do not need pixel coordinates. Coordinate actions use pyautogui
and are only a fallback for targets missing from the tree.
"""

from __future__ import annotations

import abc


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
