"""Offline Save As regressions. All windows, timing, paths and file checks are fakes."""

import sys
from pathlib import PureWindowsPath
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from src import save_dialog as sd

NAME = r"X:\中文目录\示例-🚲.png"


@pytest.fixture
def clock(monkeypatch):
    t = NS(now=0.0)
    t.wait = lambda duration: setattr(t, "now", t.now + duration)
    monkeypatch.setattr(sd, "time", NS(monotonic=lambda: t.now))
    monkeypatch.setattr(sd, "_destination", PureWindowsPath)
    monkeypatch.setattr(sd, "_require_new", Mock())
    return t


@pytest.fixture
def routed(clock, monkeypatch):
    # Document 41 may open child 42. No shell or UIA module is loaded.
    source = NS(hwnd=41, pid=7, title="无标题 - 文档", cls="Window")
    ctx = NS(front=41, owner=41, pid=7, title="另存为", enabled=True, change_on_settle=False)
    b = NS(check_access=Mock(), check_foreground=Mock(), binding=None)
    b.bind_current = lambda label: setattr(b, "binding", (ctx.front, 7))

    def wait(dt):
        clock.wait(dt)
        if dt == 0.22 and ctx.change_on_settle:
            ctx.front = 43

    def shortcut(action, *, keys, guard, wait):
        guard()
        assert action == "key" and keys == ["ctrl", "shift", "s"]
        ctx.front = 42

    ctx.agent = NS(_wait=wait, backend=b)
    ctx.interaction = NS(active=False, mouse=NS(run=Mock(side_effect=shortcut)))
    ctx.activate = Mock(return_value="Active window: " + source.title)
    fake_switch = NS(
        find_window=lambda title: 41,
        activate=ctx.activate,
        _describe=lambda h: source if h == 41 else NS(pid=ctx.pid),
    )
    fake_gui = NS(
        GetForegroundWindow=lambda: ctx.front,
        GetClassName=lambda h: source.cls if h == 41 else "#32770",
        GetAncestor=lambda h, _: ctx.owner,
        IsWindowVisible=lambda h: True,
        IsWindowEnabled=lambda h: ctx.enabled if h == 41 else True,
        GetWindowText=lambda h: ctx.title if clock.now > 0.16 else "",
    )
    monkeypatch.setitem(sys.modules, "src.app_switch", fake_switch)
    monkeypatch.setitem(sys.modules, "win32gui", fake_gui)
    monkeypatch.setitem(sys.modules, "win32con", NS(GA_ROOTOWNER=3))
    return ctx


def test_waits_for_owned_dialog_title_and_pins_its_identity(routed):
    assert sd.open_save_dialog(routed.agent, routed.interaction, "w1", NAME) == 42
    assert routed.agent.backend.binding == (42, 7)
    routed.interaction.mouse.run.assert_called_once()
    assert not routed.interaction.active


def test_owned_modal_already_open_does_not_resend_shortcut(routed):
    routed.front = 42
    routed.enabled = False
    routed.title = "另存图片为（&A）…"
    assert sd.open_save_dialog(routed.agent, routed.interaction, "w1", NAME) == 42
    routed.interaction.mouse.run.assert_not_called()
    routed.activate.assert_not_called()


@pytest.mark.parametrize(
    ("field", "new_value"),
    [
        ("owner", 91),
        ("pid", 3),
        ("title", "确认另存为"),
        ("title", ""),
        ("change_on_settle", True),
    ],
)
def test_foreign_or_unsettled_popup_blocks_before_edit(routed, clock, field, new_value):
    setattr(routed, field, new_value)
    with pytest.raises(RuntimeError):
        sd.open_save_dialog(routed.agent, routed.interaction, "w1", NAME)
    assert routed.agent.backend.binding != (42, 7)
    assert routed.interaction.mouse.run.call_count == 1 and clock.now < 3.5


@pytest.fixture
def pending(clock, monkeypatch):
    d = sd._SaveDialog.__new__(sd._SaveDialog)
    d.edit = 22
    d.hwnd = 21
    d.g = NS(IsWindowEnabled=lambda h: False)
    d.check = Mock()
    d.choose_format = Mock(return_value=None)
    d.set_name = Mock()
    d._text = Mock(return_value=NAME)
    d.invoke = Mock()
    d.closed = Mock(return_value=False)
    d.agent = NS(backend=NS(), _wait=clock.wait)
    monkeypatch.setattr(sd, "_SaveDialog", lambda _: d)
    return d


def test_utf16_readback_waits_for_queued_input_and_never_retypes(pending, clock):
    pending._text.side_effect = lambda *_: NAME if clock.now >= 0.42 else NAME[:-4]
    result = sd.save_as(pending.agent, NAME)
    assert result.startswith("UNVERIFIED: pending confirmation")
    pending.set_name.assert_called_once_with(NAME)
    pending.invoke.assert_called_once()
    assert 0.42 <= clock.now < 2
    assert pending._text.call_count >= 6
    assert pending._text.call_args.args == (22, len(NAME.encode("utf-16-le")) // 2 + 2)


def test_partial_input_stays_unsubmitted_without_retries(pending, clock):
    pending._text.return_value = NAME[:-2]
    with pytest.raises(RuntimeError, match="readback mismatch"):
        sd.save_as(pending.agent, NAME)
    assert 1.6 <= clock.now < 2
    pending.set_name.assert_called_once()
    pending.invoke.assert_not_called()


def test_late_user_edit_during_format_confirmation_is_caught(pending):
    host = object()
    selected = "PNG (*.png)"
    pending.choose_format.return_value = (host, selected)

    def changed(_):
        pending._text.return_value = r"X:\中文目录\用户自己的文件.png"
        return selected

    pending._selected_format = changed
    with pytest.raises(RuntimeError, match="readback mismatch"):
        sd.save_as(pending.agent, NAME)
    pending.set_name.assert_called_once()
    pending.invoke.assert_not_called()


def test_lost_focus_is_not_treated_as_slow_input(pending, clock):
    pending.check.side_effect = RuntimeError("lost focus")
    with pytest.raises(RuntimeError, match="lost focus"):
        sd.save_as(pending.agent, NAME)
    assert clock.now < 0.2
    pending.invoke.assert_not_called()
    pending._text.assert_not_called()


def test_avoid_enumerating_directory_when_locating_format_host():
    listing = NS(ControlTypeName="ListControl", GetChildren=Mock(side_effect=AssertionError))
    host = NS(
        ControlTypeName="ComboBoxControl",
        AutomationId="FileTypeControlHost",
        IsOffscreen=False,
        IsEnabled=True,
        ProcessId=7,
    )
    root = NS(ControlTypeName="WindowControl", GetChildren=lambda: [listing, host])
    dialog = sd._SaveDialog.__new__(sd._SaveDialog)
    dialog.hwnd = 55
    dialog.owner = (1, 7)
    dialog.auto = NS(ControlFromHandle=lambda _: root, WalkControl=Mock(side_effect=AssertionError))
    assert dialog._type_host() is host
    listing.GetChildren.assert_not_called()


def test_localized_format_labels_and_accelerators():
    assert sd._caption("保存（&S）") == sd._caption("保存(&S)") == "保存"
    assert sd._format_index(["JPEG 图像", "PNG 图片"], 0, ".png") == 1
    assert sd._format_index(["JPEG图像（.jpeg）", "PNG 图片"], 1, ".jpg") == 0
    with pytest.raises(ValueError):
        sd._format_index(["未知图像", "其它图像"], 0, ".png")
