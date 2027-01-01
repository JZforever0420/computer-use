"""macOS Accessibility controls and guarded foreground input in desktop points."""

from __future__ import annotations

import itertools
import math
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from ..execution import ExecutionBackend, PointerRequired, TargetUnavailable
from ..models import Element
from ..perception import PerceptionBackend
from .mac_pacing import trajectory, typing_steps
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
    "shiftleft": "shift", "shiftright": "shift", "ctrlleft": "ctrl", "ctrlright": "ctrl",
    "optionleft": "alt", "optionright": "alt", "altleft": "alt", "altright": "alt",
}
_AX_DENIED = (
    "Accessibility permission not granted. Enable it for the host process in "
    "System Settings > Privacy & Security > Accessibility, then retry."
)
_SWITCH_PENDING = object()
_MAX_BOUND_WINDOWS = 64


class WindowBindingLost(RuntimeError):
    """A window can lose focus after dispatch. Never imply the action can be replayed."""


@dataclass(frozen=True, repr=False)
class _WindowBinding:
    app: object
    window: object
    pid: int
    bundle_id: str
    title: str | None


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
        self._binding = None
        # Switching apps must not forget the identity of an earlier document.
        self._bindings: dict[tuple[str, str | None], _WindowBinding] = {}
        self._last_titles: dict[str, str | None] = {}
        # Original point and last confirmed bounds, scoped to the selected document.
        self._positions: dict[tuple[str, str | None], tuple[tuple[int, int], tuple[int, ...]]] = {}
        self._observed_focus = None
        self._field_sizes: dict[str, int] = {}
        self._selections: dict[str, tuple[int, int]] = {}
        self._elements: dict[str, tuple[object, str, str]] = {}
        self.stop_check = None
        self.paced = True
        self._interrupted_input = None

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

    def _pause(self, delay):
        deadline = time.monotonic() + delay
        self._check_stop()
        while (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(0.02, remaining))
            self._check_stop()

    # ---- AX helpers -------------------------------------------------

    def _attr(self, element, name: str, *, strict=False):
        err, value = self._as.AXUIElementCopyAttributeValue(element, name, None)
        if err == self._as.kAXErrorAPIDisabled:
            raise PermissionError(_AX_DENIED)
        if strict and err and err not in (
            self._as.kAXErrorAttributeUnsupported, self._as.kAXErrorNoValue
        ):
            raise WindowBindingLost("Window check failed. Inspect the target before continuing.")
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
            self._attr(element, self._as.kAXRoleAttribute) == "AXSecureTextField"
            or self._attr(element, self._as.kAXSubroleAttribute) == "AXSecureTextField"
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

    def invalidate_observation(self):
        self._elements.clear()
        self._field_sizes.clear()
        self._selections.clear()
        self._observed_focus = None

    def _remember_text(self, control, field):
        size = self._attr(control, self._as.kAXNumberOfCharactersAttribute)
        if isinstance(size, int) and size >= 0:
            self._field_sizes[field.id] = size
        if field.focused:
            selection = self._selection(control)
            if selection is not None:
                self._selections[field.id] = selection

    def observe_focus(self, expected, *, keyboard_only=False):
        """A new, value-free AX observation in the selected document only.

        Never called to repair the preconditions of a pending command. Keep
        the same field length and selection guards as a full observation.
        """
        self.invalidate_observation()
        self._check_stop()
        self.check_foreground()
        window = self._window
        if (not isinstance(self._binding, _WindowBinding) or self._on_sheet(window)
                or expected is None or self.focus_token() != expected
                or not self._focus_in_window(expected, window)
                or self._secure(expected) or not self._enabled(expected)):
            raise TargetUnavailable("No stable document focus.")
        role = self._attr(expected, "AXRole", strict=True)
        if not role or (expected != window and
                        self._attr(expected, "AXWindow", strict=True) != window):
            raise TargetUnavailable("Cannot confirm the focused control's owner.")
        field = None
        if role in _TEXT and not keyboard_only:
            if not self._attr(expected, "AXFocused", strict=True):
                raise TargetUnavailable("Field focus changed.")
            # Retain the real label for the policy and _element check, never
            # include it or the field value in unsolicited feedback.
            label = self._label(expected, role)
            field = Element(id=f"e{next(self._ids)}", role=role, name=label,
                            focused=True, bounds=self._bounds(expected))
            self._remember_text(expected, field)
        self.check_foreground()
        self._check_stop()
        if (self._window != window or self.focus_token() != expected
                or self._attr(expected, "AXRole", strict=True) != role
                or self._secure(expected) or not self._enabled(expected)):
            raise TargetUnavailable("Focus changed during observation.")
        if field:
            self._elements[field.id] = expected, role, label
        self._observed_focus = expected
        size = self._field_sizes.get(field.id) if field is not None else None
        return role, field, (size == 0 if size is not None else None)

    def snapshot(
        self, *, max_depth: int = 12, max_elements: int = 400, same_window: bool = False
    ) -> list[Element]:
        self.invalidate_observation()
        elements: list[Element] = []

        def walk(element, depth: int, parent_id: str | None) -> None:
            if len(elements) >= max_elements or depth > max_depth:
                return
            try:
                if self._on_sheet(self._window) and not self._sheet_member(element, self._window):
                    return
                role = self._attr(element, self._as.kAXRoleAttribute) or ""
                if role == "AXSecureTextField" or (role in _TEXT and self._secure(element)):
                    return  # never read a password field's value or descendants
                if role in _INTERACTIVE or role in _CONTAINERS or role == "AXWebArea":
                    title = self._label(element, role)
                    if role in _INTERACTIVE or role == "AXWebArea" or title:
                        el = self._describe(element, role, title, depth, parent_id)
                        elements.append(el)
                        self._elements[el.id] = element, role, title
                        if role in _TEXT:
                            self._remember_text(element, el)
                        parent_id = el.id
                if depth < max_depth and len(elements) < max_elements:
                    for child in self._attr(element, self._as.kAXChildrenAttribute) or []:
                        if len(elements) >= max_elements:
                            break
                        walk(child, depth + 1, parent_id)
            except (self._objc_error, AttributeError, LookupError, ValueError, TypeError):
                return  # a defunct control must not suppress permission errors

        if same_window:
            if self._window is None:
                raise WindowBindingLost("No previous target window.")
            self.check_foreground()
        else:
            self.remember_window()
        if self._window is not None:
            focus = self.focus_token()
            walk(self._window, 0, None)
            self.check_foreground()
            if self.focus_token() == focus:
                self._observed_focus = focus
        return elements

    def _focused_app(self, candidate=None):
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
        # NSWorkspace can still name the previous app after AXFrontmost changed
        # in a stdio server without an AppKit event loop. Query the exact running
        # app directly; never assume a selected window is still in the foreground.
        if candidate is None and isinstance(self._binding, _WindowBinding):
            candidate = self._binding.app
        if candidate is not None:
            if self._attr(candidate, self._as.kAXFrontmostAttribute, strict=True):
                return candidate
            return None
        from AppKit import NSWorkspace

        workspace = NSWorkspace.sharedWorkspace()
        current = workspace.frontmostApplication()
        if current is None:
            return None
        pid = current.processIdentifier()
        app = self._as.AXUIElementCreateApplication(pid)
        current = workspace.frontmostApplication()
        if (
            current is None or current.processIdentifier() != pid
            or not self._attr(app, self._as.kAXFrontmostAttribute, strict=True)
        ):
            raise RuntimeError("Frontmost application changed. Observe again.")
        return app

    def _front_window(self, candidate=None):
        app = self._focused_app(candidate)
        return self._attr(app, self._as.kAXFocusedWindowAttribute) if app else None

    def _sheets(self, parent):
        return [
            child for child in self._attr(parent, "AXChildren", strict=True) or []
            if self._attr(child, "AXRole", strict=True) == "AXSheet"
        ]

    def _surface(self, parent, pid):
        """Keep the document as the identity, but expose only its one attached sheet."""
        if (
            self._as.AXUIElementGetPid(parent, None) != (0, pid)
            or self._attr(parent, "AXRole", strict=True) != "AXWindow"
            or self._attr(parent, "AXMinimized", strict=True)
            or self._attr(parent, "AXModal", strict=True)
        ):
            return None
        sheets = self._sheets(parent)
        if not sheets:
            return parent
        sheet = sheets[0]
        if (
            len(sheets) != 1 or self._as.AXUIElementGetPid(sheet, None) != (0, pid)
            or self._attr(sheet, "AXParent", strict=True) != parent
            or self._attr(sheet, "AXWindow", strict=True) != parent
            or self._attr(sheet, "AXMinimized", strict=True) or self._sheets(sheet)
        ):
            return None
        return sheet

    def _focused_window(self):
        window = self._front_window()
        binding = self._binding
        if binding is None:
            return window
        if (
            binding is _SWITCH_PENDING or window is None
            or self._surface(binding.window, binding.pid) != window
            or self._attr(binding.window, "AXTitle", strict=True) != binding.title
            or not self._focus_in_window(self.focus_token(), window)
        ):
            raise WindowBindingLost(
                "Selected application window is not in front. Inspect before retrying. "
                "Verify the intended window with switch_app before continuing."
            )
        return window

    def observed_surface(self):
        """The last observed document or sheet, without following a new foreground."""
        return _AXRef(self._window) if self._window is not None else None

    def _on_sheet(self, window):
        return isinstance(self._binding, _WindowBinding) and self._binding.window != window

    def _sheet_member(self, element, sheet):
        """AXWindow of a sheet control is the *parent*, not the input surface."""
        if element == sheet:
            return True
        if element is None:
            return False
        parent = self._attr(sheet, "AXParent", strict=True)
        err, pid = self._as.AXUIElementGetPid(sheet, None)
        if (
            err or not pid or self._as.AXUIElementGetPid(element, None) != (0, pid)
            or self._attr(element, "AXWindow", strict=True) != parent
            or self._attr(element, "AXTopLevelUIElement", strict=True) != sheet
        ):
            return False
        for _ in range(16):
            element = self._attr(element, "AXParent", strict=True)
            if element == sheet:
                return True
            if element is None or element == parent:
                break
        return False

    def _focus_in_window(self, field, window):
        if self._attr(window, "AXRole", strict=True) == "AXSheet":
            return self._sheet_member(field, window)
        if field is None or field == window:
            return True
        for name in (self._as.kAXWindowAttribute, self._as.kAXTopLevelUIElementAttribute):
            owner = self._attr(field, name, strict=True)
            if owner is not None and owner != window:
                return False
        return True

    def _running_hint(self, query, title):
        """Read only an unambiguous running app match. Never activate a guessed target."""
        from AppKit import NSWorkspace

        key = query.strip().casefold()
        if len(key) < 2 or len(key) > 200 or not key.isprintable():
            return ""
        names, prefixes = [], []
        for app in NSWorkspace.sharedWorkspace().runningApplications():
            if app.isTerminated() or app.activationPolicy() != 0:
                continue
            name = str(app.localizedName() or "")
            bundle = str(app.bundleIdentifier() or "")
            if not bundle or not bundle.isprintable():
                continue
            if key in (name.casefold(), bundle.casefold()):
                names.append(app)
            elif key.count(".") >= 2 and bundle.casefold().startswith(key + "."):
                prefixes.append(app)
        candidates = names or prefixes
        if len(candidates) != 1:
            return ""
        candidate = candidates[0]
        hint = f" Running candidate only: bundle_id={candidate.bundleIdentifier()!r}."
        if not title.strip():
            return hint
        # Do not enumerate the titles of other documents in the reply.
        api = self._as
        app = api.AXUIElementCreateApplication(candidate.processIdentifier())
        titles = []
        for window in self._attr(app, api.kAXWindowsAttribute) or ():
            if self._attr(window, api.kAXRoleAttribute) != "AXWindow":
                continue
            name = self._attr(window, api.kAXTitleAttribute)
            if (name and len(name) <= 240 and name.isprintable()
                    and name.casefold().startswith(title.strip().casefold())):
                titles.append(name)
        if len(titles) == 1:
            hint += f" Matching title={titles[0]!r}."
        return hint

    def _selection_error(self, reason, bundle_id, title):
        try:
            hint = self._running_hint(bundle_id, title)
        except (ImportError, AttributeError, RuntimeError, TypeError, ValueError, OSError):
            hint = ""
        return TargetUnavailable(reason + hint + " Check with switch_app using the exact "
                                 "running app name or ID. Do not use shell commands.")

    def _select_running_window(self, bundle_id, title, *, original=None):
        from AppKit import NSRunningApplication

        api = self._as
        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
        if len(apps) != 1 or apps[0].isTerminated():
            if original:
                raise TargetUnavailable("Original application unavailable. No replacement launched.")
            raise self._selection_error("Expected one running application with this bundle ID.",
                                        bundle_id, title)
        running = apps[0]
        pid = running.processIdentifier()
        if pid <= 0 or running.bundleIdentifier() != bundle_id:
            raise TargetUnavailable("Cannot verify the running application.")
        app = api.AXUIElementCreateApplication(pid)
        if original and (pid != original.pid or app != original.app):
            raise TargetUnavailable("Original application process changed. No replacement selected.")
        windows = self._attr(app, api.kAXWindowsAttribute, strict=True) or []
        matches = [
            w for w in windows if (original is None or w == original.window)
            and self._attr(w, api.kAXRoleAttribute, strict=True) == "AXWindow"
            and (not title or self._attr(w, api.kAXTitleAttribute, strict=True) == title)
        ]
        if original and (
            len(matches) != 1
            or self._attr(matches[0], api.kAXTitleAttribute, strict=True) != original.title
        ):
            raise TargetUnavailable(
                "Original window closed or renamed. No replacement selected. "
                "Confirm the intended document before selecting a new target."
            )
        if len(matches) != 1:
            raise self._selection_error("Need one matching window. Specify its exact full title.",
                                        bundle_id, title)
        window = matches[0]
        surface = self._surface(window, pid)
        if surface is None or (
            surface != window and self._attr(app, "AXFocusedWindow", strict=True) != surface
        ):
            raise TargetUnavailable("Window unavailable, minimized or blocked by a dialog.")
        return running, app, window

    def _await_launched_window(self, bundle_id, title, launched):
        # Wait through app initialization and window restoration. Require the
        # same foreground window twice. Never activate another process on error.
        previous = None
        for _ in range(60):
            self._pause(.10)
            if launched.isTerminated():
                break
            try:
                running, app, window = self._select_running_window(bundle_id, title)
                if (
                    running.processIdentifier() != launched.processIdentifier()
                    or running.bundleURL() != launched.bundleURL()
                ):
                    break
                surface = self._surface(window, running.processIdentifier())
                if surface and running.isFinishedLaunching() and self._front_window(app) == surface:
                    if previous == (window, surface):
                        return running, app, window
                    previous = window, surface
                    continue
            except (TargetUnavailable, WindowBindingLost):
                pass  # No AX window yet, or a transient startup dialog.
            previous = None
        raise TargetUnavailable(
            "App launch requested but no stable, unique foreground window verified. "
            "Do not relaunch. Inspect the window or dialog first."
        )

    def begin_switch(self):
        """Block stale targets even if arming the stop listener fails."""
        self._window = None
        self.invalidate_observation()
        self._binding = _SWITCH_PENDING

    def switch_app(self, bundle_id: str, title: str = "", *, launch: bool = False,
                   focus_observer=None) -> str:
        """Activate a verified AX window. Cold start requires an explicit opt-in."""
        self._check_stop()
        if self._binding is not _SWITCH_PENDING:
            self.begin_switch()
        if bundle_id == "" and not title and not launch:
            self._binding = None
            self._bindings.clear()
            self._last_titles.clear()
            self._positions.clear()
            return "Released the selected window. Observe again before input."
        if not bundle_id.strip() or (title and not title.strip()):
            raise TargetUnavailable("Provide a bundle ID and, optionally, a full window title.")
        if not self._as.AXIsProcessTrusted():
            raise PermissionError(_AX_DENIED)
        api = self._as
        # An omitted title resumes the most recent successful selection in this app.
        original = self._bindings.get((bundle_id, title or self._last_titles.get(bundle_id)))
        if original is None and len(self._bindings) >= _MAX_BOUND_WINDOWS:
            # Evicting an old identity could silently authorize a same-name replacement.
            raise TargetUnavailable(
                "Window limit reached. No new target selected. Finish the current task "
                "before releasing its window selections."
            )
        launched = None
        if launch and original is None:
            from .mac_launch import launch_if_needed

            launched = launch_if_needed(bundle_id, self._pause)
        if launched is None:
            running, app, window = self._select_running_window(bundle_id, title, original=original)
        else:
            running, app, window = self._await_launched_window(bundle_id, title, launched)
        expected = self._attr(window, api.kAXTitleAttribute, strict=True)
        if title and title != expected:
            raise TargetUnavailable("Window title changed before activation.")
        # Approval, app startup and AX enumeration can all take time.
        # Recheck the actual process and window, even with a matching title.
        current, _, selected = self._select_running_window(bundle_id, title, original=original)
        if (
            current.processIdentifier() != running.processIdentifier() or selected != window
            or self._attr(window, api.kAXTitleAttribute, strict=True) != expected
        ):
            raise TargetUnavailable("Application or window changed before activation.")
        self._check_stop()
        surface = self._surface(window, running.processIdentifier())
        if surface is None:
            raise TargetUnavailable("Window changed before activation.")
        if launched is None and self._attr(app, api.kAXFocusedWindowAttribute) != surface:
            if surface != window or api.AXUIElementPerformAction(window, api.kAXRaiseAction):
                raise TargetUnavailable("Cannot raise the selected window.")
        self._check_stop()
        if launched is None and self._front_window(app) != surface:
            if running.isTerminated() or self._surface(window, running.processIdentifier()) != surface:
                raise TargetUnavailable("Window changed before activation.")
            self._check_stop()
            if api.AXUIElementSetAttributeValue(app, api.kAXFrontmostAttribute, True):
                raise TargetUnavailable("Cannot bring the selected app to the foreground.")
        # UI activation is asynchronous. Only read back after requesting it once.
        for delay in (0, .04, .08, .12, .16, .25, .35):
            self._pause(delay)
            if running.isTerminated() or self._attr(window, api.kAXTitleAttribute) != expected:
                break
            if self._front_window(app) != surface:
                continue
            if self._surface(window, running.processIdentifier()) != surface:
                break
            field = self._attr(app, api.kAXFocusedUIElementAttribute, strict=True)
            if not self._focus_in_window(field, surface):
                break
            detail = " Attached sheet in front. Inspect its controls." if surface != window else ""
            if (
                not focus_observer and field is not None
                and self._attr(field, api.kAXWindowAttribute) == window
                and self._attr(field, api.kAXRoleAttribute) in _TEXT and not self._secure(field)
            ):
                # AXTextArea contents can be large or private. Only report emptiness.
                size = self._attr(field, api.kAXNumberOfCharactersAttribute)
                if isinstance(size, int) and size >= 0:
                    detail += f" Focused text field empty={size == 0}."
            if (
                self._front_window(app) != surface
                or self._attr(window, api.kAXTitleAttribute, strict=True) != expected
                or self._attr(app, api.kAXFocusedUIElementAttribute, strict=True) != field
            ):
                break
            self._check_stop()
            self._binding = _WindowBinding(
                app, window, running.processIdentifier(), bundle_id, expected
            )
            self._bindings[bundle_id, expected] = self._binding
            self._last_titles[bundle_id] = expected
            self._window = surface
            prefix = "Launched. " if launched is not None else ""
            status = f"{prefix}Active window {bundle_id} / {expected!r}.{detail}"
            # Keep the switched field pinned. In particular, never pair A's
            # emptiness from activation with B's ref after an autofocus change.
            if focus_observer:
                return status + "\n" + focus_observer(field)
            return status + " Observe to verify focus."
        raise TargetUnavailable("Could not verify the foreground window. No input sent.")

    @staticmethod
    def _position_limits(parent, surface):
        """Allowed parent origins in AX points, including any overhanging sheet."""
        from AppKit import NSScreen

        x, y, w, h = parent
        sx, sy, sw, sh = surface
        if min(w, h, sw, sh) <= 0:
            raise TargetUnavailable("Cannot verify window dimensions.")
        screens = NSScreen.screens()
        if not screens:
            raise TargetUnavailable("No display available.")
        # AX counts down from the primary display's top. AppKit counts up from its bottom.
        height = screens[0].frame().size.height
        cx, cy = x + w / 2, height - (y + h / 2)
        matches = []
        for screen in screens:
            f = screen.frame()
            if (f.origin.x <= cx < f.origin.x + f.size.width
                    and f.origin.y <= cy < f.origin.y + f.size.height):
                matches.append(screen)
        if len(matches) != 1:
            raise TargetUnavailable("Cannot determine a unique display for this window.")
        f = matches[0].visibleFrame()
        left = math.ceil(f.origin.x) + max(0, x - sx)
        top = math.ceil(height - f.origin.y - f.size.height) + max(0, y - sy)
        right = math.floor(f.origin.x + f.size.width) - max(w, sx + sw - x)
        bottom = math.floor(height - f.origin.y) - max(h, sy + sh - y)
        if left > right or top > bottom:
            raise TargetUnavailable("Window does not fit in this display's work area.")
        return left, top, right, bottom

    def reposition(self, direction: str, *, bundle_id: str = "", title: str = "") -> str:
        """Move only a selected, frontmost document. Never drag, activate, or touch its cover."""
        binding, surface, observed = self._binding, self._window, self._observed_focus
        self.invalidate_observation()
        self._check_stop()
        if direction not in ("left", "right", "center", "restore"):
            raise TargetUnavailable("Choose left, right, center or restore.")
        if not isinstance(binding, _WindowBinding) or surface is None:
            raise TargetUnavailable("Select the original window with switch_app before moving it.")
        if (bundle_id and bundle_id != binding.bundle_id) or (title and title != binding.title):
            raise TargetUnavailable("Requested app or title does not match the selected window.")
        from AppKit import NSEvent

        api, parent = self._as, binding.window
        key = binding.bundle_id, binding.title
        mouse = NSEvent.mouseLocation()
        focus = self.focus_token()
        if observed is not None and observed != focus:
            raise TargetUnavailable("Focus changed since observation. Inspect the current window.")

        def verify():
            self._check_stop()
            if self._binding is not binding or self._window != surface:
                raise WindowBindingLost("Window selection changed.")
            self._select_running_window(binding.bundle_id, binding.title, original=binding)
            self.check_foreground()
            if (self._focused_app() != binding.app or self.focus_token() != focus
                    or self._attr(parent, "AXFullScreen", strict=True)):
                raise WindowBindingLost("Foreground app, focus or window mode changed.")
            if NSEvent.pressedMouseButtons() or NSEvent.mouseLocation() != mouse:
                raise InterruptedError("Pointer activity during window adjustment.")
            self._check_stop()

        verify()
        before = self._bounds(parent)
        sheet = self._bounds(surface) if surface != parent else before
        x, y, w, h = before
        limits = self._position_limits(before, sheet)
        left, top, right, bottom = limits
        saved = self._positions.get(key)
        if direction == "restore":
            if saved is None or saved[1] != before:
                raise TargetUnavailable("No matching saved position, or the window moved externally.")
            point = saved[0]
            if not (left <= point[0] <= right and top <= point[1] <= bottom):
                raise TargetUnavailable("Original position is outside the current work area.")
        elif direction == "center":
            point = (left + right) // 2, (top + bottom) // 2
        else:
            point = left if direction == "left" else right, min(max(y, top), bottom)
        if point == (x, y):
            raise TargetUnavailable("Window already at this position. No move.")
        if not self._writable(parent, "AXPosition"):
            raise TargetUnavailable("This window cannot be repositioned.")
        value = api.AXValueCreate(api.kAXValueCGPointType, point)
        if value is None or self._position_limits(before, sheet) != limits:
            raise TargetUnavailable("Display layout or target position unavailable.")
        if self._bounds(parent) != before or (surface != parent and self._bounds(surface) != sheet):
            raise TargetUnavailable("Window moved during verification. Observe again.")
        verify()
        # Even a timeout can mean the move went through. Only trust actual readback.
        origin = saved[0] if saved and saved[1] == before else (x, y)
        after = (*point, w, h)
        err = api.AXUIElementSetAttributeValue(parent, "AXPosition", value)
        if err == api.kAXErrorAPIDisabled:
            raise PermissionError(_AX_DENIED)
        if err and err != api.kAXErrorCannotComplete:
            raise WindowBindingLost("App rejected the move. Inspect the window before continuing.")
        # Only read back. Never resend AXPosition or click on behalf of the model.
        expected_sheet = (sheet[0] + point[0] - x, sheet[1] + point[1] - y, *sheet[2:])
        stable = False
        for delay in (0, .04, .08, .12, .16, .25):
            self._pause(delay)
            try:
                verify()
            except (WindowBindingLost, TargetUnavailable) as exc:
                raise WindowBindingLost("Selection changed after move request. Inspect again.") from exc
            matched = self._bounds(parent) == after and (
                surface == parent or self._bounds(surface) == expected_sheet
            )
            if stable and matched:
                if point == origin:
                    self._positions.pop(key, None)
                else:
                    self._positions[key] = origin, after
                return f"Repositioned original window to {point}. Observe again before input."
            stable = matched
        raise WindowBindingLost("Window move requested but not verified. Inspect before continuing.")

    def focus_token(self):
        app = self._focused_app()
        return self._attr(app, self._as.kAXFocusedUIElementAttribute) if app else None

    def window_matches(self, label: str) -> bool:
        try:
            window = self._focused_window()
        except WindowBindingLost:
            return False
        if self._on_sheet(window):
            window = self._binding.window
        return bool(
            window
            and label.casefold()
            in str(self._attr(window, self._as.kAXTitleAttribute) or "").casefold()
        )

    def _check_unbound_sheet(self, window):
        # Don't traverse a different app on a failed guard. Check only a new
        # observation or the same verified foreground window.
        if self._binding is None and window is not None and (
            self._attr(window, "AXRole", strict=True) == "AXSheet" or self._sheets(window)
        ):
            raise WindowBindingLost("Attached dialog. Select the parent app with switch_app.")

    def remember_window(self):
        current = self._focused_window()
        self._check_unbound_sheet(current)
        if current != self._window:
            self.invalidate_observation()
        self._window = current

    def check_foreground(self):
        current = self._focused_window()
        if current is None or (self._window is not None and self._window != current):
            raise WindowBindingLost("Foreground window changed or unavailable. Observe again.")
        self._check_unbound_sheet(current)
        self._window = current

    overlay_pid = None

    @staticmethod
    def _visible_layers(windows, pid):
        from ..overlay import OVERLAY_TITLE

        # CG returns front-to-back order. Keep *every* other occluder, including
        # windows with a similar name or at a higher level than the indicator.
        return [
            item["kCGWindowNumber"] for item in windows
            if not (item.get("kCGWindowOwnerPID") == pid
                    and item.get("kCGWindowName") == OVERLAY_TITLE)
        ]

    def _without_overlay(self, rect):
        """Capture the same bounded desktop area without our own animated sprites."""
        if self.overlay_pid is None or not (pid := self.overlay_pid()):
            return None
        from io import BytesIO

        import Quartz as q
        from AppKit import NSBitmapImageFileTypePNG, NSBitmapImageRep
        from PIL import Image

        if not hasattr(q, "CGWindowListCreateImageFromArray"):
            return None
        windows = q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, 0) or []
        layers = self._visible_layers(windows, pid)
        if not layers or len(windows) == len(layers):
            return None
        shot = q.CGWindowListCreateImageFromArray(
            rect, layers, q.kCGWindowImageBoundsIgnoreFraming | q.kCGWindowImageNominalResolution,
        )
        if shot is None:
            return None
        rep = NSBitmapImageRep.alloc().initWithCGImage_(shot)
        data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
        if not data:
            return None
        with Image.open(BytesIO(bytes(data))) as image:
            # Empty/partial output must not be treated as an unobstructed view.
            if image.size != rect[1] or image.convert("RGBA").getchannel("A").getextrema()[0] < 255:
                return None
            return image.convert("RGB")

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
        try:
            image = self._without_overlay(((x, y), (r - x, b - y)))
        except (OSError, RuntimeError, TypeError, ValueError, KeyError, self._objc_error):
            image = None
        if image is None:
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
            (self._on_sheet(self._window) and not self._sheet_member(control, self._window))
            or self._attr(control, self._as.kAXRoleAttribute) != role
            or not self._enabled(control)
            or (role in _TEXT and self._secure(control))
            or self._label(control, role) != title
        ):
            raise TargetUnavailable("Control changed or unavailable. Observe again.")
        if element_id in self._field_sizes and (
            self._attr(control, self._as.kAXNumberOfCharactersAttribute) != self._field_sizes[element_id]
        ):
            raise TargetUnavailable("Field length changed since observation. Inspect the draft.")
        return control

    @property
    def moves_pointer_on_invoke(self) -> bool:
        return self.paced

    def _prepare_press(self, element_id: str):
        control = self._element(element_id)
        # Hit-test even without animation. An AXPress could otherwise reach
        # through an unrelated non-activating window covering the target.
        x, y, w, h = self._bounds(control)
        if self._elements[element_id][1] == "AXMenuItem" and min(w, h) <= 0:
            raise TargetUnavailable("No visible menu item to check.")
        if min(w, h) > 0:
            center = x + w // 2, y + h // 2
            if self.control_point(element_id, center) != center:
                raise TargetUnavailable("Control moved before hover. Observe again.")
            if self.paced:
                focus = self.focus_token()
                self.move_to(*center)
                self._pause(0.085)
                if (
                    self.control_point(element_id, center) != center
                    or self.focus_token() != focus
                    or self.position() != center
                ):
                    raise TargetUnavailable("Pointer, focus or control changed. No press.")
        if self._element(element_id) != control:
            raise TargetUnavailable("Control changed before press. Observe again.")
        self._check_stop()
        return control

    def invoke(self, element_id: str) -> None:
        # A failed hover has moved at most the pointer. Never classify an error
        # from AXPress itself as safe to retry, even if the window changed.
        try:
            control = self._prepare_press(element_id)
        except TargetUnavailable:
            raise
        except RuntimeError as exc:
            raise TargetUnavailable(f"No press sent. {exc}") from exc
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
        self._write(control, self._as.kAXValueAttribute, text)
        return self._readback(control, text, None, True)

    def _write(self, control, attribute, text):
        if not self._writable(control, attribute):
            raise TargetUnavailable("Text attribute is read-only. Observe again.")
        self._check_stop()
        self.check_foreground()
        if attribute == self._as.kAXSelectedTextAttribute and self.focus_token() != control:
            raise TargetUnavailable("Keyboard focus changed. Observe again.")
        if self._secure(control):
            raise TargetUnavailable("Secure text field. Input blocked.")
        self._check_stop()
        err = self._as.AXUIElementSetAttributeValue(control, attribute, text)
        if err:
            raise RuntimeError(f"AXUIElementSetAttributeValue failed with error {err}")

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

    def capture_landing(self, region):
        """Check only the hit window's local patch, without our click-through halo."""
        self.check_foreground()
        if not self._as.CGPreflightScreenCaptureAccess():
            raise PermissionError("Screen Recording is required to compare a hover.")
        x, y, w, h = region
        point = x + w // 2, y + h // 2
        hit = self._hit(point)
        if self._attr(hit, "AXRole") == "AXMenuItem" and self._attr(hit, "AXWindow") is None:
            # The document-only image omits the native popup above it.
            return self.capture(region)
        from io import BytesIO

        import Quartz as q
        from AppKit import NSBitmapImageFileTypePNG, NSBitmapImageRep
        from PIL import Image

        bounds = self._bounds(self._window)
        # An MCP process may not have an NSApplication. In that case
        # NSWindow.windowNumberAtPoint can return zero even for a valid hit.
        # Match the already hit-tested AX window to one on-screen surface.
        err, pid = self._as.AXUIElementGetPid(self._window, None)
        if err or not hasattr(q, "CGWindowListCreateImage"):
            return self.capture(region)
        numbers = [
            info[q.kCGWindowNumber]
            for info in q.CGWindowListCopyWindowInfo(q.kCGWindowListOptionOnScreenOnly, 0) or ()
            if info.get(q.kCGWindowOwnerPID) == pid
            and tuple(info[q.kCGWindowBounds][k] for k in ("X", "Y", "Width", "Height")) == bounds
        ]
        if len(numbers) != 1:
            return self.capture(region)
        number = numbers[0]
        left, top, width, height = bounds
        right, bottom = min(x + w, left + width), min(y + h, top + height)
        x, y = max(x, left), max(y, top)
        if x >= right or y >= bottom:
            raise RuntimeError("Hover is outside the window.")
        shot = q.CGWindowListCreateImage(
            ((x, y), (right - x, bottom - y)), q.kCGWindowListOptionIncludingWindow,
            number, q.kCGWindowImageBoundsIgnoreFraming | q.kCGWindowImageNominalResolution,
        )
        if shot is None:
            return self.capture(region)
        rep = NSBitmapImageRep.alloc().initWithCGImage_(shot)
        data = rep.representationUsingType_properties_(NSBitmapImageFileTypePNG, {})
        with Image.open(BytesIO(bytes(data))) as image:
            patch = image.convert("RGB").resize((right - x, bottom - y))
        self.check_foreground()
        self._hit(point)
        if bounds != self._bounds(self._window):
            raise RuntimeError("Window moved or was covered while verifying hover.")
        return patch, (x, y)

    def _popup_item(self, item, point):
        """Electron exposes a web select twice: focused proxies in the document,
        and a detached native menu directly in the window's AXChildren. Only
        accept a live hit when both representations identify the same choices.
        """
        binding = self._binding
        if not isinstance(binding, _WindowBinding) or self._window != binding.window:
            return False

        def attr(node, name):
            return self._attr(node, name, strict=True) if node is not None else None

        def owns(node, role):
            return (node is not None and self._as.AXUIElementGetPid(node, None) == (0, binding.pid)
                    and attr(node, "AXRole") == role)

        if not owns(item, "AXMenuItem") or not self._enabled(item):
            return False
        menu = attr(item, "AXParent")
        if not owns(menu, "AXMenu"):
            return False
        for node in (item, menu):
            if attr(node, "AXWindow") is not None:
                return False
            # Electron returns kAXErrorFailure for this one missing backlink.
            # Never accept a contradictory owner or an unresponsive AX server.
            status, owner = self._as.AXUIElementCopyAttributeValue(node, "AXTopLevelUIElement", None)
            if owner is not None or status not in (
                0, self._as.kAXErrorNoValue, self._as.kAXErrorAttributeUnsupported,
                self._as.kAXErrorFailure,
            ):
                return False
        direct = attr(binding.window, "AXChildren") or []
        if [e for e in direct if attr(e, "AXRole") == "AXMenu"] != [menu]:
            return False
        focus = self.focus_token()
        if not owns(focus, "AXMenuItem"):
            return False
        proxy = attr(focus, "AXParent")
        button = attr(proxy, "AXParent")
        if (not owns(proxy, "AXMenu") or not owns(button, "AXPopUpButton")
                or not attr(button, "AXExpanded") or not self._enabled(button)
                or proxy not in (attr(button, "AXChildren") or [])
                or any(attr(e, "AXWindow") != binding.window for e in (focus, proxy, button))):
            return False
        items = attr(menu, "AXChildren") or []
        options = attr(proxy, "AXChildren") or []
        if (item not in items or focus not in options or len(items) != len(options)
                or not 1 <= len(items) <= 200):
            return False
        # Compare *all* options, in order. The popup may have moved since lookup.
        if not all(
            owns(a, "AXMenuItem") and owns(b, "AXMenuItem")
            and attr(a, "AXParent") == menu and attr(b, "AXParent") == proxy
            and attr(a, "AXTitle") and attr(a, "AXTitle") == attr(b, "AXValue")
            for a, b in zip(items, options)
        ):
            return False
        x, y = point
        for e in (item, menu, binding.window):
            l, t, w, h = self._bounds(e)
            if not (l <= x < l + w and t <= y < t + h):
                return False
        l, t, w, h = self._bounds(button)
        mx, my, mw, mh = self._bounds(menu)
        return (min(w, h) > 0 and l < mx + mw and l + w > mx
                and t <= my + mh and t + h >= my and self.focus_token() == focus)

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
        if self._on_sheet(self._window) and (err or not self._sheet_member(hit, self._window)):
            raise RuntimeError("Target is outside the attached sheet or covered.")
        if err or hit is None or (
            hit != self._window
            and self._attr(hit, self._as.kAXWindowAttribute) != self._window
            and self._attr(hit, self._as.kAXTopLevelUIElementAttribute) != self._window
            and not self._popup_item(hit, point)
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

    def point_labels(self, point):
        """Check the hit and its native ancestors, including an enclosing button."""
        hit = self._hit(point)
        labels = []
        for _ in range(12):
            if hit is None or hit == self._window:
                break
            role = self._attr(hit, self._as.kAXRoleAttribute, strict=True)
            if self._secure(hit) or not self._enabled(hit):
                raise TargetUnavailable("Protected or disabled image target.")
            if role in _INTERACTIVE or role == "AXStaticText":
                labels.append(self._label(hit, role))
            hit = self._attr(hit, self._as.kAXParentAttribute, strict=True)
        if self._on_sheet(self._window) and not any(labels):
            raise TargetUnavailable("Unidentified sheet target. Inspect the current options.")
        return tuple(labels)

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
        end = x, y
        self.check_points([end])
        self._check_stop()
        if not self.paced:
            gui.moveTo(x, y)
            return
        previous = self.position()
        focus = self.focus_token()
        bounds = self._bounds(self._window)
        start = time.monotonic()
        for elapsed, point in trajectory(previous, end, bounds):
            self._pause(start + elapsed - time.monotonic())
            self.check_foreground()
            if (
                self.focus_token() != focus or self._bounds(self._window) != bounds
                or self.position() != previous
            ):
                raise TargetUnavailable("Pointer, window or focus changed during movement. No click.")
            self._check_stop()
            # Keep PyAutoGUI's corner fail-safe, skip only its per-call 50 ms pause.
            gui.moveTo(*point, _pause=False)
            previous = point
        self.check_points([end])
        if self.focus_token() != focus or self._bounds(self._window) != bounds or self.position() != end:
            raise TargetUnavailable("Pointer or focus changed at landing. No click.")
        self._check_stop()

    def position(self):
        return tuple(self._gui.position())

    def click_current(self, button="left"):
        point = self.position()
        self.check_points([point])
        self._check_stop()
        if self.position() != point:
            raise RuntimeError("Pointer moved. No click.")
        self._gui.click(button=button)

    def drag_current(self, end, *, verify):
        """One left drag in the selected document. Never carry a press across MCP calls."""
        from AppKit import NSEvent

        api, binding = self._as, self._binding
        if not isinstance(binding, _WindowBinding) or self._window != binding.window:
            raise TargetUnavailable("Select a document with switch_app before dragging.")

        def event(kind, point):
            ev = api.CGEventCreateMouseEvent(None, kind, point, api.kCGMouseButtonLeft)
            if ev is None:
                raise RuntimeError("Could not construct mouse event.")
            api.CGEventSetFlags(ev, 0)
            return ev

        def check_point(point):
            x, y, w, h = bounds
            if not (x <= point[0] < x + w and y <= point[1] < y + h):
                raise RuntimeError("Drag leaves the selected window.")
            hit = self._hit(point)
            if (hit != binding.window and self._attr(hit, "AXWindow") != binding.window
                    and self._attr(hit, "AXTopLevelUIElement") != binding.window):
                raise RuntimeError("Drag path crosses a separate popup.")

        def guard(previous, point, holding):
            self._check_stop()
            # A press can focus the canvas and change the element under it.
            # Keep checking the document, geometry and actual hit window.
            self.check_foreground()
            if (self._binding is not binding or self._window != binding.window
                    or self._bounds(binding.window) != bounds):
                raise RuntimeError("Drag window changed.")
            if not holding and self.focus_token() != focus:
                raise RuntimeError("Focus changed before drag.")
            check_point(point)
            self._gui.failSafeCheck()
            buttons = NSEvent.pressedMouseButtons()
            if buttons & ~(1 if holding else 0) or self.position() != previous:
                raise InterruptedError("Pointer activity during drag.")
            self._check_stop()

        try:
            self._check_stop()
            start, bounds = self.position(), self._bounds(binding.window)
            focus = self.focus_token()
            end = tuple(end)
            if max(abs(a - b) for a, b in zip(start, end, strict=True)) < 6:
                raise TargetUnavailable("Drag too short to distinguish from a click.")
            path = list(trajectory(start, end, bounds))
            guard(start, start, False)
            for _, point in path:
                self._check_stop()
                check_point(point)
            # Reserve a release even if event creation later fails mid-gesture.
            up = event(api.kCGEventLeftMouseUp, start)
            verify()
            check_point(end)
            guard(start, start, False)
            down = event(api.kCGEventLeftMouseDown, start)
        except InterruptedError:
            raise
        except Exception as exc:
            raise TargetUnavailable(f"{exc} No drag started.") from exc

        previous = start
        try:
            try:
                api.CGEventPost(api.kCGHIDEventTap, down)
                self._pause(0.045)
                began = time.monotonic()
                for elapsed, point in path:
                    # Allow WindowServer to publish each move even on a slow AX server.
                    self._pause(max(0.01, began + elapsed - time.monotonic()))
                    guard(previous, point, True)
                    move = event(api.kCGEventLeftMouseDragged, point)
                    api.CGEventPost(api.kCGHIDEventTap, move)
                    previous = point
                self._pause(0.045)
                guard(previous, end, True)
            finally:
                # Never drag back to the planned destination on interruption.
                release_at = previous
                try:
                    release_at = self.position()
                finally:
                    try:
                        api.CGEventSetLocation(up, release_at)
                        api.CGEventSetTimestamp(up, time.monotonic_ns())
                    finally:
                        api.CGEventPost(api.kCGHIDEventTap, up)
        except Exception as exc:
            failure = InterruptedError if isinstance(exc, InterruptedError) else RuntimeError
            raise failure(
                f"Drag may be partial. Inspect the original window. Do not replay. {exc}"
            ) from exc

    def click(self, x: int, y: int) -> None:
        self.move_to(x, y)
        if self.position() != (x, y):
            raise RuntimeError("Pointer moved. No click.")
        self.click_current()

    def _selection(self, control) -> tuple[int, int] | None:
        """AX reports UTF-16 offsets. Never read selected text to track the caret."""
        api = self._as
        value = self._attr(control, api.kAXSelectedTextRangeAttribute)
        if value is None:
            return None
        ok, span = api.AXValueGetValue(value, api.kAXValueCFRangeType, None)
        if ok and span[0] >= 0 and span[1] >= 0:
            return int(span[0]), int(span[1])
        return None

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

    @staticmethod
    def _selection_sides(before, selection):
        """Split at AX's UTF-16 offsets, before doing any newline normalization."""
        if before is None or selection is None:
            return None
        start, length = selection
        end = start + length
        try:
            raw = before.encode("utf-16-le")
            if 0 <= start <= end <= len(raw) // 2:
                return raw[:2 * start].decode("utf-16-le"), raw[2 * end:].decode("utf-16-le")
        except UnicodeError:
            pass  # A range bisecting a surrogate pair is not a usable selection.
        raise TargetUnavailable("Invalid text selection. Observe the insertion point again.")

    class _InterruptedInput:
        """Short-lived, local comparison data. Keep neither the draft nor the request."""

        def __init__(self, window, control, before, sides, text):
            from hashlib import blake2s
            from secrets import token_bytes

            self.expires = time.monotonic() + 120
            self.window, self.control = window, control
            self._seed = blake2s(key=token_bytes(32))
            left, right = sides
            self.start, self.tail = len(left), len(right)
            self.surroundings = self.digest(left + right)
            self.original = self.digest(before)
            self.request = self.digest(text)
            self.total = len(text)
            # AX readback itself is capped at 8192 characters. Hash in linear time.
            self.prefixes = []
            running = self._seed.copy()
            for char in text[:8192]:
                running.update(char.encode())
                self.prefixes.append(running.digest())

        def digest(self, value):
            current = self._seed.copy()
            current.update(value.encode())
            return current.digest()

        def confirmed(self, value, caret):
            if value is None or caret is None or self.digest(value) == self.original:
                return None
            end = len(value) - self.tail
            if end <= self.start or caret != (len(value[:end].encode("utf-16-le")) // 2, 0):
                return None
            if self.digest(value[:self.start] + value[end:]) != self.surroundings:
                return None
            inserted = normalize_lines(value[self.start:end])
            count = len(inserted)
            if count <= len(self.prefixes) and self.digest(inserted) == self.prefixes[count - 1]:
                return count
            return None

    def _active_interruption(self):
        pending = self._interrupted_input
        if pending is not None and time.monotonic() >= pending.expires:
            self._interrupted_input = None
            return None
        return pending

    def recovery_hint(self) -> str:
        """Only report an edit on the original, currently focused AX field and window."""
        pending = self._active_interruption()
        if pending is None:
            return ""
        control = pending.control

        def same_target():
            return (
                self._focused_window() == pending.window
                and self.focus_token() == control
                and (self._on_sheet(pending.window)
                     or self._attr(control, self._as.kAXWindowAttribute) == pending.window)
                and self._focus_in_window(control, pending.window)
                and self._attr(control, self._as.kAXRoleAttribute) in _TEXT
                and self._enabled(control) and not self._secure(control)
            )

        try:
            if not same_target():
                return ""
            caret = self._selection(control)
            value = self._field_text(control)
            stable = caret == self._selection(control)
            if not same_target() or self._active_interruption() is not pending:
                return ""
            count = pending.confirmed(value, caret) if stable else None
        except (RuntimeError, OSError, self._objc_error, LookupError, ValueError, TypeError):
            return ""  # A defunct or inaccessible AX handle cannot establish identity.
        if count is None:
            return "READBACK: unconfirmed. Inspect the field and caret. Do not replay."
        if count == pending.total:
            return f"READBACK: all {count}/{count} Unicode code points confirmed. Do not retype."
        return (
            f"READBACK: confirmed prefix {count}/{pending.total} Unicode code points. "
            "Do not replay. Verify the remaining suffix before typing."
        )

    def _readback(self, control, text, before, replace, *, sides=None):
        for delay in (0.03, 0.08, 0.16):
            self._pause(delay)
            self.check_foreground()
            after = self._field_text(control)
            if not matches_edit(before, after, text, replace):
                continue
            if sides is not None:
                left, right = sides
                end = len(after) - len(right)
                if (
                    end <= len(left) or not after.startswith(left) or not after.endswith(right)
                    or normalize_lines(after[len(left):end]) != text
                    or self.focus_token() != control
                    or self._selection(control) != (len(after[:end].encode("utf-16-le")) // 2, 0)
                ):
                    continue
            return "verified by field readback"
        # Replacement needs only the final value. Insertion also needs a baseline.
        if after is None or (not replace and before is None):
            return "input sent, readback unconfirmed. Inspect the field. Do not replay."
        if replace:
            raise RuntimeError("Field readback mismatch after replacement. Do not replay.")
        if normalize_lines(before) == normalize_lines(after):
            # Replacing a selection with identical text leaves no observable change.
            raise RuntimeError("Field readback unchanged. Insertion unverified.")
        raise RuntimeError("Field readback mismatch after insertion.")

    def _in_web_area(self, control):
        # Chromium may advertise writable AXSelectedText and accept a write
        # without moving the caret. Choose input transport before any edit.
        for _ in range(24):
            if control is None or control == self._window:
                break
            if self._attr(control, "AXRole") == "AXWebArea":
                return True
            control = self._attr(control, "AXParent")
        return False

    def type_text(self, text: str, element_id: str | None = None) -> str:
        control = self._element(element_id) if element_id else self.focus_token()
        if (
            control is None
            or control != self.focus_token()
            or self._attr(control, self._as.kAXRoleAttribute) not in _TEXT | {"AXComboBox"}
            or not self._enabled(control)
            or self._secure(control)
        ):
            raise TargetUnavailable("Expected a focused, non-secure field. Observe again.")
        text = normalize_lines(text)
        if not text:
            raise TargetUnavailable("Empty input. Selection left unchanged.")
        self.check_foreground()
        window = self._window
        pending = self._active_interruption()
        same_field = pending is not None and pending.window == window and pending.control == control
        if same_field and pending.digest(text) == pending.request:
            raise RuntimeError("Previous input may already be present. Read the field. Do not replay.")
        before = self._field_text(control)
        expected = self._selections.get(element_id)
        if expected is None:
            expected = self._selection(control)
        sides = self._selection_sides(before, expected)
        recoverable = (
            sides is not None
            and (self._on_sheet(window) or self._attr(control, self._as.kAXWindowAttribute) == window)
            and self._focus_in_window(control, window)
        )
        selected = self._as.kAXSelectedTextAttribute
        native = self._writable(control, selected) and not self._in_web_area(control)
        steps = typing_steps(text, paced=self.paced, native=native)
        completed = 0
        dispatching = False
        try:
            for delay, chunk in steps:
                self._pause(delay)
                self.check_foreground()
                if control != self.focus_token():
                    raise TargetUnavailable("Keyboard focus changed. Observe again.")
                if not self._enabled(control) or self._secure(control):
                    raise TargetUnavailable("Field unavailable or protected. Input blocked.")
                if expected is not None and self._selection(control) != expected:
                    raise TargetUnavailable("Text selection changed. Inspect the insertion point.")
                dispatching = True
                if native:
                    self._write(control, selected, chunk)
                else:
                    self._post_text(control, chunk)
                completed += 1
                dispatching = False
                if expected is not None:
                    expected = (expected[0] + len(chunk.encode("utf-16-le")) // 2, 0)
                if not native and not self.paced:
                    # Count both posted events before this interruptible pause.
                    self._pause(0.01)
            feedback = self._readback(control, text, before, False, sides=sides)
            if same_field:
                self._interrupted_input = None
            method = "AX" if native else "Quartz"
            unit = "step" if completed == 1 else "steps"
            return f"{feedback} ({method}, {completed} input {unit})"
        except (RuntimeError, OSError, self._objc_error) as exc:
            # AX can accept an edit even if the first write times out.
            if not completed and (
                not dispatching or isinstance(exc, (TargetUnavailable, InterruptedError))
            ):
                raise
            if recoverable:
                self._interrupted_input = self._InterruptedInput(window, control, before, sides, text)
            # Native exception details can contain the argument passed to the editor.
            reason = "AX operation failed." if isinstance(exc, self._objc_error) else str(exc)
            if not completed:
                raise RuntimeError(f"First input outcome unknown. Do not replay. {reason}") from exc
            # TargetUnavailable means "nothing executed" to Agent.perform.
            # Never suggest replaying a prefix that has already been sent.
            failure = InterruptedError if isinstance(exc, InterruptedError) else RuntimeError
            raise failure(
                f"Sent {completed}/{len(steps)} input steps. Inspect before continuing. "
                f"Do not replay. {reason}"
            ) from exc

    def _post_text(self, control, chunk):
        # Quartz takes UTF-16 code units. Finish a down/up pair before stopping.
        api = self._as
        units = len(chunk.encode("utf-16-le")) // 2
        down = api.CGEventCreateKeyboardEvent(None, 0, True)
        up = api.CGEventCreateKeyboardEvent(None, 0, False)
        if down is None or up is None:
            raise RuntimeError("Could not construct Unicode input. Inspect the field.")
        for event in (down, up):
            # A previous shortcut must not turn literal text into a command.
            api.CGEventSetFlags(event, 0)
            api.CGEventKeyboardSetUnicodeString(event, units, chunk)
        self._gui.failSafeCheck()
        self.check_foreground()
        if control != self.focus_token() or self._secure(control):
            raise TargetUnavailable("Keyboard focus changed or field became protected.")
        self._check_stop()
        api.CGEventPost(api.kCGHIDEventTap, down)
        api.CGEventPost(api.kCGHIDEventTap, up)

    def guard_sheet_action(self, action, *, batch, frame, force=False):
        if not self._on_sheet(self._window):
            return
        if action.kind in ("invoke_element", "click"):
            if action.kind == "invoke_element":
                control = self._element(action.element_id)
                role = self._elements[action.element_id][1]
                labels = [self._label(control, role)]
                if role in ("AXButton", "AXCheckBox", "AXRadioButton") and not any(labels):
                    raise TargetUnavailable("Unidentified sheet control. Check its visible label.")
            else:
                labels = self.point_labels((action.x, action.y)) if frame else []
            if not force and any(
                name.casefold().strip().rstrip("….") in {
                    "replace", "替换", "don't save", "don’t save", "不存储", "不保存",
                }
                for name in labels
            ):
                raise PermissionError("blocked by safety policy: confirm overwriting or losing edits")
        # Return, Space or a shortcut could activate an unrelated default
        # button. A sequence could continue on the next sheet. Keep explicit
        # single controls and model-selected points with native label checks.
        if (
            batch or action.kind == "key" or action.gesture not in (None, "left")
            or (action.kind == "click" and not frame)
            or (action.kind == "type" and any(c in action.text for c in "\r\n\t"))
        ):
            raise TargetUnavailable(
                "Attached sheet. Inspect its current options and choose one explicit control."
            )

    def check_batch_window(self):
        """Require a selected, unobstructed document, never a sheet or popup."""
        self.check_foreground()
        if not isinstance(self._binding, _WindowBinding) or self._window != self._binding.window:
            raise TargetUnavailable("Select the document with switch_app. Use single actions on dialogs.")
        from AppKit import NSEvent

        if NSEvent.pressedMouseButtons():
            raise InterruptedError("Mouse button held. Wait for the user.")

    def require_key_focus(self):
        """An MCP key must refer to a stable focus from a real observation."""
        if self._observed_focus is None or self.focus_token() != self._observed_focus:
            raise TargetUnavailable(
                "Keyboard focus needs a fresh observation. No key sent. "
                "Check the fresh focus below or use observe(mode='tree')."
            )
        self.check_foreground()

    def press(self, keys: list[str]) -> None:
        if isinstance(keys, str):
            raise TypeError("press expects a list of key names, e.g. ['enter']; got a bare string")
        self.check_foreground()
        if self._on_sheet(self._window):
            raise TargetUnavailable("Use an explicit control in this sheet. No key pressed.")
        focus = self.focus_token()
        if focus is None or (self._observed_focus is not None and self._observed_focus != focus):
            raise TargetUnavailable("Keyboard focus changed. No key pressed.")

        def verify_key():
            self.check_foreground()
            if self.focus_token() != focus or self._secure(focus):
                raise TargetUnavailable("Keyboard focus changed or protected. No key pressed.")
            self._check_stop()

        keys = [_KEY_ALIASES.get(k, k) for k in keys]
        gui = self._gui
        if not keys or not all(gui.isValidKey(k) for k in keys):
            raise TargetUnavailable("Unknown keyboard key. No keys pressed.")
        if len(keys) == 1 and keys[0] != "tab":
            verify_key()
            gui.press(keys[0])
            return

        # Posting separate modifier-down events via PyAutoGUI sometimes sent
        # a literal "a" from the embedded app. Bind flags directly to the key
        # pair, without leaving a physical modifier held across dispatches.
        api = self._as
        masks = {
            "command": api.kCGEventFlagMaskCommand,
            "ctrl": api.kCGEventFlagMaskControl,
            "alt": api.kCGEventFlagMaskAlternate,
            "shift": api.kCGEventFlagMaskShift,
        }
        main = [k for k in keys if k not in masks]
        if len(main) != 1:
            raise TargetUnavailable("A shortcut requires one non-modifier key.")
        key = main[0]
        code = gui.platformModule.keyboardMapping.get(key.lower())
        if not isinstance(code, int):
            raise TargetUnavailable("Unsupported shortcut key. No keys pressed.")
        flags = masks["shift"] if gui.isShiftCharacter(key) else 0
        for modifier in keys:
            flags |= masks.get(modifier, 0)
        pair = [api.CGEventCreateKeyboardEvent(None, code, down) for down in (True, False)]
        if any(event is None for event in pair):
            raise TargetUnavailable("Could not construct shortcut. No keys pressed.")
        api.CGEventSetFlags(pair[0], flags)
        api.CGEventSetFlags(pair[1], 0)
        gui.failSafeCheck()
        verify_key()
        for event in pair:
            api.CGEventPost(api.kCGHIDEventTap, event)
        self._pause(0.05)

    def scroll_target(self, action, view, observation):
        from ..targeting import _visual_point

        point = action.x, action.y

        def verify_target():
            if action.element_id:
                actual = self.control_point(action.element_id, point)
            else:
                hits = [t for t in observation.targets
                        if t.center == point and t.label == action.target]
                if len(hits) != 1:
                    raise TargetUnavailable("No unique observed scroll target.")
                actual = _visual_point(view, hits[0])
            if actual != point:
                raise TargetUnavailable("Scroll target moved. No scroll.")

        self.scroll(*point, action.amount, verify=verify_target)

    def scroll(self, x: int, y: int, amount: int, *, verify=None) -> None:
        point = x, y
        try:
            identity = self.pointer_identity(point)
            if verify:
                verify()
            self.move_to(x, y)
            if verify:
                verify()
            if self.pointer_identity(point) != identity or self.position() != point:
                raise TargetUnavailable("Pointer, target or focus changed. No scroll.")
            self._check_stop()
        except (InterruptedError, TargetUnavailable):
            raise
        except RuntimeError as exc:
            raise TargetUnavailable(f"{exc} No scroll sent.") from exc
        # An error from the actual wheel event is ambiguous. Never replay it.
        self._gui.scroll(-amount)
