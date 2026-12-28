"""macOS backend: Accessibility (AX) tree first, pyautogui coordinate fallback.

Reads the system-wide AX tree with pyobjc. Element actions use AXPress /
AXUIElementSetAttributeValue, so no pixel coordinates are needed for
tree-visible targets. Requires Accessibility permission for the host
process (System Settings > Privacy & Security > Accessibility).
"""

from __future__ import annotations

from pathlib import Path

import pyautogui

from ..execution import ExecutionBackend
from ..models import Element
from ..perception import PerceptionBackend

_INTERACTIVE = {
    "AXButton", "AXTextField", "AXTextArea", "AXPopUpButton", "AXCheckBox",
    "AXRadioButton", "AXMenuItem", "AXLink", "AXTab", "AXRow", "AXCell",
    "AXDisclosureTriangle", "AXSlider", "AXIncrementor", "AXColorWell",
}
_CONTAINERS = {"AXGroup", "AXWindow", "AXScrollArea", "AXSplitGroup",
               "AXTabGroup", "AXList", "AXTable", "AXOutline", "AXMenuBar",
               "AXMenu", "AXToolbar", "AXApplication", "AXSystemWide"}
_KAX_ERROR_SUCCESS = 0
_KAX_ERROR_API_DISABLED = -25211  # Accessibility permission not granted


class MacOSBackend(PerceptionBackend, ExecutionBackend):
    def __init__(self) -> None:
        from ApplicationServices import (  # macOS-only; import lazily
            AXUIElementCreateSystemWide,
        )

        self._as = __import__("ApplicationServices")
        self._root = AXUIElementCreateSystemWide()
        self._elements: dict[str, object] = {}  # element id -> AXUIElement
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.05

    # ---- AX helpers -------------------------------------------------

    def _attr(self, element, name: str):
        err, value = self._as.AXUIElementCopyAttributeValue(element, name, None)
        if err == _KAX_ERROR_API_DISABLED:
            raise RuntimeError(
                "Accessibility permission not granted. Enable it for the "
                "host process in System Settings > Privacy & Security > "
                "Accessibility, then retry."
            )
        return value if err == _KAX_ERROR_SUCCESS else None

    def _bounds(self, element) -> tuple[int, int, int, int]:
        pos = self._attr(element, self._as.kAXPositionAttribute)
        size = self._attr(element, self._as.kAXSizeAttribute)
        if pos is None or size is None:
            return (0, 0, 0, 0)
        point = self._as.AXValueGetValue(pos, self._as.kAXValueCGPointType)
        sz = self._as.AXValueGetValue(size, self._as.kAXValueCGSizeType)
        return (int(point.x), int(point.y), int(sz.width), int(sz.height))

    # ---- perception -------------------------------------------------

    def snapshot(self, *, max_depth: int = 12, max_elements: int = 400) -> list[Element]:
        self._elements = {}
        elements: list[Element] = []

        def walk(element, depth: int, parent_id: str | None) -> None:
            if len(elements) >= max_elements or depth > max_depth:
                return
            try:
                role = self._attr(element, self._as.kAXRoleAttribute) or ""
                title = str(self._attr(element, self._as.kAXTitleAttribute) or "")
                value = self._attr(element, self._as.kAXValueAttribute)
                keep = role in _INTERACTIVE or (role in _CONTAINERS and title)
                if keep:
                    el = Element(
                        id=f"e{len(elements) + 1}",
                        role=role,
                        name=title,
                        value=str(value) if value is not None else "",
                        bounds=self._bounds(element),
                        enabled=bool(self._attr(element, self._as.kAXEnabledAttribute) or True),
                        focused=bool(self._attr(element, self._as.kAXFocusedAttribute) or False),
                        depth=depth,
                        parent_id=parent_id,
                        actions=(["press"] if role in _INTERACTIVE else [])
                        + (["set_value"] if role in ("AXTextField", "AXTextArea") else []),
                    )
                    elements.append(el)
                    self._elements[el.id] = element
                    parent_id = el.id
                for child in self._attr(element, self._as.kAXChildrenAttribute) or []:
                    walk(child, depth + 1, parent_id)
            except RuntimeError:
                raise  # permission error must surface, not be swallowed
            except Exception:
                return

        walk(self._root, 0, None)
        return elements

    def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        pyautogui.screenshot(str(path))
        return path

    # ---- execution --------------------------------------------------

    def _element(self, element_id: str):
        try:
            return self._elements[element_id]
        except KeyError:
            raise KeyError(f"unknown element id {element_id!r}; take a fresh snapshot") from None

    def invoke(self, element_id: str) -> None:
        err = self._as.AXUIElementPerformAction(self._element(element_id), "AXPress")
        if err != _KAX_ERROR_SUCCESS:
            raise RuntimeError(f"AXPress failed with error {err}")

    def set_value(self, element_id: str, text: str) -> None:
        err = self._as.AXUIElementSetAttributeValue(
            self._element(element_id), self._as.kAXValueAttribute, text
        )
        if err != _KAX_ERROR_SUCCESS:
            raise RuntimeError(f"AXUIElementSetAttributeValue failed with error {err}")

    def click(self, x: int, y: int) -> None:
        pyautogui.click(x, y)

    def type_text(self, text: str) -> None:
        pyautogui.typewrite(text, interval=0.01)

    def press(self, keys: list[str]) -> None:
        if len(keys) == 1:
            pyautogui.press(keys[0])
        else:
            pyautogui.hotkey(*keys)

    def scroll(self, x: int, y: int, amount: int) -> None:
        pyautogui.moveTo(x, y)
        pyautogui.scroll(amount)
