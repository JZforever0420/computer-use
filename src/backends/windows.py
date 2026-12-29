"""Windows backend: UI Automation tree first, pyautogui coordinate fallback.

Uses the ``uiautomation`` package (thin wrapper over IUIAutomation).
Element ids are rebuilt on every snapshot; the id -> Control map is kept
in memory so execution can act on the exact control the model picked.
"""

from __future__ import annotations

from pathlib import Path

import pyautogui

from ..execution import ExecutionBackend
from ..models import Element
from ..perception import PerceptionBackend

# Control types worth showing to the model; containers are kept for context.
_INTERACTIVE = {
    "ButtonControl", "EditControl", "TextControl", "ListItemControl",
    "MenuItemControl", "CheckBoxControl", "ComboBoxControl", "TabItemControl",
    "HyperlinkControl", "DocumentControl", "SliderControl", "SpinnerControl",
    "TreeItemControl", "DataItemControl", "RadioButtonControl", "SplitButtonControl",
}
_CONTAINERS = {"PaneControl", "WindowControl", "GroupControl", "ToolBarControl",
               "MenuControl", "TabControl", "ListControl", "TreeControl",
               "CustomControl", "TitleBarControl", "StatusBarControl"}


class WindowsBackend(PerceptionBackend, ExecutionBackend):
    def __init__(self) -> None:
        import uiautomation as auto  # Windows-only; import lazily

        self._auto = auto
        self._controls: dict[str, object] = {}  # element id -> uiautomation Control
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.05

    # ---- perception -------------------------------------------------

    def snapshot(self, *, max_depth: int = 12, max_elements: int = 400) -> list[Element]:
        auto = self._auto
        self._controls = {}
        elements: list[Element] = []
        seen: set[int] = set()  # id(control) already visited

        def walk(control, depth: int, parent_id: str | None) -> None:
            if len(elements) >= max_elements or depth > max_depth:
                return
            if id(control) in seen:
                return
            seen.add(id(control))
            try:
                if control.IsOffscreen:
                    return
                ctype = control.ControlTypeName
                name = (control.Name or "").strip()
                if name == "computer-use-overlay":
                    return  # our own indicator layer; never perceive it
                keep = ctype in _INTERACTIVE or (ctype in _CONTAINERS and name)
                if keep:
                    rect = control.BoundingRectangle
                    el = Element(
                        id=f"e{len(elements) + 1}",
                        role=ctype,
                        name=name,
                        value=str(getattr(control, "Value", "") or ""),
                        bounds=(int(rect.left), int(rect.top),
                                int(rect.right - rect.left), int(rect.bottom - rect.top)),
                        enabled=bool(control.IsEnabled),
                        focused=bool(getattr(control, "HasKeyboardFocus", False)),
                        depth=depth,
                        parent_id=parent_id,
                        actions=(["invoke"] if ctype in _INTERACTIVE else [])
                        + (["set_value"] if ctype == "EditControl" else []),
                    )
                    elements.append(el)
                    self._controls[el.id] = control
                    parent_id = el.id
                for child in control.GetChildren():
                    walk(child, depth + 1, parent_id)
            except Exception:
                return  # a dead control must not kill the whole snapshot

        # Foreground window first: it is what the task almost always targets.
        # Only fill the remaining budget with desktop-level chrome (taskbar).
        try:
            walk(auto.GetForegroundControl(), 0, None)
        except Exception:
            pass
        if len(elements) < max_elements // 2:
            walk(auto.GetRootControl(), 0, None)
        return elements

    def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        pyautogui.screenshot(str(path))
        return path

    # ---- execution --------------------------------------------------

    def _control(self, element_id: str):
        try:
            return self._controls[element_id]
        except KeyError:
            raise KeyError(f"unknown element id {element_id!r}; take a fresh snapshot") from None

    def invoke(self, element_id: str) -> None:
        self._control(element_id).Click()

    def set_value(self, element_id: str, text: str) -> None:
        control = self._control(element_id)
        try:
            control.SetValue(text)
        except Exception:
            # Fallback: focus the control, then type.
            control.Click()
            pyautogui.hotkey("ctrl", "a")
            pyautogui.typewrite(text, interval=0.01)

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
