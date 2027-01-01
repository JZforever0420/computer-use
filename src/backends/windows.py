"""Windows backend: UI Automation tree first, pyautogui coordinate fallback.

Uses the ``uiautomation`` package (thin wrapper over IUIAutomation).
Element ids are rebuilt on every snapshot; the id -> Control map is kept
in memory so execution can act on the exact control the model picked.
"""

from __future__ import annotations

import ctypes
import itertools
import re
import time
from ctypes import wintypes
from pathlib import Path

import win32api
import win32con
import win32gui
import win32process
import win32ui
from comtypes import COMError
from PIL import Image

from ..win_dpi import enable_per_monitor_dpi
from .win_text import matches_edit, normalize_lines, send_literal

enable_per_monitor_dpi()
import pyautogui

from ..app_switch import visible_target
from ..execution import ExecutionBackend, PointerRequired, TargetUnavailable
from ..models import Element
from ..perception import PerceptionBackend

# Control types worth showing to the model; containers are kept for context.
_INTERACTIVE = {
    "ButtonControl",
    "EditControl",
    "TextControl",
    "ListItemControl",
    "MenuItemControl",
    "CheckBoxControl",
    "ComboBoxControl",
    "TabItemControl",
    "HyperlinkControl",
    "DocumentControl",
    "SliderControl",
    "SpinnerControl",
    "TreeItemControl",
    "DataItemControl",
    "RadioButtonControl",
    "SplitButtonControl",
}
_CONTAINERS = {
    "PaneControl",
    "WindowControl",
    "GroupControl",
    "ToolBarControl",
    "MenuControl",
    "TabControl",
    "ListControl",
    "TreeControl",
    "CustomControl",
    "TitleBarControl",
    "StatusBarControl",
}


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


def _gui_focus(thread, owner):
    """Exclude the caret and blink bit: neither means keyboard focus moved."""
    info = _GuiThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetGUIThreadInfo(thread, ctypes.byref(info)):
        return None
    if info.hwndActive and info.hwndActive != owner:
        raise RuntimeError("Active window changed while checking pointer")
    for hwnd in (info.hwndFocus, info.hwndCapture):
        if hwnd and hwnd != owner and win32gui.GetAncestor(hwnd, win32con.GA_ROOT) != owner:
            raise RuntimeError("Focus or mouse capture belongs to a different window")
    return (
        info.hwndFocus,
        info.hwndCapture,
        info.hwndMenuOwner,
        info.hwndMoveSize,
        info.flags & ~1,
    )


def _native_pointer(hwnd, point):
    """Cheap Win32 checks bracket the two UIA calls; never move the pointer here."""
    if not hwnd or hwnd != win32gui.GetForegroundWindow():
        raise RuntimeError("Foreground changed while checking pointer")
    hit = win32gui.WindowFromPoint(point)
    if not hit or win32gui.GetAncestor(hit, win32con.GA_ROOT) != hwnd:
        raise RuntimeError("Pointer target is covered or belongs to another window")
    thread, pid = win32process.GetWindowThreadProcessId(hwnd)
    monitor = win32api.MonitorFromPoint(point, win32con.MONITOR_DEFAULTTONULL)
    if not monitor:
        raise RuntimeError("Pointer is outside the connected monitors")
    dpi = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(hwnd))
    if not dpi:
        raise RuntimeError("Cannot identify foreground DPI")
    dx, dy = ctypes.c_uint(), ctypes.c_uint()
    # A system-aware application can keep the same window DPI across displays.
    if (
        ctypes.windll.shcore.GetDpiForMonitor(
            ctypes.c_void_p(int(monitor)), 0, ctypes.byref(dx), ctypes.byref(dy)
        )
        != 0
    ):
        raise RuntimeError("Cannot identify pointer display DPI")
    return (
        hwnd,
        pid,
        thread,
        win32gui.GetWindowRect(hwnd),
        dpi,
        int(monitor),
        dx.value,
        dy.value,
        hit,
        win32process.GetWindowThreadProcessId(hit),
        win32gui.GetWindowRect(hit),
        _gui_focus(thread, hwnd),
    )


def _uia_identity(lookup):
    """Provider identity and geometry only. No labels, values, text or full tree."""
    runtime = ()
    try:
        control = lookup()
        if control is None:
            return None
        runtime = tuple(int(n) for n in control.GetRuntimeId() or ())
        rect = control.BoundingRectangle
        return (
            runtime,
            int(control.ProcessId),
            int(control.ControlType),
            int(control.NativeWindowHandle or 0),
            (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)),
            bool(control.IsEnabled),
            bool(control.IsOffscreen),
        )
    except (COMError, OSError, AttributeError, LookupError, TypeError, ValueError, RuntimeError):
        # A partial provider may offer only an ID. A pure canvas may expose
        # nothing; in either case native hit testing remains mandatory.
        return (runtime,) if runtime else None


class WindowsBackend(PerceptionBackend, ExecutionBackend):
    def __init__(self) -> None:
        import uiautomation as auto  # Windows-only; import lazily

        self._auto = auto
        self._ids = itertools.count(1)
        self._snapshot_window = None
        self._binding = None
        self.paced = True
        self.typing = False
        self.stop_check = lambda: None
        self._pending_edit = None
        self._permissions = None
        self._blocked_close = None
        self._observed: dict[str, Element] = {}
        self._controls: dict[str, object] = {}  # element id -> uiautomation Control
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.05

    # ---- perception -------------------------------------------------

    def _read_text(self, control):
        # Never serialize document content. Keep bounded text in memory just
        # long enough to check the result of an edit.
        try:
            if control is None or control.IsPassword:
                return None
            if control.ControlTypeName == "EditControl":
                pattern = control.GetPattern(self._auto.PatternId.ValuePattern)
                if pattern is not None:
                    value = pattern.Value
                    return value if isinstance(value, str) and len(value) <= 8192 else None
            if control.ControlTypeName in ("EditControl", "DocumentControl"):
                pattern = control.GetPattern(self._auto.PatternId.TextPattern)
                if pattern is not None:
                    value = pattern.DocumentRange.GetText(8193)
                    return value if isinstance(value, str) and len(value) <= 8192 else None
        except (COMError, OSError, ValueError, AttributeError, TypeError, LookupError):
            return None
        return None

    def _native_field_value(self, control, *, owner=None):
        # Classic Edit/RichEdit sometimes exposes a stale ValuePattern or a
        # synthetic paragraph mark in TextPattern. Read only the same, non-
        # password control via its native handle, never the parent window.
        try:
            if control is None or control.IsPassword or control.ControlTypeName != "EditControl":
                return None
            hwnd = control.NativeWindowHandle
            if not hwnd or not win32gui.IsWindow(hwnd):
                return None
            cls = win32gui.GetClassName(hwnd).lower()
            if cls != "edit" and not cls.startswith("richedit"):
                return None
            if win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.ES_PASSWORD:
                return None
            if owner is None:
                self.check_foreground()
                owner = win32gui.GetForegroundWindow()
            if win32gui.GetAncestor(hwnd, win32con.GA_ROOT) != owner:
                return None
            buf = ctypes.create_unicode_buffer(8194)
            copied = ctypes.c_size_t()
            ok = ctypes.windll.user32.SendMessageTimeoutW(
                ctypes.c_void_p(hwnd),
                win32con.WM_GETTEXT,
                len(buf),
                ctypes.byref(buf),
                2,
                100,
                ctypes.byref(copied),
            )
            if ok and copied.value < 8193:
                return buf.value
        except (COMError, win32gui.error, OSError, ValueError, AttributeError, RuntimeError):
            return None
        return None

    def _readback(self, control, text, *, replace, before=None):
        for delay in (0.05, 0.1, 0.2):
            time.sleep(delay)
            self.check_foreground()
            after = self._read_text(control)
            matched = matches_edit(before, after, text, replace)
            if not matched and replace:
                matched = matches_edit(before, self._native_field_value(control), text, replace)
            if matched:
                normalized = normalize_lines(text)
                lines = normalized.count("\n") + 1
                return (
                    f"verified by field readback ({len(normalized)} characters, "
                    f"{lines} line(s), including spaces)"
                )
        return "input sent, readback unconfirmed. Inspect the field before any retry."

    def observe(self, *, max_depth: int = 20, max_elements: int = 400):
        # Embedded documents can begin at depth 12, below the host's toolbar.
        return super().observe(max_depth=max_depth, max_elements=max_elements)

    def snapshot(self, *, max_depth: int = 12, max_elements: int = 400) -> list[Element]:
        auto = self._auto
        self._controls = {}
        elements: list[Element] = []
        self._observed = {}
        self._snapshot_window = self._foreground()
        self.check_access("read", self._snapshot_window)

        def walk(control, depth: int, parent_id: str | None) -> None:
            if len(elements) >= max_elements or depth > max_depth:
                return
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
                        id=f"e{next(self._ids)}",
                        role=ctype,
                        name=name,
                        value=(self._read_text(control) or "")[:160]
                        if ctype == "EditControl"
                        else "",
                        bounds=(
                            int(rect.left),
                            int(rect.top),
                            int(rect.right - rect.left),
                            int(rect.bottom - rect.top),
                        ),
                        enabled=bool(control.IsEnabled),
                        focused=bool(getattr(control, "HasKeyboardFocus", False)),
                        depth=depth,
                        parent_id=parent_id,
                        actions=(["invoke"] if ctype in _INTERACTIVE else [])
                        + (["set_value"] if ctype == "EditControl" else []),
                    )
                    elements.append(el)
                    self._controls[el.id] = control
                    self._observed[el.id] = el
                    parent_id = el.id
                if depth < max_depth:
                    for child in control.GetChildren():
                        if len(elements) >= max_elements:
                            break
                        walk(child, depth + 1, parent_id)
            except (COMError, AttributeError, OSError, LookupError, ValueError, TypeError):
                return  # a dead control must not kill the whole snapshot

        # Traversing the desktop root also walks unrelated background apps.
        # It can suppress OCR in an otherwise empty Electron foreground.
        if self._snapshot_window:
            walk(auto.ControlFromHandle(self._snapshot_window), 0, None)
        return elements

    def set_permissions(self, policy):
        from ..window_access import Grants

        self._permissions = Grants(policy)

    def remember_blocked_close(self, keys):
        """Keep a declined window-close scoped to that specific document."""
        from ..app_switch import _describe
        from ..safety import _normalize

        if keys and _normalize(keys) == ("alt", "f4"):
            hwnd = win32gui.GetForegroundWindow()
            if hwnd and (not self.binding or self.binding[0] == hwnd):
                self._blocked_close = _describe(hwnd)

    def check_invoke(self, hwnd, name, automation_id=""):
        from ..app_switch import _describe
        from ..matching import fold

        blocked = getattr(self, "_blocked_close", None)
        if not blocked or hwnd != blocked.hwnd:
            return
        labels = {fold(name or ""), fold(automation_id or "")}
        if (
            labels & {"close", "关闭", "closewindow", "关闭窗口", "closebutton"}
            and _describe(hwnd) == blocked
        ):
            raise PermissionError(
                "Window close already blocked. Leave it open and report the current state."
            )

    def check_launch(self, exe):
        """An app which requires a PID-scoped grant cannot be silently started."""
        if self._permissions:
            self._permissions.check(exe, 0, "control", lambda *_: False)

    def check_access(self, operation, hwnd=None):
        if not self._permissions:
            return
        from ..app_switch import _process_name

        hwnd = hwnd or self._foreground()
        if not hwnd:
            raise RuntimeError("No foreground window")
        pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        exe = _process_name(pid)
        if not exe and self._permissions.rules:
            raise PermissionError("Cannot verify process for this window")

        def ask(name, scope):
            label = {
                "read": "读取界面文字",
                "image": "将界面截图交给模型",
                "control": "控制键盘和鼠标",
                "drop": "在指定窗口准备拖放文件",
            }[scope]
            return (
                win32gui.MessageBox(
                    0,
                    f"允许当前桌面会话对 {name} {label}？",
                    "Local desktop",
                    win32con.MB_YESNO | win32con.MB_DEFBUTTON2 | win32con.MB_TOPMOST,
                )
                == win32con.IDYES
            )

        self._permissions.check(exe, pid, operation, ask)
        if not win32gui.IsWindow(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
            raise RuntimeError("App changed while checking access")

    def drop_label(self, hwnd=None):
        if not self._permissions or not self._permissions.policy.drop_targets:
            return ""
        from ..app_switch import _process_name

        process = _process_name(
            win32process.GetWindowThreadProcessId(hwnd or self._foreground())[1]
        )
        rules = self._permissions.rules
        if rules.get(process, rules.get("*")) != "drop":
            return ""
        for exe, label in self._permissions.policy.drop_targets.items():
            if process == exe.casefold():
                return label.strip()
        return ""

    def check_points(self, points, drop_window="", *, file_drop=False):
        from ..app_switch import find_window

        current = self._foreground()
        if not current:
            raise RuntimeError("No active window")
        dest = find_window(drop_window) if drop_window else current
        if dest != current:
            self.check_access("drop" if file_drop else "control", dest)
        for i, pt in enumerate(points):
            target = dest if i == len(points) - 1 else current
            hit = win32gui.WindowFromPoint(pt)
            if not hit or win32gui.GetAncestor(hit, win32con.GA_ROOT) != target:
                raise RuntimeError(
                    "Point belongs to a different or occluding window. No click. A window image "
                    "can omit popups. Check the foreground and field focus or inspect native "
                    "controls. Changing coordinate systems will not remove an obstruction."
                )

    def pointer_identity(self, point: tuple[int, int]) -> tuple:
        """Comparable, non-textual landing token; callers separately check cursor position."""
        if len(point) != 2 or not all(type(v) is int for v in point):
            raise ValueError("Expected a physical screen point")
        point = tuple(point)
        try:
            hwnd = self._foreground()
            if not hwnd:
                raise RuntimeError("No foreground window")
            self.check_access("read", hwnd)
            native = _native_pointer(hwnd, point)
            hit = _uia_identity(lambda: self._auto.ControlFromPoint(*point))
            focus = _uia_identity(lambda: self._auto.GetFocusedControl())
            if native != _native_pointer(hwnd, point) or self._foreground() != hwnd:
                raise RuntimeError(
                    "Window, hit target or keyboard focus changed during verification"
                )
            return point, native, hit, focus
        except (PermissionError, InterruptedError):
            raise
        except win32gui.error as exc:
            raise RuntimeError("Pointer target became unavailable") from exc

    def drop_guard(self, points, drop_window, *, file_drop=False):
        """Pin both top-level windows. OLE may transfer focus during a drag."""
        from ..app_switch import _describe, find_window

        source = self._foreground()
        dest = find_window(drop_window)
        if dest == source:
            raise ValueError("For same-window drags omit drop_window")
        if len(points) < 2:
            raise ValueError("Drag requires a source and a destination")
        windows = {h: (_describe(h), win32gui.GetWindowRect(h)) for h in (source, dest)}
        self.check_points(points, drop_window, file_drop=file_drop)

        def check(final=False):
            live = win32gui.GetForegroundWindow()
            if live not in windows:
                raise InterruptedError("Focus left the drag windows")
            if not final:
                if win32process.GetWindowThreadProcessId(live)[1] != windows[live][0].pid:
                    raise InterruptedError("Window process changed")
                return
            for h, identity in windows.items():
                if (_describe(h), win32gui.GetWindowRect(h)) != identity:
                    raise InterruptedError("Drag window changed")
            hit = win32gui.WindowFromPoint(points[-1])
            if not hit or win32gui.GetAncestor(hit, win32con.GA_ROOT) != dest:
                raise InterruptedError("Destination occluded")

        check(True)
        return check

    def _foreground(self):
        hwnd = win32gui.GetForegroundWindow()
        if self._binding is not None:
            expected, pid = self._binding
            if (
                not visible_target(hwnd)
                or hwnd != expected
                or win32process.GetWindowThreadProcessId(hwnd)[1] != pid
            ):
                from ..app_switch import owned_dialog_hint

                raise RuntimeError(
                    "Selected window lost focus. No capture or input. Stop here if the task "
                    "requires it or a person took over. Do not retry or refocus automatically."
                    + owned_dialog_hint(expected, pid, hwnd)
                )
        return hwnd

    def bind_current(self, title):
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd or win32gui.GetWindowText(hwnd).strip().casefold() != title.strip().casefold():
            raise RuntimeError("Window changed before binding. No input sent.")
        self._binding = hwnd, win32process.GetWindowThreadProcessId(hwnd)[1]
        self._snapshot_window = hwnd
        return tuple(win32gui.GetWindowRect(hwnd))

    @property
    def binding(self):
        return self._binding

    @property
    def observation_window(self):
        """Identity already checked by observe/remember_window. Never refocus here."""
        return self._binding or self._snapshot_window

    def release_binding(self):
        self._binding = None
        self._snapshot_window = None

    def check_batch_window(self):
        hwnd = self._foreground()
        if (
            not visible_target(hwnd)
            or not win32gui.IsWindowEnabled(hwnd)
            or win32gui.GetClassName(hwnd) == "#32770"
            or win32gui.GetWindow(hwnd, win32con.GW_OWNER)
        ):
            raise RuntimeError("Use individual actions outside a stable top-level window.")

    def point_label(self, point):
        self.check_foreground()
        self.check_access("read")
        control = self._auto.ControlFromPoint(*point)
        if control is None:
            return ""
        if control.IsPassword:
            raise PermissionError("Protected field.")
        if control.IsOffscreen:
            raise RuntimeError("Control off-screen. Inspect the current view.")
        if not control.IsEnabled:
            from ..win_visual import DisabledControl

            name = self.action_caption(point)
            label = f" {name!r}" if name else ""
            raise DisabledControl(
                f"Disabled control{label}. Check editability or a blocking dialog. "
                "Do not retry an unchanged disabled command."
            )
        if getattr(self, "_blocked_close", None):
            self.check_invoke(self._foreground(), control.Name, control.AutomationId)
        return (control.Name or "")[:240]

    def icon_controls(self):
        """Enumerate named controls without reading field values or changing live refs."""
        self.check_foreground()
        owner = self._foreground()
        self.check_access("read", owner)
        deadline = time.monotonic() + 0.38
        stack = [(self._auto.ControlFromHandle(owner), 0)]
        result = []
        examined = 0
        while stack and examined < 650 and len(result) < 160 and time.monotonic() < deadline:
            c, depth = stack.pop()
            examined += 1
            try:
                if c.IsOffscreen:
                    continue
                role = c.ControlTypeName
                if (
                    role
                    in (
                        "ButtonControl",
                        "RadioButtonControl",
                        "CheckBoxControl",
                        "SplitButtonControl",
                        "MenuItemControl",
                        "TabItemControl",
                        "ListItemControl",
                    )
                    and c.IsEnabled
                    and not c.IsPassword
                ):
                    name = (c.Name or "").strip()
                    if name and len(name) <= 32:
                        r = c.BoundingRectangle
                        result.append(
                            (name, (int(r.left), int(r.top), int(r.right), int(r.bottom)))
                        )
                if depth < 18 and role not in (
                    "TextControl",
                    "EditControl",
                    "ButtonControl",
                    "ListItemControl",
                ):
                    stack.extend((child, depth + 1) for child in reversed(c.GetChildren()[:180]))
            except (COMError, OSError, AttributeError, ValueError, TypeError, LookupError):
                continue
        self.check_foreground()
        if owner != self._foreground():
            raise RuntimeError("Window changed while locating controls.")
        return result

    def checkbox_state(self, point):
        """Return comparable native evidence, never contents of a text field."""
        self.check_foreground()
        self.check_access("read")
        try:
            control = self._auto.ControlFromPoint(*point)
            if (
                not control
                or control.ControlTypeName != "CheckBoxControl"
                or control.IsPassword
                or not control.IsEnabled
                or control.IsOffscreen
            ):
                return None
            rect = control.BoundingRectangle
            x, y = point
            if not (rect.left <= x < rect.right and rect.top <= y < rect.bottom):
                return None
            runtime = tuple(control.GetRuntimeId() or ())
            label = " ".join((control.Name or "").split())
            state = control.GetTogglePattern().ToggleState
            if not runtime or not 0 < len(label) <= 100 or state not in (0, 1):
                return None
            bounds = (rect.left, rect.top, rect.right, rect.bottom)
            return runtime, bounds, label, bool(state)
        except (COMError, OSError, AttributeError, LookupError, ValueError, TypeError):
            return None

    def action_caption(self, point):
        """Report the actual toolbar/control hit, never an editor's text or value."""
        self.check_foreground()
        self.check_access("read")
        control = self._auto.ControlFromPoint(*point)
        if not control or control.IsPassword:
            return ""
        if control.ControlTypeName in {
            "ButtonControl",
            "RadioButtonControl",
            "CheckBoxControl",
            "MenuItemControl",
            "ListItemControl",
            "SplitButtonControl",
            "TabItemControl",
        }:
            return " ".join((control.Name or "").split())[:70]
        return ""

    def focus_on_surface(self, points, expected):
        """Allow focus acquired by the same non-editable surface on a drag."""
        self.check_foreground()
        c = self._auto.GetFocusedControl()
        if (
            not c
            or c.IsPassword
            or not c.HasKeyboardFocus
            or c.IsOffscreen
            or c.ControlTypeName
            not in {
                "PaneControl",
                "CustomControl",
                "DocumentControl",
                "GroupControl",
                "ImageControl",
            }
        ):
            return False
        rect = c.BoundingRectangle
        rid = tuple(c.GetRuntimeId() or ())
        if not rid or expected != self.focus_token():
            return False
        for x, y in points:
            if not (rect.left <= x < rect.right and rect.top <= y < rect.bottom):
                return False
            hit = self._auto.ControlFromPoint(x, y)
            for _ in range(5):
                if not hit or hit.IsPassword or hit.ControlTypeName == "EditControl":
                    return False
                if tuple(hit.GetRuntimeId() or ()) == rid:
                    break
                hit = hit.GetParentControl()
            else:
                return False
        self.check_foreground()
        return expected == self.focus_token()

    def focus_at_point(self, point, expected):
        control = self._auto.GetFocusedControl()
        if not control or control.IsPassword or control.IsOffscreen:
            return False
        if control.ControlTypeName not in (
            "CheckBoxControl",
            "RadioButtonControl",
            "ButtonControl",
            "ListItemControl",
        ):
            return False
        rect = control.BoundingRectangle
        x, y = point
        return (
            rect.left <= x < rect.right
            and rect.top <= y < rect.bottom
            and expected == self.focus_token()
        )

    def focused_edit(self, expected):
        """Expose one freshly observed editor, never its contents."""
        control = self._auto.GetFocusedControl()
        if (
            not control
            or not control.HasKeyboardFocus
            or not control.IsEnabled
            or control.IsOffscreen
        ):
            return None
        role = control.ControlTypeName
        if role not in ("EditControl", "DocumentControl") or control.IsPassword:
            return None
        if role == "DocumentControl" and not control.GetPattern(self._auto.PatternId.TextPattern):
            return None
        r = control.BoundingRectangle
        bounds = (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))
        name = (control.Name or "").strip()
        if min(bounds[2:]) <= 0 or expected is None or self.focus_token() != expected:
            return None
        el = Element(id=f"e{next(self._ids)}", role=role, name=name, focused=True, bounds=bounds)
        self._observed = {el.id: el}
        self._controls = {el.id: control}
        return el.model_copy(update={"name": ""})

    def focus_token(self):
        """Compare provider identity for Tab navigation, without reading any text."""
        self.check_foreground()
        hwnd = self._foreground()
        token = _uia_identity(self._auto.GetFocusedControl)
        if not token or not token[0] or self._foreground() != hwnd:
            return None
        return hwnd, token[0]

    def frame_rename(self, previous):
        """Offer a replacement ref only for the very same foreground HWND and process."""
        from ..app_switch import _describe, refreshed_ref
        from ..vision_frames import window_identity

        self.check_foreground()
        current = window_identity(self)
        if (
            not isinstance(previous, tuple)
            or len(previous) != 6
            or previous == current
            or previous[:3] + previous[4:] != current[:3] + current[4:]
        ):
            return None
        if not visible_target(current[0]):
            return None
        self.check_access("read")
        item = _describe(current[0])
        if window_identity(self) != current:
            return None
        ref = refreshed_ref(item)
        if window_identity(self) != current:
            return None
        return (
            current,
            f"Title changed. Current ref={ref}. Check the intended document before more input.",
        )

    def changed_title_hint(self, ref: str) -> str:
        from ..app_switch import changed_title_hint

        return changed_title_hint(ref)

    def window_matches(self, label: str) -> bool:
        from ..matching import fold

        hwnd = win32gui.GetForegroundWindow()
        if re.fullmatch(r"w[0-9]+", label.strip(), re.IGNORECASE):
            from ..app_switch import find_window

            try:
                return find_window(label) == hwnd and hwnd == win32gui.GetForegroundWindow()
            except (ValueError, OSError, win32gui.error):
                return False
        needle = fold(label)
        return bool(hwnd and needle and needle in fold(win32gui.GetWindowText(hwnd)))

    def capture_landing(self, region):
        """Private local comparison: same compositor pixels as vision, without cursor or overlay."""
        return self._capture_window(region, "read")

    def capture_visual(self, region=None):
        """Prefer one compositor frame with no cursor or occluding app pixels."""
        return self._capture_window(region, "image")

    def _capture_window(self, region, access):
        from ..window_probe import window_image

        hwnd = self._foreground()
        self.check_access(access, hwnd)
        if not hwnd or self._foreground() != hwnd:
            raise RuntimeError("Window changed. No screenshot taken.")
        image, (x, y, right, bottom) = window_image(hwnd)
        if self._foreground() != hwnd:
            raise RuntimeError("Window changed while capturing")
        if not region:
            return image, (x, y)
        left, top, w, h = region
        rect = max(x, left), max(y, top), min(right, left + w), min(bottom, top + h)
        if rect[2] <= rect[0] or rect[3] <= rect[1]:
            raise ValueError("Zoom region outside foreground window")
        return image.crop((rect[0] - x, rect[1] - y, rect[2] - x, rect[3] - y)), rect[:2]

    def capture(self, region=None):
        """Capture only visible foreground pixels. Preserve the desktop origin."""
        hwnd = self._foreground()
        if not hwnd:
            raise RuntimeError("No foreground window")
        self.check_access("read", hwnd)
        x, y, right, bottom = win32gui.GetWindowRect(hwnd)
        if ctypes.windll.user32.IsZoomed(ctypes.c_void_p(hwnd)):
            monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
            l, t, r, b = win32api.GetMonitorInfo(monitor)["Monitor"]
            x, y, right, bottom = max(l, x), max(t, y), min(right, r), min(bottom, b)
        vl, vt, vw, vh = (win32api.GetSystemMetrics(i) for i in range(76, 80))
        x, y = max(vl, x), max(vt, y)
        right, bottom = min(vl + vw, right), min(vt + vh, bottom)
        if region:
            rx, ry, rw, rh = region
            x, y = max(rx, x), max(ry, y)
            right, bottom = min(right, rx + rw), min(bottom, ry + rh)
        w, h = right - x, bottom - y
        if w < 1 or h < 1:
            raise ValueError("Region does not intersect the foreground window")
        if self._permissions and self._permissions.rules:
            from ..window_probe import window_image

            image, (x0, y0, x1, y1) = window_image(hwnd)
            if hwnd != self._foreground():
                raise RuntimeError("App changed during capture")
            left, top = max(x0, x), max(y0, y)
            right, bottom = min(x1, right), min(y1, bottom)
            if left >= right or top >= bottom:
                raise ValueError("Empty clipped window")
            return image.crop((left - x0, top - y0, right - x0, bottom - y0)), (left, top)
        dc = win32gui.GetDC(0)
        src = win32ui.CreateDCFromHandle(dc)
        dst = src.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        try:
            bitmap.CreateCompatibleBitmap(src, w, h)
            old = dst.SelectObject(bitmap)
            try:
                dst.BitBlt((0, 0), (w, h), src, (x, y), win32con.SRCCOPY | 0x40000000)
            finally:
                dst.SelectObject(old)
            if hwnd != self._foreground():
                raise RuntimeError("Window changed during capture. Discarded frame.")
            data = bitmap.GetBitmapBits(True)
            return Image.frombytes("RGB", (w, h), data, "raw", "BGRX"), (x, y)
        finally:
            dst.DeleteDC()
            win32gui.ReleaseDC(0, dc)
            if bitmap.GetHandle():
                win32gui.DeleteObject(bitmap.GetHandle())

    def screenshot(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.capture()[0].save(path)
        return path

    def remember_window(self):
        self._snapshot_window = self._foreground()

    def check_foreground(self):
        current = self._foreground()
        if self._snapshot_window and self._snapshot_window != current:
            raise RuntimeError("Foreground window changed. Observe again before acting.")

    def _control(self, element_id: str):
        self.check_foreground()
        if element_id not in self._controls:
            raise TargetUnavailable(f"Unknown element {element_id!r}. Observe again.")
        control = self._controls[element_id]
        el = self._observed[element_id]
        if not control.IsEnabled or control.IsOffscreen or (control.Name or "").strip() != el.name:
            raise TargetUnavailable("Control changed or is unavailable. Observe again.")
        return control

    def control_point(self, element_id: str, point):
        control = self._control(element_id)
        rect = control.BoundingRectangle
        if rect.right <= rect.left or rect.bottom <= rect.top:
            raise TargetUnavailable("Control has no clickable bounds")
        x, y = point
        if not (rect.left <= x < rect.right and rect.top <= y < rect.bottom):
            return (rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2
        expected = tuple(control.GetRuntimeId())
        hit = self._auto.ControlFromPoint(x, y)
        for _ in range(10):
            if hit is None:
                break
            if expected and tuple(hit.GetRuntimeId()) == expected:
                return point
            hit = hit.GetParentControl()
        raise RuntimeError("Another control covers the target. Observe again.")

    def invoke(self, element_id: str) -> None:
        control = self._control(element_id)
        if getattr(self, "_blocked_close", None):
            self.check_invoke(self._foreground(), control.Name, control.AutomationId)
        pattern = control.GetPattern(self._auto.PatternId.InvokePattern)
        if pattern is not None:
            if not pattern.Invoke(waitTime=0.05):
                raise RuntimeError("UI Automation Invoke failed")
            return
        raise PointerRequired("Control has no UI Automation Invoke pattern")

    def set_value(self, element_id: str, text: str) -> str:
        control = self._control(element_id)
        pattern = control.GetPattern(self._auto.PatternId.ValuePattern)
        if pattern is not None:
            if not pattern.SetValue(text, waitTime=0.05):
                raise RuntimeError("UI Automation SetValue failed")
            return self._readback(control, text, replace=True)
        if self._observed[element_id].role != "EditControl":
            raise TargetUnavailable("Target is not editable")
        control.SetFocus()
        if not control.HasKeyboardFocus:
            raise RuntimeError("Could not focus the edit control")
        pyautogui.hotkey("ctrl", "a")
        if text:
            self._send_text(control, text)
        else:
            pyautogui.press("backspace")
        return self._readback(control, text, replace=True)

    def move_to(self, x, y):
        pyautogui.failSafeCheck()
        if not win32api.MonitorFromPoint((x, y), win32con.MONITOR_DEFAULTTONULL):
            raise ValueError("Point is outside the connected monitors")
        if self.paced:
            from .mac_pacing import trajectory

            expected = win32api.GetCursorPos()
            start = time.monotonic()
            rect = win32gui.GetWindowRect(self._foreground())
            bounds = rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1]
            for deadline, point in trajectory(expected, (x, y), bounds):
                time.sleep(max(0, start + deadline - time.monotonic()))
                if reason := self.stop_check():
                    raise InterruptedError(reason)
                self.check_foreground()
                if win32api.GetCursorPos() != expected:
                    raise InterruptedError("Pointer moved externally.")
                if not win32api.MonitorFromPoint(point, win32con.MONITOR_DEFAULTTONULL):
                    continue
                win32api.SetCursorPos(point)
                self._confirm_motion(expected, point)
                expected = point
        else:
            win32api.SetCursorPos((x, y))
        if win32api.GetCursorPos() != (x, y):
            raise RuntimeError("Could not reach the requested screen point")

    def _confirm_motion(self, previous, requested):
        # Delivery through an input hook can briefly report the preceding
        # sample. Wait only for that exact transition. Never warp back.
        for attempt in range(5):
            actual = win32api.GetCursorPos()
            if actual == requested:
                return
            if actual != previous:
                raise InterruptedError("Pointer moved externally during motion.")
            if attempt == 4:
                raise RuntimeError("Pointer did not settle at the requested point. No click.")
            time.sleep(0.004)
            if reason := self.stop_check():
                raise InterruptedError(reason)
            self.check_foreground()

    @staticmethod
    def position():
        return win32api.GetCursorPos()

    @staticmethod
    def click_current(button="left"):
        pyautogui.failSafeCheck()
        flags = {
            "left": win32con.MOUSEEVENTF_LEFTDOWN | win32con.MOUSEEVENTF_LEFTUP,
            "right": win32con.MOUSEEVENTF_RIGHTDOWN | win32con.MOUSEEVENTF_RIGHTUP,
            "middle": win32con.MOUSEEVENTF_MIDDLEDOWN | win32con.MOUSEEVENTF_MIDDLEUP,
        }
        win32api.mouse_event(flags[button], 0, 0)

    def click(self, x: int, y: int) -> None:
        self.move_to(x, y)
        self.click_current()

    def _selection(self, control):
        from .win_typing import selection

        try:
            if control is None or control.IsPassword or not control.HasKeyboardFocus:
                return None
            if control.ControlTypeName not in ("EditControl", "DocumentControl"):
                return None
            pattern = control.GetPattern(self._auto.PatternId.TextPattern)
            if pattern is not None:
                return selection(pattern)
        except (COMError, OSError, ValueError, TypeError, AttributeError, LookupError):
            pass
        return None

    def typing_progress(self):
        """Report a prefix only after reselecting the original focused control."""
        item = self._pending_edit
        if item is None:
            return ""
        if time.monotonic() >= item.until:
            self._pending_edit = None
            return ""
        owner = self.focus_token()
        if owner != item.owner:
            return ""
        now = self._selection(self._auto.GetFocusedControl())
        n = item.confirmed(self.focus_token(), now)
        if n is None:
            return "READBACK unconfirmed. Inspect the original field. Never replay uncertain text."
        if n == len(item.requested):
            self._pending_edit = None
            return "READBACK all text confirmed. Do not retype."
        return (
            f"READBACK confirmed prefix {n}/{len(item.requested)} Unicode code points. "
            "Continue only the missing suffix after checking the original request."
        )

    def _send_text(self, control, text: str):
        def guard():
            pyautogui.failSafeCheck()
            self.check_foreground()
            if control is not None and not control.HasKeyboardFocus:
                raise RuntimeError("Keyboard focus changed. Inspect the field before retrying.")

        send_literal(self._auto, text, guard)

    def type_text(self, text: str, element_id: str | None = None) -> str:
        control = self._control(element_id) if element_id else self._auto.GetFocusedControl()
        if element_id and not control.HasKeyboardFocus:
            raise RuntimeError("Target does not have keyboard focus. Observe again.")
        from .win_typing import PendingEdit, chunks

        self._pending_edit = None
        if control is not None and control.IsPassword:
            raise PermissionError("Password fields are not supported.")
        self.check_foreground()
        owner = self.focus_token()
        before = self._read_text(control)
        original = self._selection(control)
        value = normalize_lines(text)
        pending = (
            PendingEdit(owner, original, value)
            if original and owner and len(value) <= 8192
            else None
        )
        sent = 0

        def guard():
            if reason := self.stop_check():
                raise InterruptedError(reason)
            self.check_foreground()
            if control is not None and not control.HasKeyboardFocus:
                raise RuntimeError("Input focus changed")
            if owner is not None and self.focus_token() != owner:
                raise RuntimeError("Input control changed")

        self.typing = True
        try:
            for delay, part in chunks(value, self.paced):
                if delay:
                    time.sleep(delay)
                guard()
                self._send_text(control, part)
                sent += len(part)
                if pending:
                    pending.sent = sent
            guard()
            result = self._readback(control, text, replace=False, before=before)
            guard()
            if pending and "unconfirmed" in result:
                self._pending_edit = pending
                result += " " + self.typing_progress()
            return result
        except (RuntimeError, OSError, COMError, ValueError, AttributeError) as exc:
            self._pending_edit = pending
            raise RuntimeError(
                f"Typing interrupted. Sent {sent}/{len(value)} code points. "
                "Reselect and observe the original field for READBACK. Do not replay."
            ) from exc
        finally:
            self.typing = False

    def press(self, keys: list[str]) -> None:
        if isinstance(keys, str):
            raise TypeError("press expects a list of key names, e.g. ['enter']; got a bare string")
        if not all(pyautogui.isValidKey(k) for k in keys):
            raise ValueError("Unknown keyboard key. No keys pressed.")
        if len(keys) == 1:
            pyautogui.press(keys[0])
        else:
            pyautogui.hotkey(*keys)

    def scroll(self, x: int, y: int, amount: int) -> None:
        self.move_to(x, y)
        pyautogui.scroll(-amount)
