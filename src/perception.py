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


def merge_button_labels(elements: list[Element]) -> list[Element]:
    """Associate captions with their buttons and fold identical nested edit surfaces.

    Some frameworks expose a localized name on the button and its glyph as
    a second text node. Keep the native name untouched for runtime checks.
    """
    by_id = {e.id: e for e in elements}
    retained = []
    for el in elements:
        parent = by_id.get(el.parent_id)
        # Some UIA providers expose a field and its nested edit surface
        # with the same state and rectangle. Keep the actionable parent.
        if (
            parent
            and el.role == parent.role == "EditControl"
            and el.name
            and el.name == parent.name
            and el.enabled == parent.enabled
            and el.value == parent.value
            and el.actions == parent.actions
            and "set_value" in parent.actions
            and min(el.bounds[2:]) > 0
            and el.bounds == parent.bounds
        ):
            if el.focused:
                parent.focused = True
            continue
        if (
            el.role in ("TextControl", "AXStaticText")
            and parent
            and parent.role in ("ButtonControl", "AXButton", "SplitButtonControl")
        ):
            label = " ".join(el.name.split())
            if (
                label
                and len(label) <= 60
                and label != parent.name
                and label not in parent.aliases
                and not any("\ue000" <= c <= "\uf8ff" for c in label)
            ):
                parent.aliases.append(label)
            continue
        retained.append(el)
    return retained


def compact_tree(elements: list[Element], *, positions=False) -> str:
    """Brief MCP output. Retain group structure and positions for duplicates."""
    from collections import Counter

    counts = Counter((el.role, el.name) for el in elements)
    lines = []
    for el in elements:
        role = el.role.removesuffix("Control").removeprefix("AX")
        # Always display one exact selector. Concatenating the accessible
        # name with the visible glyph invents a label no control accepts.
        label = el.name
        if len(el.aliases) == 1 and (el.aliases[0].isdecimal() or not label):
            label = el.aliases[0]
        parts = [el.id, role, label]
        if el.enabled and "set_value" in el.actions:
            parts.append("(set_value)")
        if el.value:
            parts.append(f'value="{el.value}"')
        if not el.enabled:
            parts.append("(disabled)")
        if el.focused:
            parts.append("(focused)")
        if (positions or counts[(el.role, el.name)] > 1) and min(el.bounds[2:]) > 0:
            parts.append(f"@ {el.bounds}")
        lines.append(" " * min(5, el.depth) + " ".join(parts).rstrip())
    return "\n".join(lines)
