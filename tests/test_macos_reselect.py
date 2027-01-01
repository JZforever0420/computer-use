"""Recover a selected document using simulated Mac processes and AX windows."""

from unittest.mock import Mock

import pytest
from test_macos_backend import mac, running_editor  # noqa: F401

from src.backends import mac_launch
from src.backends.macos import WindowBindingLost
from src.execution import TargetUnavailable

EDITOR = "com.apple.TextEdit"


@pytest.fixture
def editor(mac, running_editor):
    mac.switch_app(EDITOR, "Demo")
    api = mac._as
    api.AXUIElementSetAttributeValue.reset_mock()
    api.nodes["second"] = {"AXRole": "AXWindow", "AXTitle": "Second"}
    api.nodes["app"].update(AXWindows=["second", "window"], AXFocusedWindow="second")
    api.nodes["field"]["AXWindow"] = "second"

    def raise_window(window, action):
        assert action == "AXRaise"
        api.nodes["app"]["AXFocusedWindow"] = window
        api.nodes["field"]["AXWindow"] = window
        return 0

    api.AXUIElementPerformAction.side_effect = raise_window
    return mac


@pytest.mark.parametrize("title", ["", "Demo"])
@pytest.mark.parametrize("other", ["Second", "Demo"])
def test_recover_original_even_if_a_second_document_is_in_front(editor, title, other):
    api = editor._as
    api.nodes["second"]["AXTitle"] = other
    with pytest.raises(WindowBindingLost):
        editor.snapshot()
    editor.begin_switch()  # The MCP resets state before arming the stop listener.
    assert "Active window" in editor.switch_app(EDITOR, title)
    api.AXUIElementPerformAction.assert_called_once_with("window", "AXRaise")
    assert editor._focused_window() == "window"


@pytest.mark.parametrize("case", ["closed", "renamed", "other_title", "same_title"])
def test_recovery_never_substitutes_another_document_after_a_failure(editor, case):
    api = editor._as
    if case == "closed":
        api.nodes["app"]["AXWindows"] = []
    elif case == "renamed":
        api.nodes["window"]["AXTitle"] = "Renamed"
    else:
        api.nodes["app"]["AXWindows"] = ["second"]
    if case in {"same_title", "renamed"}:
        api.nodes["second"]["AXTitle"] = "Demo"
    # A failed attempt to select a different target must not erase the original.
    with pytest.raises(TargetUnavailable):
        editor.switch_app(EDITOR, "Missing")
    for title in ("Demo", ""):
        editor.begin_switch()
        with pytest.raises(TargetUnavailable, match="Original window"):
            editor.switch_app(EDITOR, title)
        with pytest.raises(WindowBindingLost):
            editor.snapshot()
    api.AXUIElementPerformAction.assert_not_called()
    api.AXUIElementSetAttributeValue.assert_not_called()
    api.CGEventPost.assert_not_called()


@pytest.mark.parametrize("case", ["quit", "restarted"])
def test_recovery_does_not_relaunch_or_adopt_another_process(editor, running_editor, monkeypatch, case):
    launch = Mock()
    monkeypatch.setattr(mac_launch, "launch_if_needed", launch)
    apps = running_editor.runningApplicationsWithBundleIdentifier_.return_value
    if case == "quit":
        apps.clear()
    else:
        apps[0].processIdentifier.return_value = 43
        editor._as.AXUIElementGetPid.return_value = (0, 43)
    with pytest.raises(TargetUnavailable, match="Original application"):
        editor.switch_app(EDITOR, launch=True)
    launch.assert_not_called()
    editor._as.AXUIElementPerformAction.assert_not_called()
    editor._as.AXUIElementSetAttributeValue.assert_not_called()


def test_explicit_target_change_then_release(editor):
    assert "Second" in editor.switch_app(EDITOR, "Second")
    assert "Second" in editor.switch_app(EDITOR)
    assert editor._focused_window() == "second"
    editor._as.nodes["app"]["AXWindows"] = ["window"]
    editor._as.nodes["window"]["AXTitle"] = "Second"
    with pytest.raises(TargetUnavailable, match="Original window"):
        editor.switch_app(EDITOR, "Second")
    assert "Released" in editor.switch_app("")
    assert "Second" in editor.switch_app(EDITOR, "Second")
    assert editor._focused_window() == "window"


def test_window_replaced_during_activation_does_not_become_the_new_binding(editor):
    api = editor._as

    def replaced(window, action):
        api.nodes["second"]["AXTitle"] = "Demo"
        api.nodes["app"]["AXWindows"] = ["second"]
        return 0

    api.AXUIElementPerformAction.side_effect = replaced
    with pytest.raises(TargetUnavailable, match="verify"):
        editor.switch_app(EDITOR, "Demo")
    with pytest.raises(TargetUnavailable, match="Original window"):
        editor.switch_app(EDITOR)
    api.AXUIElementPerformAction.assert_called_once_with("window", "AXRaise")
    with pytest.raises(WindowBindingLost):
        editor.check_foreground()
