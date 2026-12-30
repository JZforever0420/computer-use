"""macOS backend: Accessibility (AX) tree first, pyautogui coordinate fallback.

Reads the system-wide AX tree with pyobjc. Element actions use AXPress /
AXUIElementSetAttributeValue, so no pixel coordinates are needed for
tree-visible targets. Requires Accessibility permission for the host
process (System Settings > Privacy & Security > Accessibility).
"""

from __future__ import annotations

import itertools
from pathlib import Path

import objc
import pyautogui

from ..execution import ExecutionBackend, TargetUnavailable
from ..models import Element
from ..perception import PerceptionBackend

_INTERACTIVE = {
    "AXButton",
    "AXTextField",
    "AXTextArea",
    "AXPopUpButton",
    "AXCheckBox",
    "AXRadioButton",
    "AXMenuItem",
    "AXLink",
    "AXTab",
    "AXRow",
    "AXCell",
    "AXDisclosureTriangle",
    "AXSlider",
    "AXIncrementor",
    "AXColorWell",
}
_CONTAINERS = {
    "AXGroup",
    "AXWindow",
    "AXScrollArea",
    "AXSplitGroup",
    "AXTabGroup",
    "AXList",
    "AXTable",
    "AXOutline",
    "AXMenuBar",
    "AXMenu",
    "AXToolbar",
    "AXApplication",
    "AXSystemWide",
}
_KAX_ERROR_SUCCESS = 0
_KAX_ERROR_API_DISABLED = -25211  # Accessibility permission not granted


class MacOSBackend(PerceptionBackend, ExecutionBackend):
    def __init__(self) -> None:
        from ApplicationServices import (  # macOS-only; import lazily
            AXUIElementCreateSystemWide,
        )

        self._as = __import__("ApplicationServices")
        self._root = AXUIElementCreateSystemWide()
        self._ids = itertools.count(1)
        self._window = None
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
        ok, point = self._as.AXValueGetValue(pos, self._as.kAXValueCGPointType, None)
        valid, sz = self._as.AXValueGetValue(size, self._as.kAXValueCGSizeType, None)
        if not ok or not valid:
            return (0, 0, 0, 0)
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
                        id=f"e{next(self._ids)}",
                        role=role,
                        name=title,
                        value=str(value) if value is not None else "",
                        bounds=self._bounds(element),
                        enabled=self._attr(element, self._as.kAXEnabledAttribute) != False,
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
            except (objc.error, AttributeError, LookupError, ValueError, TypeError):
                return

        self.remember_window()
        if self._window is not None:
            walk(self._window, 0, None)
        return elements

    def _focused_window(self):
        app = self._attr(self._root, self._as.kAXFocusedApplicationAttribute)
        return self._attr(app, self._as.kAXFocusedWindowAttribute) if app else None

    def window_matches(self, label: str) -> bool:
        window = self._focused_window()
        return bool(
            window
            and label.casefold()
            in str(self._attr(window, self._as.kAXTitleAttribute) or "").casefold()
        )

    def remember_window(self):
        self._window = self._focused_window()

    def check_foreground(self):
        if self._window is not None and self._window != self._focused_window():
            raise RuntimeError("Foreground window changed. Observe again.")

    def capture(self, region=None):
        from PIL import ImageGrab

        window = self._focused_window()
        if window is None:
            raise RuntimeError("No focused window")
        x, y, w, h = self._bounds(window)
        r, b = x + w, y + h
        if region:
            rx, ry, rw, rh = region
            x, y, r, b = max(x, rx), max(y, ry), min(r, rx + rw), min(b, ry + rh)
        if r <= x or b <= y:
            raise ValueError("No visible window area in this region")
        image = ImageGrab.grab(bbox=(x, y, r, b)).convert("RGB")
        # AX and pointer events use points even on Retina displays.
        return image.resize((r - x, b - y)), (x, y)

    def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.capture()[0].save(path)
        return path

    # ---- execution --------------------------------------------------

    def _element(self, element_id: str):
        try:
            return self._elements[element_id]
        except KeyError:
            raise TargetUnavailable(f"Unknown element {element_id!r}. Observe again.") from None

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

    def control_point(self, element_id, point):
        control = self._element(element_id)
        x, y, w, h = self._bounds(control)
        if min(w, h) <= 0:
            raise TargetUnavailable("Control has no clickable bounds")
        if not (x <= point[0] < x + w and y <= point[1] < y + h):
            return (x + w // 2, y + h // 2)
        err, hit = self._as.AXUIElementCopyElementAtPosition(self._root, *point, None)
        for _ in range(10):
            if err or hit is None:
                break
            if hit == control:
                return point
            hit = self._attr(hit, self._as.kAXParentAttribute)
        raise RuntimeError("Control is covered. Observe again.")

    @staticmethod
    def move_to(x: int, y: int):
        pyautogui.moveTo(x, y)

    @staticmethod
    def position():
        return tuple(pyautogui.position())

    @staticmethod
    def click_current(button="left"):
        pyautogui.click(button=button)

    def click(self, x: int, y: int) -> None:
        pyautogui.click(x, y)

    def type_text(self, text: str, element_id: str | None = None) -> None:
        if element_id and not self._attr(self._element(element_id), self._as.kAXFocusedAttribute):
            raise RuntimeError("Target does not have keyboard focus. Observe again.")
        pyautogui.typewrite(text, interval=0.01)

    def press(self, keys: list[str]) -> None:
        if isinstance(keys, str):
            raise TypeError("press expects a list of key names, e.g. ['enter']; got a bare string")
        if len(keys) == 1:
            pyautogui.press(keys[0])
        else:
            pyautogui.hotkey(*keys)

    def scroll(self, x: int, y: int, amount: int) -> None:
        pyautogui.moveTo(x, y)
        pyautogui.scroll(-amount)
