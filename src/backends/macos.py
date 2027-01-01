"""macOS Accessibility controls and guarded foreground input in desktop points."""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from ..execution import ExecutionBackend, PointerRequired, TargetUnavailable
from ..models import Element
from ..perception import PerceptionBackend
from .win_text import matches_edit, normalize_lines

_TEXT = {"AXTextField", "AXTextArea"}
_WITH_VALUE = {
    "AXTextField", "AXCheckBox", "AXRadioButton", "AXSlider", "AXIncrementor",
    "AXPopUpButton", "AXTab", "AXColorWell",
}
_INTERACTIVE = _TEXT | {
    "AXButton",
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
    "AXStaticText",
    "AXHeading",
    "AXStatusBar",
}
_KEY_ALIASES = {
    "cmd": "command", "meta": "command", "⌘": "command",
    "control": "ctrl", "⌃": "ctrl", "option": "alt", "⌥": "alt", "⇧": "shift",
}
_AX_DENIED = (
    "Accessibility permission not granted. Enable it for the host process in "
    "System Settings > Privacy & Security > Accessibility, then retry."
)


@dataclass(frozen=True, repr=False)
class _AXRef:
    """Keep AX identity for the pointer guard. PyObjC handles cannot be pickled."""

    handle: object

    def __deepcopy__(self, memo):
        return self


class MacOSBackend(PerceptionBackend, ExecutionBackend):
    def __init__(self) -> None:
        import ApplicationServices as services
        import objc

        self._as = services
        self._objc_error = objc.error
        self._root = services.AXUIElementCreateSystemWide()
        self._ids = itertools.count(1)
        self._window = None
        self._elements: dict[str, tuple[object, str, str]] = {}
        self.stop_check = None

    @cached_property
    def _gui(self):
        # PyAutoGUI imports OpenCV. Keep startup, permission probes and AX reads lightweight.
        import pyautogui

        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.05
        return pyautogui

    def permissions(self) -> dict[str, bool]:
        """Preflight only. Neither API requests access or reads desktop content."""
        return {
            "accessibility": bool(self._as.AXIsProcessTrusted()),
            "screen_recording": bool(self._as.CGPreflightScreenCaptureAccess()),
        }

    def _check_stop(self):
        if self.stop_check and (reason := self.stop_check()):
            raise InterruptedError(reason)

    # ---- AX helpers -------------------------------------------------

    def _attr(self, element, name: str):
        err, value = self._as.AXUIElementCopyAttributeValue(element, name, None)
        if err == self._as.kAXErrorAPIDisabled:
            raise PermissionError(_AX_DENIED)
        return value if err == 0 else None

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

    def _secure(self, element) -> bool:
        return (
            self._attr(element, self._as.kAXSubroleAttribute) == "AXSecureTextField"
            or bool(self._attr(element, "AXProtectedContent"))
        )

    def _label(self, element, role):
        label = self._attr(element, self._as.kAXTitleAttribute)
        if not label and role in ("AXStaticText", "AXHeading", "AXStatusBar"):
            label = self._attr(element, self._as.kAXValueAttribute)
        if not label:
            label = self._attr(element, self._as.kAXDescriptionAttribute)
        if not label and role in _TEXT:
            label = self._attr(element, self._as.kAXPlaceholderValueAttribute)
        return str(label or "").strip()

    def _writable(self, element, name):
        err, writable = self._as.AXUIElementIsAttributeSettable(element, name, None)
        return not err and bool(writable)

    def _enabled(self, element):
        flag = self._attr(element, self._as.kAXEnabledAttribute)
        return flag is None or bool(flag)

    def _describe(self, element, role, title, depth, parent_id):
        actions = ["press"] if role in _INTERACTIVE else []
        if role in _TEXT and self._writable(element, self._as.kAXValueAttribute):
            actions.append("set_value")
        # Keep the state of toggles and short fields, never entire documents.
        value = self._attr(element, self._as.kAXValueAttribute) if role in _WITH_VALUE else None
        return Element(
            id=f"e{next(self._ids)}",
            role=role,
            name=title,
            value=str(value)[:160] if isinstance(value, (str, int, float)) else "",
            bounds=self._bounds(element),
            enabled=self._enabled(element),
            focused=bool(self._attr(element, self._as.kAXFocusedAttribute)),
            depth=depth,
            parent_id=parent_id,
            actions=actions,
        )

    # ---- perception -------------------------------------------------

    def snapshot(self, *, max_depth: int = 12, max_elements: int = 400) -> list[Element]:
        self._elements = {}
        elements: list[Element] = []

        def walk(element, depth: int, parent_id: str | None) -> None:
            if len(elements) >= max_elements or depth > max_depth:
                return
            try:
                role = self._attr(element, self._as.kAXRoleAttribute) or ""
                if role == "AXSecureTextField" or (role in _TEXT and self._secure(element)):
                    return  # never read a password field's value or descendants
                if role in _INTERACTIVE or role in _CONTAINERS or role == "AXWebArea":
                    title = self._label(element, role)
                    if role in _INTERACTIVE or role == "AXWebArea" or title:
                        el = self._describe(element, role, title, depth, parent_id)
                        elements.append(el)
                        self._elements[el.id] = element, role, title
                        parent_id = el.id
                if depth < max_depth and len(elements) < max_elements:
                    for child in self._attr(element, self._as.kAXChildrenAttribute) or []:
                        if len(elements) >= max_elements:
                            break
                        walk(child, depth + 1, parent_id)
            except (self._objc_error, AttributeError, LookupError, ValueError, TypeError):
                return  # a defunct control must not suppress permission errors

        self.remember_window()
        if self._window is not None:
            walk(self._window, 0, None)
            self.check_foreground()
        return elements

    def _focused_app(self):
        if not self._as.AXIsProcessTrusted():
            raise PermissionError(_AX_DENIED)
        err, app = self._as.AXUIElementCopyAttributeValue(
            self._root, self._as.kAXFocusedApplicationAttribute, None
        )
        if err == self._as.kAXErrorAPIDisabled:
            raise PermissionError(_AX_DENIED)
        if err != self._as.kAXErrorCannotComplete:
            return app if not err else None
        # macOS can return kAXErrorCannotComplete for the system-wide AX
        # root even while the frontmost app's accessibility server is working.
        from AppKit import NSWorkspace

        workspace = NSWorkspace.sharedWorkspace()
        current = workspace.frontmostApplication()
        if current is None:
            return None
        pid = current.processIdentifier()
        app = self._as.AXUIElementCreateApplication(pid)
        current = workspace.frontmostApplication()
        if current is None or current.processIdentifier() != pid:
            raise RuntimeError("Frontmost application changed. Observe again.")
        return app

    def _focused_window(self):
        app = self._focused_app()
        return self._attr(app, self._as.kAXFocusedWindowAttribute) if app else None

    def focus_token(self):
        app = self._focused_app()
        return self._attr(app, self._as.kAXFocusedUIElementAttribute) if app else None

    def window_matches(self, label: str) -> bool:
        window = self._focused_window()
        return bool(
            window
            and label.casefold()
            in str(self._attr(window, self._as.kAXTitleAttribute) or "").casefold()
        )

    def remember_window(self):
        current = self._focused_window()
        if current != self._window:
            self._elements.clear()
        self._window = current

    def check_foreground(self):
        current = self._focused_window()
        if current is None or (self._window is not None and self._window != current):
            raise RuntimeError("Foreground window changed or unavailable. Observe again.")
        self._window = current

    def capture(self, region=None):
        from PIL import ImageGrab

        self.check_foreground()
        if not self._as.CGPreflightScreenCaptureAccess():
            raise PermissionError(
                "Screen Recording permission not granted. Enable the host in System Settings "
                "> Privacy & Security > Screen & System Audio Recording, then restart it."
            )
        bounds = self._bounds(self._window)
        x, y, w, h = bounds
        r, b = x + w, y + h
        if region:
            rx, ry, rw, rh = region
            x, y, r, b = max(x, rx), max(y, ry), min(r, rx + rw), min(b, ry + rh)
        if r <= x or b <= y:
            raise ValueError("No visible window area in this region")
        image = ImageGrab.grab(bbox=(x, y, r, b)).convert("RGB")
        self.check_foreground()
        if bounds != self._bounds(self._window):
            raise RuntimeError("Window moved during capture. Observe again.")
        # AX and pointer events use points even on Retina displays.
        return image.resize((r - x, b - y)), (x, y)

    def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.capture()[0].save(path)
        return path

    # ---- execution --------------------------------------------------

    def _element(self, element_id: str):
        self.check_foreground()
        try:
            control, role, title = self._elements[element_id]
        except KeyError:
            raise TargetUnavailable(f"Unknown element {element_id!r}. Observe again.") from None
        if (
            self._attr(control, self._as.kAXRoleAttribute) != role
            or not self._enabled(control)
            or (role in _TEXT and self._secure(control))
            or self._label(control, role) != title
        ):
            raise TargetUnavailable("Control changed or unavailable. Observe again.")
        return control

    def invoke(self, element_id: str) -> None:
        control = self._element(element_id)
        self._check_stop()
        err = self._as.AXUIElementPerformAction(control, "AXPress")
        if err == self._as.kAXErrorActionUnsupported:
            raise PointerRequired("No AXPress action; verify a pointer click.")
        if err:
            # An unconfirmed AXPress must never cause a second, physical click.
            raise RuntimeError(f"AXPress failed with error {err}")

    def set_value(self, element_id: str, text: str) -> str:
        control = self._element(element_id)
        if self._elements[element_id][1] not in _TEXT:
            raise TargetUnavailable("Expected an editable text field.")
        return self._write(control, self._as.kAXValueAttribute, text)

    def _write(self, control, attribute, text, before=None):
        if not self._writable(control, attribute):
            raise TargetUnavailable("Text attribute is read-only. Observe again.")
        self._check_stop()
        self.check_foreground()
        if attribute == self._as.kAXSelectedTextAttribute and self.focus_token() != control:
            raise TargetUnavailable("Keyboard focus changed. Observe again.")
        if self._secure(control):
            raise TargetUnavailable("Secure text field. Input blocked.")
        err = self._as.AXUIElementSetAttributeValue(control, attribute, text)
        if err:
            raise RuntimeError(f"AXUIElementSetAttributeValue failed with error {err}")
        return self._readback(control, text, before, attribute == self._as.kAXValueAttribute)

    def _owns_point(self, app, point):
        # A per-app AX hit test alone cannot rule out an occluding window
        # belonging to another process. Check only the top window's owner.
        from AppKit import NSScreen, NSWindow

        err, pid = self._as.AXUIElementGetPid(app, None)
        if err:
            return False
        x, y = point
        height = NSScreen.screens()[0].frame().size.height
        number = NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_((x, height - y), 0)
        if not number:
            return False
        info = self._as.CGWindowListCopyWindowInfo(self._as.kCGWindowListOptionIncludingWindow, number)
        return bool(info) and info[0].get(self._as.kCGWindowOwnerPID) == pid

    def _hit(self, point):
        err, hit = self._as.AXUIElementCopyElementAtPosition(self._root, *point, None)
        if err == self._as.kAXErrorCannotComplete:
            # Never replace a valid hit on another app with a local match.
            app = self._focused_app()
            if (
                app is not None
                and self._attr(app, self._as.kAXFocusedWindowAttribute) == self._window
                and self._owns_point(app, point)
            ):
                err, hit = self._as.AXUIElementCopyElementAtPosition(app, *point, None)
                self.check_foreground()
        if err or hit is None or (
            hit != self._window
            and self._attr(hit, self._as.kAXWindowAttribute) != self._window
            and self._attr(hit, self._as.kAXTopLevelUIElementAttribute) != self._window
        ):
            raise RuntimeError("Target is outside the foreground window or covered.")
        return hit

    def check_points(self, points, drop_window=""):
        if drop_window:
            raise RuntimeError("Cross-window input unavailable on macOS.")
        self.check_foreground()
        for point in points:
            self._hit(point)

    def pointer_identity(self, point):
        self.check_foreground()
        return {
            "window": (_AXRef(self._window), self._bounds(self._window)),
            "focus": _AXRef(self.focus_token()),
            "hit": _AXRef(self._hit(point)),
        }

    def control_point(self, element_id, point):
        control = self._element(element_id)
        x, y, w, h = self._bounds(control)
        if min(w, h) <= 0:
            raise TargetUnavailable("Control has no clickable bounds")
        if not (x <= point[0] < x + w and y <= point[1] < y + h):
            return (x + w // 2, y + h // 2)
        hit = self._hit(point)
        for _ in range(10):
            if hit is None:
                break
            if hit == control:
                return point
            hit = self._attr(hit, self._as.kAXParentAttribute)
        raise RuntimeError("Control is covered. Observe again.")

    def move_to(self, x: int, y: int):
        gui = self._gui
        self.check_points([(x, y)])
        self._check_stop()
        gui.moveTo(x, y)

    def position(self):
        return tuple(self._gui.position())

    def click_current(self, button="left"):
        point = self.position()
        self.check_points([point])
        self._check_stop()
        if self.position() != point:
            raise RuntimeError("Pointer moved. No click.")
        self._gui.click(button=button)

    def click(self, x: int, y: int) -> None:
        self.move_to(x, y)
        if self.position() != (x, y):
            raise RuntimeError("Pointer moved. No click.")
        self.click_current()

    def _field_text(self, control):
        if self._secure(control):
            return None
        role = self._attr(control, self._as.kAXRoleAttribute)
        if role not in _TEXT:
            return None
        length = self._attr(control, self._as.kAXNumberOfCharactersAttribute)
        if (length is None and role == "AXTextArea") or (length or 0) > 8192:
            return None
        value = self._attr(control, self._as.kAXValueAttribute)
        return value if isinstance(value, str) and len(value) <= 8192 else None

    def _readback(self, control, text, before, replace):
        for delay in (0.03, 0.08, 0.16):
            time.sleep(delay)
            self.check_foreground()
            if matches_edit(before, self._field_text(control), text, replace):
                return "verified by field readback"
        return "input sent, readback unconfirmed. Inspect the field before any retry."

    def type_text(self, text: str, element_id: str | None = None) -> str:
        control = self._element(element_id) if element_id else self.focus_token()
        if (
            control is None
            or control != self.focus_token()
            or self._attr(control, self._as.kAXRoleAttribute) not in _TEXT | {"AXComboBox"}
            or self._secure(control)
        ):
            raise TargetUnavailable("Expected a focused, non-secure field. Observe again.")
        text = normalize_lines(text)
        before = self._field_text(control)
        # Prefer native insertion at the selection, without touching the pasteboard.
        selected = self._as.kAXSelectedTextAttribute
        if self._writable(control, selected):
            return self._write(control, selected, text, before)

        # PyAutoGUI silently drops characters outside its US keyboard table.
        # Quartz takes UTF-16 code units, not the number of Python characters.
        api = self._as
        for start in range(0, len(text), 10):
            chunk = text[start : start + 10]
            units = len(chunk.encode("utf-16-le")) // 2
            down = api.CGEventCreateKeyboardEvent(None, 0, True)
            up = api.CGEventCreateKeyboardEvent(None, 0, False)
            if down is None or up is None:
                raise RuntimeError("Could not construct Unicode input. Inspect the field.")
            for event in (down, up):
                api.CGEventKeyboardSetUnicodeString(event, units, chunk)
            self._gui.failSafeCheck()
            self.check_foreground()
            self._check_stop()
            if control != self.focus_token() or self._secure(control):
                raise RuntimeError("Keyboard focus changed. Partial input possible. Do not replay.")
            api.CGEventPost(api.kCGHIDEventTap, down)
            api.CGEventPost(api.kCGHIDEventTap, up)
            time.sleep(0.01)
        return self._readback(control, text, before, False)

    def press(self, keys: list[str]) -> None:
        if isinstance(keys, str):
            raise TypeError("press expects a list of key names, e.g. ['enter']; got a bare string")
        keys = [_KEY_ALIASES.get(k, k) for k in keys]
        gui = self._gui
        if not keys or not all(gui.isValidKey(k) for k in keys):
            raise TargetUnavailable("Unknown keyboard key. No keys pressed.")
        self.check_foreground()
        self._check_stop()
        if len(keys) == 1:
            gui.press(keys[0])
        else:
            gui.hotkey(*keys)

    def scroll(self, x: int, y: int, amount: int) -> None:
        self.move_to(x, y)
        self.check_points([(x, y)])
        self._check_stop()
        if self.position() != (x, y):
            raise RuntimeError("Pointer moved. No scroll.")
        self._gui.scroll(-amount)
