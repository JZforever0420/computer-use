"""Bounded, non-activating UI Automation for one caller-selected Windows window.

No mouse, keystroke, clipboard, window activation, or foreground snapshot changes.
A provider is free to make its own UI visible after a native invocation.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import win32gui
from comtypes import COMError

from .app_switch import _describe
from .models import Action
from .safety import RiskLevel, SafetyPolicy

_NODE_LIMIT = 400
_DEPTH_LIMIT = 14
_MATCH_LIMIT = 32
_TIMEOUT = 3.0
_ERRORS = (COMError, OSError, win32gui.error, AttributeError, ValueError, TypeError, LookupError)


@dataclass(frozen=True)
class _Identity:
    role: str
    name: str
    automation_id: str
    runtime_id: tuple[int, ...]


def _eligible(control, pid):
    # In particular, don't inspect the names, children or patterns of password fields.
    return (
        control.ProcessId == pid
        and not control.IsPassword
        and control.IsEnabled
        and not control.IsOffscreen
    )


def _identity(control):
    return _Identity(
        control.ControlTypeName,
        (control.Name or "").strip(),
        (control.AutomationId or "").strip(),
        tuple(control.GetRuntimeId() or ()),
    )


def _inside(control, root_id, pid):
    for _ in range(_DEPTH_LIMIT + 1):
        if control is None or not _eligible(control, pid):
            return False
        if tuple(control.GetRuntimeId() or ()) == root_id:
            return True
        control = control.GetParentControl()
    return False


def _walk(root, pid):
    """Enumerate one sibling at a time. A provider's GetChildren can itself be unbounded."""
    deadline = time.monotonic() + _TIMEOUT
    remaining = _NODE_LIMIT

    def visit(parent, depth):
        nonlocal remaining
        control = parent.GetFirstChildControl()
        while control is not None:
            if depth > _DEPTH_LIMIT or remaining <= 0 or time.monotonic() > deadline:
                raise TimeoutError("UIA tree exceeded traversal budget")
            remaining -= 1
            if _eligible(control, pid):
                yield control
                yield from visit(control, depth + 1)
            control = control.GetNextSiblingControl()

    yield from visit(root, 1)


def _describe_control(control, identity, auto, include_value):
    role = identity.role.removesuffix("Control")
    fields = [role, " ".join(identity.name.split())[:90]]
    if identity.automation_id:
        fields.append("#" + " ".join(identity.automation_id.split())[:72])
    if include_value and identity.role == "EditControl" and not control.IsPassword:
        pattern = control.GetPattern(auto.PatternId.ValuePattern)
        if pattern is not None and isinstance(value := pattern.Value, str):
            fields.append(f"value={' '.join(value.split())[:100]!r}")
    return " ".join(fields)


def background_controls(
    backend, hwnd: int, *, query: str, action: str = "read", text: str = "", guard=None
) -> str:
    """Read labels by substring. Mutations require one exact label or #AutomationId."""
    if action not in {"read", "invoke", "set_value"}:
        raise ValueError("Expected read, invoke or set_value")
    query = query.strip()
    if (action != "read" and not query) or query == "#":
        raise ValueError("Supply a non-empty exact control name or #AutomationId")
    if len(query) > 256 or len(text) > 8192:
        raise ValueError("Query or value exceeds the background operation limit")
    if not hwnd:
        raise ValueError("Supply a valid target window")
    try:
        selected = _describe(hwnd)
    except _ERRORS:
        return "NOT EXECUTED: the selected window closed."
    backend.check_access("read", hwnd)
    auto = backend._auto
    needle = query.casefold()
    editing = action != "read"
    rows = []
    match = None
    try:
        if selected != _describe(hwnd):
            return "NOT EXECUTED: selected window changed."
        root = auto.ControlFromHandle(hwnd)
        if not root or root.NativeWindowHandle != hwnd or not _eligible(root, selected.pid):
            return "NOT EXECUTED: selected window is unavailable or disabled."
        root_id = tuple(root.GetRuntimeId() or ())
        if not root_id:
            return "NOT EXECUTED: window identity unavailable."
        for control in _walk(root, selected.pid):
            ident = _identity(control)
            if needle.startswith("#"):
                found = ident.automation_id.casefold() == needle[1:]
            else:
                label = ident.name.casefold()
                found = label == needle if editing else needle in label
            if not found or not (ident.name or ident.automation_id):
                continue
            if not editing:
                if len(rows) >= _MATCH_LIMIT:
                    rows.append("… refine the query")
                    break
                rows.append(_describe_control(control, ident, auto, bool(query)))
                continue
            if action == "set_value" and ident.role not in (
                "EditControl",
                "ComboBoxControl",
                "DocumentControl",
            ):
                continue
            pattern_id = (
                auto.PatternId.InvokePattern if action == "invoke" else auto.PatternId.ValuePattern
            )
            pattern = control.GetPattern(pattern_id)
            if pattern is None or (action == "set_value" and pattern.IsReadOnly):
                continue
            if match:
                return "NOT EXECUTED: multiple matching native controls. Select a unique #AutomationId."
            match = control, ident, pattern_id
        if selected != _describe(hwnd):
            return "NOT EXECUTED: selected window changed while reading."
    except TimeoutError:
        if not editing and rows:
            return "\n".join([*rows, "… incomplete UIA tree"])
        return "NOT EXECUTED: incomplete UIA tree. No action attempted."
    except _ERRORS:
        return "NOT EXECUTED: UIA content changed or is unavailable."
    if not editing:
        return "\n".join(rows) or "(no matching accessible controls)"
    if not match:
        return "NOT EXECUTED: no enabled, unprotected exact match supporting that native action."

    control, ident, pattern_id = match
    op = Action(
        kind="invoke_element" if action == "invoke" else "set_value",
        element_id="native",
        text=text if action == "set_value" else None,
    )
    assessment = SafetyPolicy().assess(op, element_name=ident.name + " " + ident.automation_id)
    if assessment.level == RiskLevel.HIGH:
        return "BLOCKED: safety policy requires foreground confirmation for this action."
    backend.check_access("control", hwnd)
    if action == "invoke" and hasattr(backend, "check_invoke"):
        try:
            backend.check_invoke(hwnd, ident.name, ident.automation_id)
        except PermissionError as exc:
            return f"BLOCKED: {exc}"
    try:
        if (
            not ident.runtime_id
            or _describe(hwnd) != selected
            or not _inside(control, root_id, selected.pid)
            or _identity(control) != ident
        ):
            return "NOT EXECUTED: the selected control or its window changed."
        pattern = control.GetPattern(pattern_id)
        if pattern is None or (action == "set_value" and pattern.IsReadOnly):
            return "NOT EXECUTED: native action no longer available."
    except _ERRORS:
        return "NOT EXECUTED: native control is no longer available."
    if guard is not None:
        guard()
    try:
        if action == "invoke":
            ok = pattern.Invoke(waitTime=0.05)
        else:
            ok = pattern.SetValue(text, waitTime=0.05)
        if not ok:
            return "UNVERIFIED: provider did not confirm. Check state before retrying."
        if action == "set_value":
            # Providers may return the old cached pattern until the next UI tick.
            # Poll the same control, with no repeat of the write.
            for delay in (0, 0.06, 0.14):
                if delay:
                    time.sleep(delay)
                if (
                    not _eligible(control, selected.pid)
                    or _identity(control) != ident
                    or _describe(hwnd) != selected
                ):
                    break
                fresh = control.GetPattern(pattern_id)
                if fresh is not None and fresh.Value == text:
                    return "executed: background set_value verified by native readback."
                native = getattr(backend, "_native_field_value", None)
                if native and native(control, owner=hwnd) == text:
                    return "executed: background set_value verified by native readback."
            return "UNVERIFIED: value readback did not match. Check state before retrying."
        return "executed: background invoke. Observe the resulting state."
    except _ERRORS:
        return "UNVERIFIED: provider disconnected. Check state before retrying."
