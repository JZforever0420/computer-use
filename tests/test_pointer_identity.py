"""Simulate Win32 and UIA metadata only, without access to a real desktop."""

import ctypes
import importlib.util
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

if sys.platform != "win32":
    pytest.skip("Windows native pointer identity", allow_module_level=True)


class Element:
    def __init__(self, runtime):
        self.runtime = runtime
        self.ProcessId = 42
        self.ControlType = 50000
        self.NativeWindowHandle = 0
        self.BoundingRectangle = Obj(left=-270, top=60, right=-150, bottom=122)
        self.IsEnabled = True
        self.IsOffscreen = False

    def GetRuntimeId(self):
        return self.runtime

    @property
    def Name(self):
        pytest.fail("pointer identity must not read user-provided text")

    Value = Name
    AutomationId = Name
    GetChildren = Name


@pytest.fixture
def desktop(monkeypatch):
    # Import in isolation: production's GUI imports would set process DPI
    # awareness and query display metrics even before a backend is created.
    monkeypatch.setitem(sys.modules, "pyautogui", Obj())
    monkeypatch.setitem(sys.modules, "src.win_dpi", Obj(enable_per_monitor_dpi=lambda: None))
    path = Path(__file__).parents[1] / "src" / "backends" / "windows.py"
    spec = importlib.util.spec_from_file_location("src.backends._identity_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    s = Obj(
        owner=21,
        thread=5,
        pid=42,
        rect=(-1200, 0, 0, 790),
        window_dpi=144,
        mon=2,
        scale=144,
        hit=22,
        hit_id=(5, 42),
        hit_rect=(-700, 22, -130, 490),
        focus=23,
        capture=0,
        blink=0,
        caret=0,
        gui_available=True,
        hit_element=Element([3, 100]),
        focus_element=Element([3, 101]),
        queried=[],
        occluded=False,
        point=(-217, 96),
    )

    def gui_info(thread, ref):
        assert thread == s.thread
        row = ref._obj
        assert (
            row.cbSize
            == ctypes.sizeof(mod._GuiThreadInfo)
            == (72 if ctypes.sizeof(ctypes.c_void_p) == 8 else 48)
        )
        row.hwndActive = s.owner
        row.hwndFocus = s.focus
        row.hwndCapture = s.capture
        row.flags = s.blink
        row.hwndCaret = s.caret
        row.rcCaret.left = s.caret
        return s.gui_available

    def scale(mon, mode, dx, dy):
        assert mon.value == s.mon and mode == 0
        dx._obj.value = dy._obj.value = s.scale
        return 0

    def at(x, y):
        s.queried.append(("hit", x, y))
        return s.hit_element

    def focused():
        s.queried.append("focus")
        return s.focus_element

    s.auto = Obj(ControlFromPoint=at, GetFocusedControl=focused)
    s.gui = Obj(
        GetForegroundWindow=lambda: s.owner,
        GetWindowRect=lambda h: s.rect if h == s.owner else s.hit_rect,
        WindowFromPoint=lambda p: s.hit,
        GetAncestor=lambda h, _: 999 if s.occluded or h == 999 else s.owner,
        error=OSError,
    )
    monkeypatch.setattr(mod, "win32gui", s.gui)
    monkeypatch.setattr(mod, "win32api", Obj(MonitorFromPoint=lambda p, mode: s.mon))
    monkeypatch.setattr(
        mod,
        "win32process",
        Obj(GetWindowThreadProcessId=lambda h: (s.thread, s.pid) if h == s.owner else s.hit_id),
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        Obj(
            user32=Obj(GetGUIThreadInfo=gui_info, GetDpiForWindow=lambda h: s.window_dpi),
            shcore=Obj(GetDpiForMonitor=scale),
        ),
    )
    b = mod.WindowsBackend.__new__(mod.WindowsBackend)
    b._binding = None
    b._permissions = None
    b._snapshot_window = None
    b._auto = s.auto
    s.backend = b
    s.token = lambda: b.pointer_identity(s.point)
    return s


def test_stable_across_calls_with_fresh_wrappers_ignoring_caret_blink(desktop):
    s = desktop
    original = deepcopy(s.token())
    assert s.queried == [("hit", *s.point), "focus"]
    s.caret = 210
    s.blink = 1
    s.hit_element = Element([3, 100])
    s.focus_element = Element([3, 101])
    assert hash(original) == hash(s.token())
    assert s.token() == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("pid", 72),
        ("thread", 45),
        ("window_dpi", 192),
        ("mon", 3),
        ("scale", 180),
        ("rect", (-1000, 0, 0, 610)),
        ("hit", 55),
        ("hit_id", (55, 42)),
        ("hit_rect", (-590, 22, -130, 490)),
        ("focus", 22),
        ("capture", 22),
        ("point", (-210, 96)),
        ("gui_available", False),
        ("hit_element", None),
        ("focus_element", None),
    ],
)
def test_native_changes_invalidate_identity(desktop, field, value):
    before = desktop.token()
    setattr(desktop, field, value)
    assert desktop.token() != before


@pytest.mark.parametrize("which", ["hit_element", "focus_element"])
@pytest.mark.parametrize(
    "field,value",
    [
        ("runtime", [3, 777]),
        ("NativeWindowHandle", 32),
        ("ControlType", 50010),
        ("ProcessId", 77),
        ("IsEnabled", False),
        ("IsOffscreen", True),
        ("BoundingRectangle", Obj(left=-188, top=78, right=-149, bottom=245)),
    ],
)
def test_same_window_different_control_or_focus_invalidates_identity(desktop, which, field, value):
    before = desktop.token()
    setattr(getattr(desktop, which), field, value)
    assert desktop.token() != before


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner", 0),
        ("hit", 0),
        ("occluded", True),
        ("focus", 999),
        ("capture", 999),
        ("window_dpi", 0),
        ("mon", None),
    ],
)
def test_impossible_or_covered_target_is_rejected_before_uia(desktop, field, value):
    setattr(desktop, field, value)
    with pytest.raises(RuntimeError):
        desktop.token()
    assert not desktop.queried


def test_canvas_provider_unavailable_still_tracks_native_focus_and_hit(desktop):
    def missing(*args):
        raise OSError("unsupported")

    s = desktop
    s.auto.ControlFromPoint = s.auto.GetFocusedControl = missing
    first = s.token()
    s.blink = 1
    assert s.token() == first
    s.focus = 24
    second = s.token()
    assert second != first
    s.hit = 33
    assert s.token() != second


@pytest.mark.parametrize(
    "field,value", [("owner", 31), ("pid", 99), ("hit", 30), ("focus", 14), ("occluded", True)]
)
def test_focus_or_occlusion_race_during_uia_sampling(desktop, field, value):
    s = desktop

    def changed():
        setattr(s, field, value)
        return s.focus_element

    s.auto.GetFocusedControl = changed
    with pytest.raises(RuntimeError):
        s.token()


def test_read_access_denied_before_any_automation_request(desktop):
    def deny(op, hwnd):
        assert op == "read" and hwnd == 21
        raise PermissionError("Denied")

    desktop.backend.check_access = deny
    with pytest.raises(PermissionError):
        desktop.token()
    assert not desktop.queried


def test_partial_provider_keeps_the_runtime_id(desktop):
    desktop.hit_element = Obj(GetRuntimeId=lambda: (9, 44))
    first = desktop.token()
    desktop.hit_element = Obj(GetRuntimeId=lambda: (9, 45))
    assert desktop.token() != first
