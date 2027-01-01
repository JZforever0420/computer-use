"""Offline window tests. Win32, UIA and launch calls are all replaced by fakes."""

import itertools
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

if sys.platform != "win32":
    pytest.skip("Windows only", allow_module_level=True)

from src import app_switch as app


@pytest.fixture
def desktop(monkeypatch):
    d = SimpleNamespace(
        windows={},
        foreground=None,
        minimized=set(),
        hidden=set(),
        cloaked=set(),
        occluded=False,
        events=[],
        input_stamp=0,
        now=None,
    )

    def add(hwnd, title, pid=None):
        w = app._Window(hwnd, pid or hwnd + 10, hwnd + 20, "FakeClass", title)
        d.windows[hwnd] = w
        return w

    d.add = add

    def describe(h):
        if h not in d.windows:
            raise OSError("closed")
        return d.windows[h]

    def focus(h):
        d.events.append(("focus", h))
        d.foreground = h

    def restore(h, cmd):
        d.events.append(("restore", h, cmd))
        d.minimized.discard(h)

    def fail(*args, **kwargs):
        pytest.fail(f"Unexpected fallback {args} {kwargs}")

    monkeypatch.setattr(app, "_refs", {})
    monkeypatch.setattr(app, "_ids", itertools.count(1))
    monkeypatch.setattr(app, "_cloaked", lambda h: h in d.cloaked)
    monkeypatch.setattr(app, "_describe", describe)
    monkeypatch.setattr(app, "_process_name", lambda pid: "")
    monkeypatch.setattr(
        app,
        "win32api",
        SimpleNamespace(
            GetLastInputInfo=lambda: d.input_stamp, ShellExecute=fail, GetSystemDirectory=fail
        ),
    )
    monkeypatch.setattr(
        app,
        "win32gui",
        SimpleNamespace(
            error=OSError,
            EnumWindows=lambda cb, arg: [cb(h, arg) for h in list(d.windows)],
            IsWindowVisible=lambda hwnd: hwnd not in d.hidden,
            IsIconic=lambda hwnd: hwnd in d.minimized,
            GetWindowLong=lambda *_: 0,
            GetForegroundWindow=lambda: d.foreground,
            SetForegroundWindow=focus,
            WindowFromPoint=lambda xy: 999 if d.occluded else d.foreground,
            GetAncestor=lambda h, mode: h,
            FindWindow=fail,
            ShowWindow=restore,
            GetWindowRect=lambda h: (-1000 * h, 20, 25, 800),
            IsZoomed=lambda h: False,
            SetWindowPos=lambda *args: None,
        ),
    )
    monkeypatch.setattr(
        app,
        "win32api",
        SimpleNamespace(
            GetLastInputInfo=lambda: d.input_stamp,
            ShellExecute=fail,
            GetSystemDirectory=fail,
            MonitorFromWindow=lambda h, flag: 1,
            # Wide enough to contain the fixture rects: clamping is a no-op.
            GetMonitorInfo=lambda h: {"Work": (-5000, 0, 5000, 1000)},
        ),
    )
    monkeypatch.setattr(app, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setitem(sys.modules, "uiautomation", SimpleNamespace(ControlFromHandle=fail))
    return d


def test_title_lookup_and_minimized_duplicate_refs(desktop):
    desktop.add(1, "Invoices")
    desktop.add(2, "Invoices")
    desktop.add(3, "Unrelated")
    desktop.add(4, "Invoices")
    desktop.hidden.add(4)
    desktop.minimized.add(2)
    text = app.list_windows("vOiC")
    assert "Unrelated" not in text and "windows 2/2" in text
    assert "w1 [background at (-1000,20)]" in text and "w2 [minimized]" in text
    assert app.find_window("w1") == 1 and app.resolve_title("w2") == "Invoices"
    assert app.activate("Invoices").startswith("NOT EXECUTED")
    assert desktop.events == []
    assert app.activate("w2") == "Active window: Invoices"
    assert desktop.events == [("restore", 2, app.win32con.SW_RESTORE), ("focus", 2)]


@pytest.mark.parametrize("reason", ["refreshed", "closed", "renamed", "recycled", "cloaked"])
def test_stale_reference_cannot_activate_or_launch_replacement(desktop, reason):
    w = desktop.add(1, "Review")
    app.list_windows()
    if reason == "refreshed":
        app.list_windows()
    elif reason == "closed":
        desktop.windows.clear()
    elif reason == "renamed":
        desktop.add(1, "Changed")
    elif reason == "recycled":
        desktop.windows[1] = replace(w, pid=w.pid + 1)
    else:
        desktop.cloaked.add(1)
    with pytest.raises(ValueError, match="Stale"):
        app.find_window("w1")
    assert app.activate("w1", launch="paint").startswith("NOT EXECUTED")
    assert desktop.events == []


def test_discovery_omits_overlay_and_cloaked(desktop):
    desktop.add(1, app.OVERLAY_TITLE)
    desktop.add(2, "Other")
    desktop.add(3, "Dialog")
    desktop.cloaked.add(2)
    assert app.list_windows() == "windows 1/1\nw1 [background] Dialog"
    assert app.find_window("Dialog") == 3
    with pytest.raises(ValueError):
        app.find_window("DIAL")


def test_focus_must_be_stable(desktop, monkeypatch):
    desktop.add(1, "Doc")
    desktop.foreground = 1
    monkeypatch.setattr(app.time, "sleep", lambda _: setattr(desktop, "occluded", True))
    assert "transient focus" in app.activate("Doc")
    assert not app.visible_target(1)
    assert "covered" in app.foreground_diagnostic(1)


def test_human_focus_change_aborts_recovery(desktop, monkeypatch):
    desktop.add(1, "Doc")

    def interrupted(h):
        desktop.input_stamp += 1
        desktop.foreground = 2

    monkeypatch.setattr(app.win32gui, "SetForegroundWindow", interrupted)
    assert "background" in app.activate("Doc")
    assert not desktop.events


def test_existing_localized_utility_reused(desktop, monkeypatch):
    desktop.add(1, "无标题 - 画图")
    monkeypatch.setattr(app, "_process_name", lambda pid: "mspaint.exe")
    assert app.activate("画图", launch="paint") == "Active window: 无标题 - 画图"
    assert app.activate("Paint", launch="paint") == "Active window: 无标题 - 画图"
    assert app.activate("Unrelated file", launch="paint").startswith("NOT EXECUTED")
    assert desktop.events == [("focus", 1)]


def test_launch_by_canonical_owner_handles_localized_titles(desktop, monkeypatch):
    desktop.add(3, "Other")

    def launch(name):
        desktop.events.append(("launch", name))
        desktop.add(4, "Faux Paint")
        desktop.add(5, "新图像 - 画图")

    monkeypatch.setattr(
        app, "_process_name", lambda pid: "mspaint.exe" if pid == 15 else "other.exe"
    )
    monkeypatch.setattr(app, "_launch", launch)
    assert app.activate("Paint", launch="paint") == "Active window: 新图像 - 画图"
    assert desktop.events == [("launch", "paint"), ("focus", 5)]


def test_launch_rejects_duplicate_and_unrelated_windows(desktop, monkeypatch):
    desktop.add(1, "Draft")
    desktop.add(2, "Other")
    monkeypatch.setattr(app, "_process_name", lambda pid: "mspaint.exe")
    assert app.activate("Paint", launch="paint").startswith("NOT EXECUTED")
    assert app.activate("Messaging", launch="wechat").startswith("NOT EXECUTED")
    assert app.activate("Messaging").startswith("NOT EXECUTED")
    assert not desktop.events


def test_hidden_session_restored_via_tray_without_starting_any_program(desktop, monkeypatch):
    desktop.add(1, "Messenger")
    desktop.hidden.add(1)

    def tray(auto, label, hwnd):
        desktop.events.append(("tray", label, hwnd))
        desktop.hidden.clear()
        desktop.foreground = hwnd

    monkeypatch.setattr(app, "_restore_from_tray", tray)
    assert app.activate("Messenger") == "Active window: Messenger"
    assert desktop.events == [("tray", "messenger", 1)]


def test_taskbar_launcher_and_ambiguous_tray_entries_never_invoked(desktop):
    def button(cls):
        return SimpleNamespace(
            ControlTypeName="ButtonControl",
            IsOffscreen=False,
            Name="Chat",
            ClassName=cls,
            GetPattern=lambda arg: SimpleNamespace(
                Invoke=lambda **kwargs: desktop.events.append(arg)
            ),
        )

    ui = SimpleNamespace(
        WalkControl=lambda root, **kw: ((x, 1) for x in root),
        PatternId=SimpleNamespace(InvokePattern=123),
    )
    tray = button("SystemTray.NotifyIconView")
    pinned = button("Taskbar.TaskListButtonAutomationPeer")
    assert not app._tray_entry(ui, "chat", [pinned])
    assert not app._tray_entry(ui, "chat", [tray, tray])
    assert not desktop.events
    assert app._tray_entry(ui, "chat", [pinned, tray])
    assert desktop.events == [123]


def test_image_switch_requires_exact_bound_hwnd_and_pid(desktop):
    first = desktop.add(1, "Window")
    second = desktop.add(2, "Window")
    calls = []
    b = SimpleNamespace(
        check_access=lambda *args: calls.append(args),
        bind_current=lambda title: calls.append(title),
        binding=(first.hwnd, first.pid),
        release_binding=lambda: calls.append("released"),
    )
    with pytest.raises(ValueError):
        app.focus_for_image(b, "Window", lambda: None)
    assert not calls and not desktop.events
    app.list_windows()
    assert app.focus_for_image(b, "w1", lambda: None) == "Window"
    assert calls == [("image", 1), "Window"]
    b.binding = second.hwnd, second.pid
    with pytest.raises(RuntimeError, match="Window changed"):
        app.focus_for_image(b, "w1", lambda: None)
    assert calls[-1] == "released"


def test_focus_denied_before_window_activation(desktop):
    desktop.add(1, "Board")

    def refuse(*args):
        raise PermissionError("denied")

    with pytest.raises(PermissionError):
        app.focus_for_image(SimpleNamespace(check_access=refuse), "Board", lambda: None)
    assert not desktop.events


def test_refs_refresh_only_for_same_window(desktop):
    desktop.add(1, "ｂｏａｒｄ - Microsoft\u200b Edge")
    assert "w1" in app.list_windows("Microsoft Edge")
    original = desktop.windows[1]
    desktop.add(1, "report.png")
    assert app.refreshed_ref(original) == "w2"
    with pytest.raises(ValueError, match="Stale"):
        app.find_window("w1")
    assert app.find_window("w2") == 1
    desktop.add(1, "replacement", pid=903)
    with pytest.raises(RuntimeError):
        app.refreshed_ref(original)


def test_ignores_only_invisible_breaks_in_exact_application_names(desktop):
    desktop.add(1, "Sample\u200b Host")
    assert app.find_window("Sample Host") == 1
    with pytest.raises(ValueError):
        app.find_window("SampleHost")
    desktop.add(2, "Sample Host")
    with pytest.raises(ValueError):
        app.find_window("Sample Host")


def test_approximate_window_list_expires_old_refs(desktop):
    desktop.add(1, "Inventory")
    assert "w1" in app.list_windows("Inventory")
    assert "Similar" in app.list_windows("Invenotry")
    with pytest.raises(ValueError, match="Stale"):
        app.find_window("w1")


def test_find_window_by_process_matches_exe_not_title(desktop, monkeypatch):
    desktop.add(1, "示例群 - 测试讨论")  # pid 11: Telegram, title is a chat name
    desktop.add(2, "Telegram")  # pid 12: title matches, process does not
    monkeypatch.setattr(
        app, "_process_name", lambda pid: {11: "telegram.exe", 12: "chrome.exe"}.get(pid, "")
    )
    assert app.find_window_by_process("Telegram.EXE") == 1
    with pytest.raises(ValueError, match="Found 0"):
        app.find_window_by_process("missing.exe")
    desktop.add(3, "another chat")  # pid 13
    monkeypatch.setattr(
        app, "_process_name", lambda pid: {11: "telegram.exe", 13: "telegram.exe"}.get(pid, "")
    )
    with pytest.raises(ValueError, match="Found 2"):
        app.find_window_by_process("telegram.exe")


def test_activate_by_process_focuses_and_reports_title(desktop, monkeypatch):
    desktop.add(1, "示例群 - 测试讨论")
    monkeypatch.setattr(app, "_process_name", lambda pid: "telegram.exe" if pid == 11 else "")
    assert "Active window: 示例群 - 测试讨论" in app.activate_by_process("telegram.exe")
    assert desktop.foreground == 1


def test_find_window_by_visual_matches_ui_text_not_title(desktop, monkeypatch):
    desktop.add(1, "示例群 - 测试讨论")
    desktop.add(2, "Notes")
    desktop.minimized.add(2)

    def fake_image(hwnd):
        return hwnd, (0, 0, 10, 10)  # opaque token; ocr keyed by it

    monkeypatch.setattr("src.window_probe.window_image", fake_image)
    ocr = SimpleNamespace(
        search=lambda image, origin, needle: (
            [{"text": "我的收藏", "center": (5, 5)}] if image == 1 else []
        )
    )
    assert app.find_window_by_visual("我的收藏", ocr=ocr) == 1
    with pytest.raises(ValueError, match="Found 0"):
        app.find_window_by_visual("不存在的文本", ocr=ocr)


def test_clamp_to_work_area_keeps_inside_rect():
    assert app.clamp_to_work_area((100, 100, 900, 700), (0, 0, 1536, 912)) == (100, 100, 900, 700)


def test_clamp_to_work_area_shifts_overflow_back_inside():
    # Window hanging off the right/bottom of the work area keeps its size.
    assert app.clamp_to_work_area((1400, 800, 2200, 1300), (0, 0, 1536, 912)) == (
        736,
        412,
        1536,
        912,
    )
    # Window above/left of the work area shifts down/right.
    assert app.clamp_to_work_area((-200, -100, 600, 500), (0, 0, 1536, 912)) == (0, 0, 800, 600)


def test_clamp_to_work_area_shrinks_oversized_window():
    assert app.clamp_to_work_area((0, 0, 3000, 2000), (0, 0, 1536, 912)) == (8, 8, 1528, 904)


def test_ensure_in_work_area_moves_offscreen_window(desktop, monkeypatch):
    desktop.add(1, "Chat")
    rects = {1: (4000, 1800, 5900, 2700)}  # saved position past the monitor edge
    calls = []
    monkeypatch.setattr(app, "_is_zoomed", lambda h: False)
    monkeypatch.setattr(app.win32gui, "GetWindowRect", lambda h: rects[h])
    monkeypatch.setattr(app.win32gui, "SetWindowPos", lambda *a: calls.append(a))
    monkeypatch.setattr(app.win32api, "MonitorFromWindow", lambda h, flag: 42)
    monkeypatch.setattr(app.win32api, "GetMonitorInfo", lambda h: {"Work": (3072, 847, 4992, 1879)})
    app.ensure_in_work_area(1)
    assert calls == [
        (1, None, 3092, 979, 1900, 900, app.win32con.SWP_NOZORDER | app.win32con.SWP_NOACTIVATE)
    ]


def test_ensure_in_work_area_skips_maximized_and_in_bounds(desktop, monkeypatch):
    desktop.add(1, "Chat")
    calls = []
    monkeypatch.setattr(app, "_is_zoomed", lambda h: True)
    monkeypatch.setattr(app.win32gui, "SetWindowPos", lambda *a: calls.append(a))
    app.ensure_in_work_area(1)
    assert calls == []
    monkeypatch.setattr(app, "_is_zoomed", lambda h: False)
    monkeypatch.setattr(app.win32gui, "GetWindowRect", lambda h: (3200, 900, 4800, 1800))
    monkeypatch.setattr(app.win32api, "MonitorFromWindow", lambda h, flag: 42)
    monkeypatch.setattr(app.win32api, "GetMonitorInfo", lambda h: {"Work": (3072, 847, 4992, 1879)})
    app.ensure_in_work_area(1)
    assert calls == []


def test_restored_windows_offer_only_scoped_choices_without_guessing(desktop, monkeypatch):
    d = desktop
    other = d.add(10, "Reference")
    first = app.refreshed_ref(other)
    monkeypatch.setattr(
        app, "_process_name", lambda pid: "notepad.exe" if pid in (11, 12) else "other.exe"
    )
    launches = []

    def launch(name):
        launches.append(name)
        d.add(1, "Document A")
        d.add(2, "Document B")
        d.foreground = 1

    monkeypatch.setattr(app, "_launch", launch)
    text = app.activate("notepad", "notepad")
    assert text.startswith("UNVERIFIED:") and "windows 2/2" in text
    assert "Document A" in text and "Document B" in text and "Reference" not in text
    assert app.find_window(first) == 10 and app.find_window("w2") == 1
    text = app.activate("notepad", "notepad")
    assert text.startswith("NOT EXECUTED:") and "windows 2/2" in text
    assert launches == ["notepad"] and not d.events
    with pytest.raises(ValueError, match="Stale"):
        app.find_window("w2")


def test_launch_timeout_is_not_a_preflight_failure(desktop, monkeypatch):
    monkeypatch.setattr(app, "_launch", lambda app: None)
    assert app.activate("paint", "paint").startswith("UNVERIFIED:")
    assert not desktop.events


@pytest.mark.parametrize("change", ["title", "pid", "thread", "cls", "occluded", "background"])
def test_rename_only_proposes_new_ref_for_same_visible_identity(desktop, change):
    w = desktop.add(1, "Draft")
    desktop.foreground = 1
    old = app.refreshed_ref(w)
    changed = replace(w, title="Updated")
    if change in ("pid", "thread", "cls"):
        changed = replace(changed, **{change: "Other" if change == "cls" else 42})
    desktop.windows[1] = changed
    desktop.occluded = change == "occluded"
    if change == "background":
        desktop.foreground = 2
    text = app.changed_title_hint(old)
    if change == "title":
        assert "ref=w2" in text and "Updated" in text and app.find_window("w2") == 1
    else:
        assert not text and "w2" not in app._refs
    with pytest.raises(ValueError, match="Stale"):
        app.find_window(old)
    assert not desktop.events


@pytest.mark.parametrize(
    ("children", "ok"), [([], False), ([2], True), ([3], False), ([2, 3], False)]
)
def test_packaged_utility_requires_one_visible_owner(desktop, monkeypatch, children, ok):
    frame = replace(desktop.add(1, "Utility"), cls="ApplicationFrameWindow")
    names = {frame.pid: "applicationframehost.exe", 2: "utility.exe", 3: "unrelated.exe"}
    monkeypatch.setattr(app, "_process_name", names.get)
    gui = app.win32gui
    gui.EnumChildWindows = lambda h, cb, arg: [cb(child, arg) for child in children]
    gui.GetClassName = lambda h: "Windows.UI.Core.CoreWindow"
    gui.GetAncestor = lambda h, flag: 1
    monkeypatch.setattr(app.win32process, "GetWindowThreadProcessId", lambda h: (0, h))
    assert app._utility_owner(frame, ("utility.exe",)) is ok
    desktop.hidden.add(2)
    assert not app._utility_owner(frame, ("utility.exe",))


@pytest.mark.parametrize("case", ["ok", "foreign", "unowned", "enabled", "occluded"])
def test_only_verified_same_owner_dialog_gets_a_non_activating_hint(desktop, case):
    owner = desktop.add(1, "Editor")
    popup = desktop.add(2, "Options", pid=88 if case == "foreign" else owner.pid)
    desktop.foreground = popup.hwnd
    desktop.occluded = case == "occluded"
    app.win32gui.GetWindow = lambda h, how: 0 if case == "unowned" else 1
    app.win32gui.IsWindowEnabled = lambda h: case == "enabled"
    hint = app.owned_dialog_hint(owner.hwnd, owner.pid, popup.hwnd)
    if case == "ok":
        assert "ref=w1" in hint and app.find_window("w1") == popup.hwnd
        assert app.owned_dialog_hint(owner.hwnd, owner.pid, popup.hwnd) == hint
    else:
        assert not hint and not app._refs
    assert not desktop.events


def test_current_ref_requires_exact_foreground_and_preserves_other_refs(desktop):
    a = desktop.add(1, "Canvas")
    other = desktop.add(2, "Notes")
    desktop.foreground = a.hwnd
    known = app.refreshed_ref(other)
    binding = a.hwnd, a.pid
    ref = app.active_ref(binding, a.title)
    assert ref and app.active_ref(binding, a.title) == ref
    assert app.find_window(known) == other.hwnd
    assert app.active_ref(binding, "Can") == ""
    assert app.active_ref((a.hwnd, a.pid + 1), a.title) == ""
    desktop.foreground = other.hwnd
    assert app.active_ref(binding, a.title) == ""
    assert not desktop.events
