"""Perception: structured UI-tree first, screenshot as visual fallback.

The tree path reads the native accessibility tree (macOS AX / Windows UIA)
and returns a flat, id-addressable element list. The model reasons over the
rendered text instead of pixels, which is cheaper and more precise than
screenshot grounding. When the tree is empty or the target is not in it,
callers fall back to ``screenshot()`` and a grounding model.
"""

from __future__ import annotations

import abc
from pathlib import Path

from .models import Element, Observation


class PerceptionBackend(abc.ABC):
    """Reads the current UI state. Implementations are platform-specific."""

    @abc.abstractmethod
    def snapshot(self, *, max_depth: int = 12, max_elements: int = 400) -> list[Element]:
        """Return the current accessibility tree as a flat element list.

        Elements get stable ids (``e1``, ``e2`` ...) valid until the next
        snapshot. Off-screen / invisible / purely decorative nodes are
        filtered out by the implementation.
        """

    @abc.abstractmethod
    def screenshot(self, path: Path) -> Path:
        """Capture the full screen to ``path`` (PNG). Visual fallback only."""

    def observe(self, *, max_depth: int = 12, max_elements: int = 400) -> Observation:
        elements = self.snapshot(max_depth=max_depth, max_elements=max_elements)
        if elements:
            return Observation(source="tree", elements=elements)
        return Observation(source="visual", note="accessibility tree empty")


def render_tree(elements: list[Element], *, include_bounds: bool = True) -> str:
    """Render elements as compact indented text for the model.

    One line per element: ``e12 [Button] "Save" @ (120, 340, 80, 28)``.
    Disabled elements are marked; editable elements show their value.
    """
    lines: list[str] = []
    for el in elements:
        indent = "  " * min(el.depth, 6)
        parts = [f"{el.id}", f"[{el.role}]"]
        if el.name:
            parts.append(f'"{el.name}"')
        if el.value and el.role.lower() not in ("button", "axbutton"):
            parts.append(f'value="{el.value[:60]}"')
        if include_bounds and el.bounds != (0, 0, 0, 0):
            parts.append(f"@ {el.bounds}")
        if not el.enabled:
            parts.append("(disabled)")
        if el.focused:
            parts.append("(focused)")
        lines.append(indent + " ".join(parts))
    return "\n".join(lines)
