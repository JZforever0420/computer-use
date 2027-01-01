"""Windows discovery, activation and visibility checks without reading document bodies."""

from __future__ import annotations

import ctypes
import itertools
import os
import re
import time
import winreg
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import win32api
import win32con
import win32gui
import win32process
from comtypes import COMError

from .overlay import OVERLAY_TITLE

_UTILITIES = {
    "calculator": ("calc.exe", "calculatorapp.exe", "calculator.exe"),
    "notepad": ("notepad.exe",),
    "charmap": ("charmap.exe",),
    "paint": ("mspaint.exe",),
    "excel": ("excel.exe",),
    "powerpoint": ("powerpnt.exe",),
}
_ERRORS = (win32gui.error, OSError, COMError)


@dataclass(frozen=True)
class _Window:
    hwnd: int
    pid: int
    thread: int
    cls: str
    title: str


# Only the most recent list is addressable. Do not recycle IDs on refresh.
_ids = itertools.count(1)
_refs: dict[str, _Window] = {}


def _cloaked(hwnd: int) -> bool:
    value = ctypes.c_uint()
    status = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        ctypes.c_void_p(hwnd), 14, ctypes.byref(value), ctypes.sizeof(value)
    )
    return status == 0 and bool(value.value)


def foreground_diagnostic(hwnd: int) -> str:
    """Return 'visible' only for a foreground window passing hit tests."""
    try:
        if not hwnd or not win32gui.IsWindowVisible(hwnd):
            return "hidden"
        if win32gui.IsIconic(hwnd):
            return "minimized"
        if win32gui.GetForegroundWindow() != hwnd:
            return "background"
        if _cloaked(hwnd):
            return "cloaked"
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if right - left < 40 or bottom - top < 40:
            return "too small"
        for u, v in ((0.15, 0.12), (0.5, 0.12), (0.5, 0.5), (0.85, 0.88)):
            pos = round(left + u * (right - left)), round(top + v * (bottom - top))
            hit = win32gui.WindowFromPoint(pos)
            if not hit or win32gui.GetAncestor(hit, win32con.GA_ROOT) != hwnd:
                return "covered or off-screen"
        return "visible" if win32gui.GetForegroundWindow() == hwnd else "focus changed"
    except _ERRORS:
        return "unavailable"


def visible_target(hwnd: int) -> bool:
    return foreground_diagnostic(hwnd) == "visible"


def _describe(hwnd):
    thread, pid = win32process.GetWindowThreadProcessId(hwnd)
    return _Window(
        hwnd, pid, thread, win32gui.GetClassName(hwnd), win32gui.GetWindowText(hwnd).strip()
    )


def _windows(*, hidden=False):
    matches = []

    def collect(hwnd, _):
        try:
            if not hidden and (not win32gui.IsWindowVisible(hwnd) or _cloaked(hwnd)):
                return
            if win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOOLWINDOW:
                return
            w = _describe(hwnd)
            if (
                w.title
                and w.title != OVERLAY_TITLE
                and w.cls not in {"Progman", "WorkerW", "Shell_TrayWnd"}
            ):
                matches.append(w)
        except _ERRORS:
            return  # closed during enumeration

    win32gui.EnumWindows(collect, None)
    return matches


def list_windows(query: str = "") -> str:
    """Filter before assigning short refs. Enumerating never activates a window."""
    global _refs
    from .matching import fold, rank, similar_labels

    _refs = {}
    needle = fold(query)
    candidates = _windows()
    windows = [w for w in candidates if rank(w.title, needle) < 2]
    if needle and not windows:
        suggestions = similar_labels(needle, (w.title for w in candidates))
        if suggestions:
            return "windows 0/0. Similar titles only, verify before searching again: " + " / ".join(
                suggestions
            )
    windows.sort(key=lambda w: rank(w.title, needle))
    return _window_choices(windows)


def _window_choices(windows, *, retain=False):
    """Publish scoped choices without activating a candidate."""
    global _refs
    counts = Counter(w.title.casefold() for w in windows)
    refs = {}
    lines = []
    for w in windows[:40]:
        ref = f"w{next(_ids)}"
        state = foreground_diagnostic(w.hwnd)
        if counts[w.title.casefold()] > 1 and state != "minimized":
            try:
                x, y, *_ = win32gui.GetWindowRect(w.hwnd)
                state += f" at ({x},{y})"
            except _ERRORS:
                continue
        refs[ref] = w
        lines.append(f"{ref} [{state}] {' '.join(w.title.split())[:128]}")
    if retain:
        handles = {w.hwnd for w in refs.values()}
        _refs = {ref: w for ref, w in _refs.items() if w.hwnd not in handles}
        _refs.update(refs)
    else:
        _refs = refs
    return f"windows {len(lines)}/{len(windows)}\n" + "\n".join(lines)


def refreshed_ref(original: _Window) -> str:
    """Publish a new reference only after the same window has changed its title."""
    w = _describe(original.hwnd)
    if (w.pid, w.thread, w.cls) != (original.pid, original.thread, original.cls):
        raise RuntimeError("Window identity changed")
    if not w.title or not win32gui.IsWindowVisible(w.hwnd) or _cloaked(w.hwnd):
        raise RuntimeError("Window no longer visible")
    for old, candidate in list(_refs.items()):
        if candidate.hwnd == w.hwnd:
            del _refs[old]
    ref = f"w{next(_ids)}"
    _refs[ref] = w
    return ref


def active_ref(binding, title: str) -> str:
    """Name only the exact, already selected foreground window. Do not activate by substring."""
    if not binding:
        return ""
    try:
        hwnd, pid = binding
        item = _describe(hwnd)
        if item.pid != pid or item.title != title or not visible_target(hwnd):
            return ""
        ref = next((key for key, value in _refs.items() if value == item), None)
        ref = ref or refreshed_ref(item)
        if _refs.get(ref) == item and visible_target(hwnd) and _describe(hwnd) == item:
            return ref
    except (RuntimeError, *_ERRORS):
        return ""
    return ""


def owned_dialog_hint(owner: int, pid: int, hwnd: int) -> str:
    """Distinguish an owned modal from unrelated focus loss without adopting it."""
    if not hwnd or hwnd == owner:
        return ""
    try:
        if (
            win32gui.GetWindow(hwnd, win32con.GW_OWNER) != owner
            or win32gui.IsWindowEnabled(owner)
            or not visible_target(hwnd)
            or _describe(owner).pid != pid
        ):
            return ""
        popup = _describe(hwnd)
        if popup.pid != pid or not popup.title:
            return ""
        ref = next((key for key, candidate in _refs.items() if candidate == popup), None)
        ref = ref or refreshed_ref(popup)
        if _refs[ref] != popup or not visible_target(hwnd):
            return ""
        return (
            f" Owned dialog ref={ref} [{' '.join(popup.title.split())[:96]}]."
            " If expected and authorized, select the dialog explicitly."
        )
    except (RuntimeError, *_ERRORS):
        return ""


def changed_title_hint(ref: str) -> str:
    """Offer a new ref after a rename. Never silently follow the old ref."""
    old = _refs.get(ref.strip().casefold())
    if old is None:
        return ""
    try:
        if old.hwnd != win32gui.GetForegroundWindow() or not visible_target(old.hwnd):
            return ""
        now = _describe(old.hwnd)
        if old.title == now.title or (old.pid, old.thread, old.cls) != (
            now.pid,
            now.thread,
            now.cls,
        ):
            return ""
        fresh = refreshed_ref(now)
        if _refs[fresh] != now or not visible_target(now.hwnd):
            _refs.pop(fresh, None)
            return ""
        title = " ".join(now.title.split())[:128]
        return f"\nTitle changed in the same window. Current ref={fresh} [{title}]. Verify the document before further input."
    except (RuntimeError, *_ERRORS):
        return ""


def _same_title(a: str, b: str) -> bool:
    # UI providers can insert invisible zero-width word breaks in application names.
    def visible(text):
        return text.replace("\u200b", "").replace("\ufeff", "").strip().casefold()

    return bool(visible(a)) and visible(a) == visible(b)


def _lookup(title: str) -> _Window:
    key = title.strip().casefold()
    if not key:
        raise ValueError("Supply the exact window title or a current w-ref.")
    if re.fullmatch(r"w[0-9]+", key):
        w = _refs.get(key)
        try:
            if (
                w
                and _describe(w.hwnd) == w
                and win32gui.IsWindowVisible(w.hwnd)
                and not _cloaked(w.hwnd)
            ):
                return w
        except _ERRORS:
            pass
        raise ValueError("Stale window ref. List windows again.")
    matches = [w for w in _windows() if _same_title(w.title, key)]
    if len(matches) != 1:
        raise ValueError(f"Found {len(matches)} exact windows. List windows and choose one w-ref.")
    return matches[0]


def find_window(title: str) -> int:
    """Get the HWND of one exact visible title or valid ref, without focusing it."""
    return _lookup(title).hwnd


def resolve_title(title: str) -> str:
    """Resolve the title of the selected window; use activate's result after a localized launch."""
    return _lookup(title).title


def _registered_path(exe: str) -> Path | None:
    """Read only machine-wide registrations for a fixed local executable."""
    subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
    for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, subkey, 0, winreg.KEY_READ | view
            ) as key:
                value, kind = winreg.QueryValueEx(key, None)
                if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    continue
                candidate = Path(os.path.expandvars(value.strip().strip('"')))
                if (
                    candidate.is_absolute()
                    and re.fullmatch(r"[a-zA-Z]:", candidate.drive)
                    and candidate.name.casefold() == exe
                    and candidate.is_file()
                ):
                    return candidate
        except OSError:
            continue
    return None


def _paint_path():
    # Prefer the packaged alias on newer Windows versions with no System32 stub.
    registered = _registered_path("mspaint.exe")
    if registered:
        return registered
    if os.environ.get("LOCALAPPDATA"):
        alias = Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WindowsApps" / "mspaint.exe"
        if alias.exists():
            return alias
    return Path(win32api.GetSystemDirectory()) / "mspaint.exe"


def _launch(app):
    """Launch only fixed local utilities. Never run a path supplied by the caller."""
    if app not in _UTILITIES:
        raise ValueError("Unknown or existing-session-only application")
    name = _UTILITIES[app][0]
    if app == "paint":
        exe = _paint_path()
    elif app in {"excel", "powerpoint"}:
        exe = _registered_path(name)
        if exe is None:
            raise ValueError(f"No local machine registration for {name}")
    else:
        exe = Path(win32api.GetSystemDirectory()) / name
    rc = win32api.ShellExecute(0, "open", str(exe), None, str(exe.parent), win32con.SW_SHOWNORMAL)
    if rc <= 32:
        raise RuntimeError("The application could not be launched")


def review_presentation(path: Path):
    """Only for a just-published local deck. Never shell-open an arbitrary association."""
    import subprocess

    if path.suffix.casefold() != ".pptx" or not re.fullmatch(r"[a-zA-Z]:", path.drive):
        raise ValueError("Expected a local presentation")
    exe = _registered_path(_UTILITIES["powerpoint"][0])
    if not exe:
        raise ValueError("No local PowerPoint registered")
    args = subprocess.list2cmdline([str(path)])
    rc = win32api.ShellExecute(0, "open", str(exe), args, str(exe.parent), win32con.SW_SHOWNORMAL)
    if rc <= 32:
        raise RuntimeError("Could not open the new presentation")


def opened_document_ref(filename: str, exe: str, guard, backend) -> str:
    """Return a short ref to a newly opened foreground document, without refocusing."""
    previous = None
    for _ in range(20):
        guard()
        hwnd = win32gui.GetForegroundWindow()
        if hwnd and win32gui.IsWindowVisible(hwnd) and win32gui.IsWindowEnabled(hwnd):
            item = _describe(hwnd)
            title = item.title.replace("\u202a", "").replace("\u202c", "").casefold()
            if (
                item == previous
                and (title == filename.casefold() or title.startswith(filename.casefold() + " - "))
                and _process_name(item.pid) == exe
                and visible_target(hwnd)
            ):
                backend.check_access("read", hwnd)
                guard()
                if _describe(hwnd) != item or not visible_target(hwnd):
                    return ""
                backend.bind_current(item.title)
                try:
                    if backend.binding != (hwnd, item.pid):
                        return ""
                    ref = refreshed_ref(item)
                    if _refs[ref] == item and visible_target(hwnd):
                        return ref
                    return ""
                finally:
                    if backend.binding != (hwnd, item.pid) or not visible_target(hwnd):
                        backend.release_binding()
            previous = item
        else:
            previous = None
        time.sleep(0.12)
    return ""


def _process_name(pid):
    try:
        process = win32api.OpenProcess(win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        try:
            buf = ctypes.create_unicode_buffer(32768)
            n = ctypes.c_ulong(len(buf))
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(
                ctypes.c_void_p(int(process)), 0, buf, ctypes.byref(n)
            ):
                return Path(buf.value).name.casefold()
        finally:
            process.Close()
    except _ERRORS:
        pass
    return ""


def _utility_owner(window: _Window, executables: tuple[str, ...]) -> bool:
    """A packaged app may own the visible surface inside a shared UWP frame."""
    owner = _process_name(window.pid)
    if owner in executables:
        return True
    if owner != "applicationframehost.exe" or window.cls != "ApplicationFrameWindow":
        return False

    surfaces = set()

    def collect(hwnd, _):
        if (
            win32gui.IsWindowVisible(hwnd)
            and win32gui.GetClassName(hwnd) == "Windows.UI.Core.CoreWindow"
            and win32gui.GetAncestor(hwnd, win32con.GA_ROOT) == window.hwnd
        ):
            surfaces.add(win32process.GetWindowThreadProcessId(hwnd)[1])

    try:
        win32gui.EnumChildWindows(window.hwnd, collect, None)
        return len(surfaces) == 1 and _process_name(next(iter(surfaces))) in executables
    except _ERRORS:
        return False


class _LaunchUnverified(RuntimeError):
    """Launch was dispatched, but no unique window could be selected."""


def _utility_window(title, launch):
    if launch not in _UTILITIES:
        raise ValueError("Unknown or existing-session-only application")
    current = _windows()
    exact = [w for w in current if w.title.casefold() == title.casefold()]
    owned = [w for w in current if _utility_owner(w, _UTILITIES[launch])]
    if exact:
        if len(exact) == 1 and exact[0] in owned:
            return exact[0]
        raise ValueError("Ambiguous title or mismatched executable. Select a w-ref.")
    if owned:
        if len(owned) == 1 and title.casefold() in {
            launch,
            Path(_UTILITIES[launch][0]).stem,
            owned[0].title.rsplit(" - ", 1)[-1].casefold(),
        }:
            return owned[0]
        raise ValueError(
            "App already open. Check the intended window.\n" + _window_choices(owned, retain=True)
        )
    _launch(launch)
    seen = {w.hwnd for w in current}
    previous = None
    for _ in range(60 if launch in {"excel", "powerpoint"} else 32):
        time.sleep(0.2)
        created = [
            w
            for w in _windows()
            if w.hwnd not in seen
            and "splash" not in w.cls.casefold()
            and _utility_owner(w, _UTILITIES[launch])
        ]
        # Localized titles and foreground activation often lag process start.
        # Require a stable unique window from the requested utility executable.
        if created and previous == created:
            if len(created) == 1:
                return created[0]
            raise _LaunchUnverified(
                "Launch requested. Multiple windows appeared. Check them before any input.\n"
                + _window_choices(created, retain=True)
            )
        previous = created
    raise _LaunchUnverified("Launch requested. No stable window yet. Inspect before retrying.")


def _tray_entry(auto, label, root):
    """Only exact notification-area icons, never pinned app launchers."""
    entries = []
    for ctrl, _ in auto.WalkControl(root, maxDepth=10):
        if ctrl.ControlTypeName != "ButtonControl" or ctrl.IsOffscreen:
            continue
        if (ctrl.Name or "").strip().casefold() != label:
            continue
        if ctrl.ClassName in {"SystemTray.NotifyIconView", "SystemTray.IconView", "TrayButton"}:
            entries.append(ctrl)
    if len(entries) == 1:
        invoke = entries[0].GetPattern(auto.PatternId.InvokePattern)
        if invoke:
            invoke.Invoke(waitTime=0.4)
            return True
    return False


def _restore_from_tray(auto, label, hwnd):
    taskbar = win32gui.FindWindow("Shell_TrayWnd", None)
    if not taskbar:
        return
    root = auto.ControlFromHandle(taskbar)
    if _tray_entry(auto, label, root):
        return
    chevrons = [
        c
        for c, _ in auto.WalkControl(root, maxDepth=10)
        if c.ClassName == "SystemTray.ChevronIconView" and not c.IsOffscreen
    ]
    if len(chevrons) != 1 or visible_target(hwnd):
        return
    invoke = chevrons[0].GetPattern(auto.PatternId.InvokePattern)
    if not invoke:
        return
    invoke.Invoke(waitTime=0.3)
    for cls in ("TopLevelWindowForOverflowXamlIsland", "NotifyIconOverflowWindow"):
        panel = win32gui.FindWindow(cls, None)
        if panel and win32gui.IsWindowVisible(panel):
            if not _tray_entry(auto, label, auto.ControlFromHandle(panel)):
                invoke.Invoke(waitTime=0.1)
            return


def clamp_to_work_area(rect, work, margin=8):
    """Fit ``rect`` inside ``work`` (both (left, top, right, bottom)).

    Returns the rect unchanged when it already fits. Otherwise shifts it
    inside, preserving size when possible and shrinking to the work area
    minus ``margin`` when the window is larger than the work area.
    """
    left, top, right, bottom = rect
    wl, wt, wr, wb = work
    if wl <= left and top >= wt and right <= wr and bottom <= wb:
        return rect
    w, h = right - left, bottom - top
    if w > wr - wl - 2 * margin:
        left, right = wl + margin, wr - margin
    elif right > wr:
        left, right = left - (right - wr), wr
    elif left < wl:
        left, right = wl, wl + w
    if h > wb - wt - 2 * margin:
        top, bottom = wt + margin, wb - margin
    elif bottom > wb:
        top, bottom = top - (bottom - wb), wb
    elif top < wt:
        top, bottom = wt, wt + h
    return left, top, right, bottom


def _is_zoomed(hwnd):
    return bool(ctypes.windll.user32.IsZoomed(ctypes.c_void_p(hwnd)))


def ensure_in_work_area(hwnd):
    """Move a restored window back inside its monitor's work area.

    SW_RESTORE can resurrect a saved position that now lies off-screen
    (e.g. a monitor was rearranged). Maximized windows already fill the
    work area, so they are left alone.
    """
    if win32gui.IsIconic(hwnd) or _is_zoomed(hwnd):
        return
    try:
        rect = win32gui.GetWindowRect(hwnd)
        monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
        work = win32api.GetMonitorInfo(monitor)["Work"]
    except Exception:  # noqa: BLE001 - clamping is best-effort, never block activation
        return
    clamped = clamp_to_work_area(rect, work)
    if clamped != rect:
        win32gui.SetWindowPos(
            hwnd,
            None,
            clamped[0],
            clamped[1],
            clamped[2] - clamped[0],
            clamped[3] - clamped[1],
            win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE,
        )


def _check_enabled(w):
    """A disabled owner cannot be fixed by repeatedly activating or moving it."""
    if win32gui.IsWindowEnabled(w.hwnd):
        return
    reason = "Window disabled. Inspect the blocking dialog before retrying the owner."
    dialogs = [
        item
        for item in _windows()
        if item.pid == w.pid
        and item.hwnd != w.hwnd
        and win32gui.GetWindow(item.hwnd, win32con.GW_OWNER) == w.hwnd
        and win32gui.IsWindowEnabled(item.hwnd)
    ]
    if dialogs and _describe(w.hwnd) == w and not win32gui.IsWindowEnabled(w.hwnd):
        reason += " Same-process owned windows (not activated):\n" + _window_choices(
            dialogs, retain=True
        )
    raise RuntimeError(reason)


def _focus(w):
    hwnd = w.hwnd
    if _describe(hwnd) != w:
        raise ValueError("Window changed. List windows again.")
    _check_enabled(w)
    if visible_target(hwnd):
        return
    input_stamp = win32api.GetLastInputInfo()
    if win32gui.IsWindowVisible(hwnd):
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        ensure_in_work_area(hwnd)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except win32gui.error:
            pass
        time.sleep(0.2)
    _check_enabled(w)
    if visible_target(hwnd) or win32api.GetLastInputInfo() != input_stamp:
        return
    import uiautomation as auto

    if win32gui.IsWindowVisible(hwnd) and win32gui.GetForegroundWindow() != hwnd:
        control = auto.ControlFromHandle(hwnd)
        if control is not None:
            control.SetFocus()
        time.sleep(0.2)
    if not visible_target(hwnd) and win32api.GetLastInputInfo() == input_stamp:
        _restore_from_tray(auto, w.title.casefold(), hwnd)


def focus_for_image(backend, title, guard):
    """One explicit switch to an existing visible or minimized window, without launching."""
    w = _lookup(title)
    backend.check_access("image", w.hwnd)
    guard()
    _focus(w)
    guard()
    if not visible_target(w.hwnd) or _describe(w.hwnd) != w:
        raise RuntimeError("Could not confirm requested foreground window. No image captured.")
    backend.bind_current(w.title)
    if backend.binding != (w.hwnd, w.pid) or _describe(w.hwnd) != w:
        backend.release_binding()
        raise RuntimeError("Window changed during focus. No image captured.")
    return w.title


def find_window_by_process(exe_name: str) -> int:
    """HWND of the one visible window owned by ``exe_name`` (e.g. telegram.exe).

    Some apps title their window after the current document or chat, so a
    title search misses them; the owning process is stable.
    """
    name = exe_name.strip().casefold()
    if not name:
        raise ValueError("Supply an executable name")
    matches = [w for w in _windows() if _process_name(w.pid) == name]
    if len(matches) != 1:
        raise ValueError(f"Found {len(matches)} windows for {exe_name!r}. List windows again.")
    return matches[0].hwnd


def find_window_by_visual(needle: str, ocr=None) -> int:
    """HWND of the one visible window whose UI shows ``needle`` text.

    Last resort when neither title nor process identifies the window:
    capture each visible window and OCR it. Skips minimized windows
    and capture failures; requires exactly one match.
    """
    from .window_probe import window_image

    if not needle.strip():
        raise ValueError("Supply the exact UI text to look for")
    if ocr is None:
        from .visual import OcrLocator

        ocr = OcrLocator()
    wanted = "".join(needle.casefold().split())
    matches = []
    for w in _windows():
        if win32gui.IsIconic(w.hwnd):
            continue
        try:
            image, (x, y, _r, _b) = window_image(w.hwnd)
            hits = ocr.search(image, (x, y), wanted)
        except Exception:  # noqa: BLE001 - a single unavailable window must not block discovery
            hits = ()
        if any("".join(h["text"].casefold().split()) == wanted for h in hits):
            matches.append(w.hwnd)
    if len(matches) != 1:
        raise ValueError(f"Found {len(matches)} windows showing {needle!r}.")
    return matches[0]


def activate_by_process(exe_name: str) -> str:
    """Focus the one visible window owned by ``exe_name``; verify it landed."""
    try:
        hwnd = find_window_by_process(exe_name)
        w = _describe(hwnd)
        _focus(w)
        state = foreground_diagnostic(w.hwnd)
        if state != "visible":
            return f"NOT EXECUTED: window {state}. No input sent."
        time.sleep(0.2)
        if not visible_target(w.hwnd) or _describe(w.hwnd) != w:
            return "NOT EXECUTED: transient focus or identity change. List windows again."
        return f"Active window: {w.title}"
    except (ValueError, RuntimeError, *_ERRORS) as exc:
        return f"NOT EXECUTED: {exc}"


def activate(title: str, launch=None):
    key = title.strip().casefold()
    if not key:
        raise ValueError("Supply the exact application window title or w-ref")
    try:
        if re.fullmatch(r"w[0-9]+", key):
            w = _lookup(title)
        elif launch:
            try:
                w = _utility_window(title.strip(), launch)
            except _LaunchUnverified as exc:
                return f"UNVERIFIED: {exc}"
        else:
            matches = [w for w in _windows() if _same_title(w.title, key)]
            if not matches:
                # A tray app may have a hidden top-level window. Never launch it.
                matches = [
                    w
                    for w in _windows(hidden=True)
                    if w.title.casefold() == key and not _cloaked(w.hwnd)
                ]
            if len(matches) != 1:
                raise ValueError(
                    f"Found {len(matches)} exact windows. List windows and choose a w-ref."
                )
            w = matches[0]
        _focus(w)
        state = foreground_diagnostic(w.hwnd)
        if state != "visible":
            return f"NOT EXECUTED: window {state}. No input sent."
        time.sleep(0.2)
        if not visible_target(w.hwnd) or _describe(w.hwnd) != w:
            return "NOT EXECUTED: transient focus or identity change. List windows again."
        return f"Active window: {w.title}"
    except (ValueError, RuntimeError, *_ERRORS) as exc:
        return f"NOT EXECUTED: {exc}"
