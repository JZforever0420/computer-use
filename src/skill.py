"""Shared MCP instructions and resolution of observed targets."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Literal

from .models import Action, Element, Observation, Target

SKILL_PATH = Path(__file__).parent / "skills" / "computer-use" / (
    "macos.md" if sys.platform == "darwin" else "SKILL.md"
)
INSTRUCTIONS = SKILL_PATH.read_text(encoding="utf8").split("\n---\n", 1)[1].strip()
Kind = Literal["click", "move", "set_value", "type", "scroll", "key", "wait"]
TARGETED = {"click", "move", "set_value", "scroll"}


def is_ref(value: str) -> bool:
    return re.fullmatch(r"[ev]\d+", value) is not None


def _label(label: str) -> str:
    # Windows labels often end with a keyboard mnemonic and colon.
    label = re.sub(r"\(&?[a-zA-Z]\)\s*[:：]?\s*$", "", label)
    return "".join(label.casefold().split())


def select(obs: Observation, kind: Kind, target: str) -> Element | Target:
    """A ref names an observed object. A literal label must have one exact match."""
    if is_ref(target):
        items = [el for el in obs.elements if el.id == target]
        items.extend(t for t in obs.targets if t.ref == target)
        if not items:
            raise ValueError("Stale or unknown ref. Observe again.")
    else:
        name = _label(target)
        items = [
            el
            for el in obs.elements
            if el.enabled
            and el.actions
            and name
            and any(_label(s) == name for s in (el.name, *el.aliases))
        ]
        if kind == "click" and any(el.role in ("ButtonControl", "AXButton") for el in items):
            items = [el for el in items if el.role not in ("TextControl", "AXStaticText")]
            # Some WinUI menus expose a button and its wrapper as one visual control.
            # Keep nested pairs only if the same named, enabled button covers the menu.
            buttons = [el for el in items if el.role == "ButtonControl"]
            if len(buttons) == 1:
                button = buttons[0]
                items = [
                    el
                    for el in items
                    if not (
                        el.role == "MenuItemControl"
                        and button.parent_id == el.id
                        and el.name == button.name
                        and min(button.bounds[2:]) > 0
                        and all(
                            abs(a - b) <= 2 for a, b in zip(el.bounds, button.bounds, strict=True)
                        )
                    )
                ]
        items.extend(t for t in obs.targets if _label(t.label) == name)
        if kind == "set_value":
            items = [el for el in items if isinstance(el, Element) and "set_value" in el.actions]
        if obs.truncated:
            raise ValueError("Results truncated. Narrow the search or choose a ref.")
    if not items:
        raise ValueError(
            "No exact actionable match. Inspect other visible controls or the surrounding UI."
        )
    if len(items) > 1:
        raise ValueError(
            "Multiple matches. Compare groups, positions or nearby labels and choose a current ref."
        )
    item = items[0]
    if isinstance(item, Element) and not item.enabled:
        raise ValueError("Control disabled. Observe again.")
    return item


def resolve(
    obs: Observation,
    kind: Kind,
    target: str,
    text: str | None,
    keys: list[str] | None,
    amount: int,
    seconds: float,
) -> Action:
    """Translate only observed targets into native IDs or checked screen points."""
    if kind == "type" and target:
        item = select(obs, kind, target)
        if (
            not isinstance(item, Element)
            or not item.focused
            or item.role not in ("EditControl", "DocumentControl", "AXTextField", "AXTextArea")
        ):
            raise ValueError("type requires a currently focused text field or document.")
        return Action(kind="type", text=text, element_id=item.id)
    if kind not in TARGETED:
        if target:
            if kind == "key":
                raise ValueError(
                    "key acts on the current focus. Verify the intended focus first, "
                    "then omit target and pass one chord in keys."
                )
            raise ValueError("For wait, omit target and specify seconds.")
        return Action(kind=kind, text=text, keys=keys, seconds=seconds)
    if not target.strip():
        raise ValueError("Provide target as a ref or an exact visible name.")
    item = select(obs, kind, target)
    if kind == "set_value":
        if not isinstance(item, Element) or "set_value" not in item.actions:
            raise ValueError("Target is not an accessible edit field.")
        return Action(kind=kind, element_id=item.id, text=text)
    if isinstance(item, Element):
        if kind == "click":
            if not item.actions:
                raise ValueError("Target has no control action. Observe the control or use OCR.")
            return Action(kind="invoke_element", element_id=item.id)
        x, y, w, h = item.bounds
        if min(w, h) <= 0:
            raise ValueError("Control has no visible bounds.")
        return Action(kind=kind, element_id=item.id, x=x + w // 2, y=y + h // 2, amount=amount)
    return Action(kind=kind, target=item.label, x=item.center[0], y=item.center[1], amount=amount)
