"""Select a local file in Explorer without executing it or invoking a command line."""

from __future__ import annotations

import ctypes
import ntpath
import re
import time
from itertools import islice
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32file
import win32gui
import win32process
from comtypes import COMError
from win32com.client import Dispatch

from .app_switch import ensure_in_work_area, visible_target

_ERRORS = (OSError, pywintypes.error, pywintypes.com_error, COMError, AttributeError, TypeError)
_SELECT_ONLY = 1 | 4 | 8 | 16  # SELECT, DESELECTOTHERS, ENSUREVISIBLE, FOCUSED


def _local_file(raw: str) -> Path:
    # Validate the literal form before any file lookup. In particular reject UNC,
    # NT device paths, ADS, shell namespaces and drive-relative paths.
    if not re.fullmatch(r'[A-Za-z]:[\\/][^:*?"<>|\x00-\x1f]+', raw):
        raise ValueError("Expected an absolute local drive path")
    parts = re.split(r"[\\/]", raw[3:])
    if any(
        not part
        or part.endswith((" ", "."))
        or re.fullmatch(r"(?i)(CON|AUX|NUL|PRN|COM[0-9¹²³]|LPT[0-9¹²³]) *(?:\..*)?", part)
        for part in parts
    ):
        raise ValueError("Unsupported or ambiguous path")
    path = Path(raw)
    if path.suffix.casefold() in {
        ".lnk",
        ".url",
        ".website",
        ".library-ms",
        ".search-ms",
        ".scf",
        ".appref-ms",
    }:
        raise ValueError("Shell shortcuts and virtual folders are not supported")
    if win32file.GetDriveType(path.anchor) not in {
        win32file.DRIVE_FIXED,
        win32file.DRIVE_REMOVABLE,
        win32file.DRIVE_RAMDISK,
    }:
        raise ValueError("Only local physical drives are supported")
    # Check each component in order before touching the next, so a junction or
    # symbolic link cannot silently redirect a local path to a network share.
    p = Path(path.anchor)
    for part in parts:
        p = p / part
        try:
            attrs = win32api.GetFileAttributes(str(p))
        except (pywintypes.error, OSError) as exc:
            raise ValueError("File is unavailable or does not exist") from exc
        if attrs & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("Reparse points are not supported")
    if not path.is_file():
        raise ValueError("Expected an existing regular file")
    return path


def _open_selection(path: Path):
    # With cidl=0 the PIDL names the file itself. Explorer opens its parent
    # and selects the file. Never call ShellExecute or a file's default verb.
    shell = ctypes.OleDLL("shell32")
    pidl = ctypes.c_void_p()
    try:
        shell.SHParseDisplayName(ctypes.c_wchar_p(str(path)), None, ctypes.byref(pidl), 0, None)
        if not pidl.value:
            raise OSError("Cannot resolve the local file")
        shell.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
    finally:
        if pidl.value:
            ctypes.windll.ole32.CoTaskMemFree(pidl)


def _same(actual, expected):
    return ntpath.normcase(ntpath.normpath(str(actual))) == ntpath.normcase(str(expected))


def _folders(shell, path, *, only_hwnd=None):
    """Only inspect shell folder paths. Do not read files or navigate existing tabs."""
    found = []
    for window in islice(shell.Windows(), 80):
        try:
            hwnd = int(window.HWND)
            if only_hwnd is not None and hwnd != only_hwnd:
                continue
            if not win32gui.IsWindowVisible(hwnd) or win32gui.GetClassName(hwnd) not in (
                "CabinetWClass",
                "ExploreWClass",
            ):
                continue
            view = window.Document
            if _same(view.Folder.Self.Path, path.parent):
                found.append((hwnd, view))
        except _ERRORS:
            continue
    return found


def _selected(view, path):
    items = view.SelectedItems()
    return (
        items.Count == 1
        and _same(items.Item(0).Path, path)
        and _same(view.Folder.Self.Path, path.parent)
    )


def _bring_forward(backend, hwnd):
    """Request focus for an already matched Explorer handle, without sending keys."""
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    ensure_in_work_area(hwnd)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        pass
    if win32gui.GetForegroundWindow() != hwnd:
        control = backend._auto.ControlFromHandle(hwnd)
        if control is not None:
            control.SetFocus()


def _row_at(auto, point, identity):
    hit = auto.ControlFromPoint(*point)
    for _ in range(8):
        if hit is None:
            break
        if tuple(hit.GetRuntimeId() or ()) == identity:
            return True
        hit = hit.GetParentControl()
    return False


def _item_center(auto, hwnd, file):
    """Only return a point that still hits the selected row of this Explorer."""
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    names = {file.name.casefold(), file.stem.casefold()}
    root = auto.ControlFromHandle(hwnd)

    def candidates():
        focused = auto.GetFocusedControl()
        if focused is not None:
            yield focused
        for ctrl, _ in islice(auto.WalkControl(root, maxDepth=18), 450):
            if ctrl.ControlTypeName in ("ListItemControl", "DataItemControl"):
                yield ctrl
            elif ctrl.ControlTypeName in ("ListControl", "DataGridControl"):
                selection = ctrl.GetPattern(auto.PatternId.SelectionPattern)
                if selection:
                    selected = selection.GetSelection()
                    if len(selected) == 1:
                        yield selected[0]

    for item in candidates():
        if (
            item.ControlTypeName not in ("ListItemControl", "DataItemControl")
            or item.ProcessId != pid
            or item.IsOffscreen
            or not item.IsEnabled
            or item.Name.casefold() not in names
        ):
            continue
        selection = item.GetPattern(auto.PatternId.SelectionItemPattern)
        identity = tuple(item.GetRuntimeId() or ())
        if not selection or not selection.IsSelected or not identity:
            continue
        rect = item.BoundingRectangle
        if rect.right <= rect.left or rect.bottom <= rect.top:
            continue
        points = [((rect.right + rect.left) // 2, (rect.bottom + rect.top) // 2)]
        # Wide Details rows can have empty space beyond the filename. Prefer
        # the name cell when available, while verifying the enclosing row.
        for child, _ in islice(auto.WalkControl(item, maxDepth=2), 16):
            if not child.IsOffscreen and child.Name.casefold() in names:
                label = child.BoundingRectangle
                points.insert(0, ((label.left + label.right) // 2, (label.top + label.bottom) // 2))
                break
        for pt in points:
            hit = win32gui.WindowFromPoint(pt)
            if (
                hit
                and win32gui.GetAncestor(hit, win32con.GA_ROOT) == hwnd
                and _row_at(auto, pt, identity)
                and selection.IsSelected
            ):
                return pt
    return None


def selected_file(backend, path: str) -> tuple[int, int]:
    """Verify an existing selection without changing the active window, tab, or selection."""
    target = _local_file(path)
    try:
        hwnd = win32gui.GetForegroundWindow()
        if (
            not hwnd
            or win32gui.GetClassName(hwnd) not in ("CabinetWClass", "ExploreWClass")
            or not visible_target(hwnd)
        ):
            raise RuntimeError("Explorer must already be visible and in the foreground.")
        owner = win32process.GetWindowThreadProcessId(hwnd)
        binding = getattr(backend, "binding", None)
        if binding and binding != (hwnd, owner[1]):
            raise RuntimeError("Foreground Explorer does not match the pinned window.")
        backend.check_access("read", hwnd)
        views = _folders(Dispatch("Shell.Application"), target, only_hwnd=hwnd)
        if len(views) != 1 or not _selected(views[0][1], target):
            raise RuntimeError("Expected exactly one matching folder and one selected file.")
        center = _item_center(backend._auto, hwnd, target)
        if (
            center is None
            or not _selected(views[0][1], target)
            or center != _item_center(backend._auto, hwnd, target)
            or win32process.GetWindowThreadProcessId(hwnd) != owner
            or not visible_target(hwnd)
        ):
            raise RuntimeError("File selection changed, moved or is occluded. Do not drag.")
        return center
    except (PermissionError, InterruptedError):
        raise
    except _ERRORS as exc:
        raise RuntimeError("Explorer selection is unavailable. Do not drag.") from exc


def reveal_file(backend, path: str, *, guard=None) -> str:
    """Show the containing folder, require one selected path, return screen pixels."""
    target = _local_file(path)
    check = guard or (lambda: None)
    check()
    shell_hwnd = win32gui.FindWindow("Shell_TrayWnd", None)
    if not shell_hwnd:
        raise RuntimeError("Explorer shell unavailable")
    backend.check_access("read", shell_hwnd)
    backend.check_access("control", shell_hwnd)
    check()
    shell = Dispatch("Shell.Application")
    existing = _folders(shell, target)
    active = win32gui.GetForegroundWindow()
    visible = [entry for entry in existing if entry[0] == active]
    if len(visible) == 1 or len(existing) == 1:
        hwnd, view = (visible or existing)[0]
        backend.check_access("read", hwnd)
        backend.check_access("control", hwnd)
        check()
        if hwnd != active:
            if win32gui.GetForegroundWindow() != active:
                return "NOT EXECUTED: user changed foreground during lookup."
            _bring_forward(backend, hwnd)
            time.sleep(0.15)
            check()
        item = view.Folder.ParseName(target.name)
        if (
            not item
            or not _same(item.Path, target)
            or win32gui.GetForegroundWindow() != hwnd
            or not _same(view.Folder.Self.Path, target.parent)
        ):
            return "NOT EXECUTED: Explorer changed during lookup."
        view.SelectItem(item, _SELECT_ONLY)
    else:
        # The shell reuses a suitable Explorer view or opens a new one.
        _open_selection(target)

    deadline = time.monotonic() + 6
    refocus = not existing
    while time.monotonic() < deadline:
        check()
        try:
            hwnd = win32gui.GetForegroundWindow()
            if refocus and hwnd == active:
                opened = [h for h, view in _folders(shell, target) if _selected(view, target)]
                if len(opened) == 1:
                    refocus = False
                    backend.check_access("control", opened[0])
                    check()
                    if win32gui.GetForegroundWindow() == active:
                        _bring_forward(backend, opened[0])
            if hwnd and win32gui.GetClassName(hwnd) in ("CabinetWClass", "ExploreWClass"):
                backend.check_access("read", hwnd)
                views = [
                    view
                    for h, view in _folders(shell, target)
                    if h == hwnd and _selected(view, target)
                ]
                if len(views) == 1 and visible_target(hwnd):
                    check()
                    center = _item_center(backend._auto, hwnd, target)
                    if center and _selected(views[0], target) and visible_target(hwnd):
                        title = win32gui.GetWindowText(hwnd)
                        backend.bind_current(title)
                        if backend.binding[0] != hwnd:
                            backend.release_binding()
                            return "UNVERIFIED: Explorer focus changed. Do not drag."
                        return f"Explorer selected: {target.name} | window={title} | center={center} (physical screen pixels)"
        except _ERRORS as exc:
            if isinstance(exc, (PermissionError, InterruptedError)):
                raise
            # A new shell view may not yet have a document or a populated UIA list.
        time.sleep(0.12)
    return "UNVERIFIED: no unique, visible selection with a matching Explorer path and UIA hit. Do not drag."
