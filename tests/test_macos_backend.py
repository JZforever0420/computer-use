"""AX and Quartz regressions. No desktop reads, input events, or permission prompts."""

import sys
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageGrab

from src.backends.macos import MacOSBackend
from src.execution import PointerRequired, TargetUnavailable
from src.perception import merge_button_labels


class FakeAX(SimpleNamespace):
    kAXErrorAPIDisabled = -25211
    kAXErrorActionUnsupported = -25206
    kAXErrorCannotComplete = -25204
    kCGHIDEventTap = 0

    def __getattr__(self, name):
        if name.startswith("kAX") and name.endswith("Attribute"):
            return name[1:-9]
        raise AttributeError(name)


@pytest.fixture
def mac(monkeypatch):
    nodes = {
        "root": {"AXFocusedApplication": "app"},
        "app": {"AXFocusedWindow": "window", "AXFocusedUIElement": "field"},
        "window": {"AXRole": "AXWindow", "AXTitle": "Demo", "AXChildren": ["field", "button"]},
        "field": {"AXRole": "AXTextField", "AXFocused": True, "AXValue": "", "AXWindow": "window"},
        "button": {"AXRole": "AXButton", "AXDescription": "保存", "AXWindow": "window"},
    }
    api = FakeAX(
        nodes=nodes,
        AXUIElementCreateSystemWide=lambda: "root",
        AXIsProcessTrusted=Mock(return_value=True),
        CGPreflightScreenCaptureAccess=Mock(return_value=True),
        AXUIElementCopyAttributeValue=Mock(side_effect=lambda e, k, _: (0, nodes[e].get(k))),
        AXUIElementIsAttributeSettable=Mock(side_effect=lambda e, k, _: (0, k == "AXValue")),
        AXUIElementCopyElementAtPosition=Mock(return_value=(0, "button")),
        AXUIElementSetAttributeValue=Mock(return_value=0),
        AXUIElementPerformAction=Mock(return_value=0),
        CGEventCreateKeyboardEvent=lambda source, key, down: {"down": down},
        CGEventKeyboardSetUnicodeString=lambda event, n, s: event.update(n=n, s=s),
        CGEventPost=Mock(),
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", api)
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(error=ValueError))
    backend = MacOSBackend()
    backend._gui = Mock()
    backend._gui.isValidKey.side_effect = lambda key: key in {"command", "shift", "s"}
    return backend


def test_unresponsive_system_ax_root_uses_verified_frontmost_pid(mac, monkeypatch):
    workspace = Mock()
    workspace.frontmostApplication.return_value.processIdentifier.return_value = 123
    appkit = SimpleNamespace(
        NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace),
        NSScreen=Mock(), NSWindow=Mock(),
    )
    screen = Mock()
    screen.frame.return_value.size.height = 900
    appkit.NSScreen.screens.return_value = [screen]
    appkit.NSWindow.windowNumberAtPoint_belowWindowWithWindowNumber_.return_value = 9
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    api = mac._as
    api.AXUIElementCreateApplication = Mock(return_value="app")
    api.AXUIElementGetPid = Mock(return_value=(0, 123))
    api.kCGWindowListOptionIncludingWindow = 8
    api.kCGWindowOwnerPID = "owner"
    api.CGWindowListCopyWindowInfo = Mock(return_value=[{"owner": 123}])
    api.AXUIElementCopyAttributeValue.side_effect = (
        lambda e, k, _: (-25204, None) if e == "root" else (0, api.nodes[e].get(k))
    )
    api.AXUIElementCopyElementAtPosition.side_effect = (
        lambda e, *_: (-25204, None) if e == "root" else (0, "button")
    )
    assert mac.window_matches("Demo")
    api.AXUIElementCreateApplication.assert_called_once_with(123)
    assert mac.snapshot()[2].name == "保存"
    assert mac.focus_token() == "field"
    assert mac._hit((10, 20)) == "button"
    api.CGWindowListCopyWindowInfo.assert_called_once_with(8, 9)
    api.CGWindowListCopyWindowInfo.return_value = [{"owner": 777}]
    with pytest.raises(RuntimeError, match="covered"):
        mac._hit((10, 20))
    workspace.frontmostApplication.return_value.processIdentifier.side_effect = [123, 456]
    with pytest.raises(RuntimeError, match="application changed"):
        mac.snapshot()


def test_permissions_are_read_only_and_denials_do_not_look_like_empty_windows(mac, monkeypatch):
    mac._as.AXIsProcessTrusted.return_value = False
    mac._as.CGPreflightScreenCaptureAccess.return_value = False
    assert mac.permissions() == {"accessibility": False, "screen_recording": False}
    with pytest.raises(PermissionError, match="Accessibility"):
        mac.snapshot()
    mac._as.AXUIElementCopyAttributeValue.assert_not_called()
    mac._as.AXIsProcessTrusted.return_value = True
    monkeypatch.setattr(ImageGrab, "grab", Mock(side_effect=AssertionError))
    with pytest.raises(PermissionError, match="Screen Recording"):
        mac.capture()


def test_expose_descriptions_and_static_labels_without_password_values(mac):
    nodes = mac._as.nodes
    nodes["button"]["AXChildren"] = ["caption"]
    nodes["caption"] = {"AXRole": "AXStaticText", "AXValue": "Save"}
    nodes["window"]["AXChildren"] += ["secure", "body"]
    nodes["secure"] = {
        "AXRole": "AXTextField", "AXSubrole": "AXSecureTextField", "AXChildren": ["secret"]
    }
    nodes["body"] = {"AXRole": "AXTextArea", "AXValue": "private document"}
    tree = merge_button_labels(mac.snapshot())
    assert tree[2].name == "保存" and tree[2].aliases == ["Save"]
    assert "set_value" in tree[1].actions
    assert tree[3].role == "AXTextArea" and not tree[3].value
    reads = [c.args[:2] for c in mac._as.AXUIElementCopyAttributeValue.call_args_list]
    assert ("secure", "AXValue") not in reads and ("body", "AXValue") not in reads
    assert not any(node == "secret" for node, _ in reads)


def test_only_an_explicitly_unsupported_press_permits_pointer_fallback(mac):
    button = mac.snapshot()[2]
    mac._as.AXUIElementPerformAction.return_value = -25206
    with pytest.raises(PointerRequired):
        mac.invoke(button.id)
    mac._as.AXUIElementPerformAction.return_value = -25204
    with pytest.raises(RuntimeError, match="AXPress failed"):
        mac.invoke(button.id)
    mac._as.nodes["button"]["AXDescription"] = "删除"
    with pytest.raises(TargetUnavailable, match="changed"):
        mac.invoke(button.id)
    assert mac._as.AXUIElementPerformAction.call_count == 2


def test_command_alias_validated_before_any_key(mac):
    mac.press(["cmd", "s"])
    mac._gui.hotkey.assert_called_once_with("command", "s")
    with pytest.raises(TargetUnavailable):
        mac.press(["command", "nonexistent"])
    assert mac._gui.hotkey.call_count == 1
    mac._gui.press.assert_not_called()


def test_quartz_preserves_utf16_and_reports_readback_without_echo(mac):
    text = "a b中🙂01234文\nΩ"
    field = mac.snapshot()[1]

    def post(tap, event):
        if event["down"]:
            mac._as.nodes["field"]["AXValue"] += event["s"]

    mac._as.CGEventPost.side_effect = post
    result = mac.type_text(text.replace("\n", "\r\n"), field.id)
    calls = [c.args[1] for c in mac._as.CGEventPost.call_args_list]
    assert [e["down"] for e in calls] == [True, False, True, False]
    assert [e["n"] for e in calls] == [11, 11, 3, 3]
    assert mac._as.nodes["field"]["AXValue"] == text
    assert "verified by field readback" in result and text not in result


def test_write_only_once_when_native_insertion_fails(mac):
    mac._as.AXUIElementIsAttributeSettable.side_effect = lambda *args: (0, True)
    mac._as.AXUIElementSetAttributeValue.return_value = -25204
    with pytest.raises(RuntimeError, match="AXUIElementSetAttributeValue"):
        mac.type_text("中文")
    mac._as.AXUIElementSetAttributeValue.assert_called_once_with("field", "AXSelectedText", "中文")
    mac._as.CGEventPost.assert_not_called()


@pytest.mark.parametrize("reason", ["stopped", "focus"])
def test_interrupted_input_never_replays_or_continues_in_another_field(mac, reason):
    def post(tap, event):
        if not event["down"]:
            if reason == "focus":
                mac._as.nodes["app"]["AXFocusedUIElement"] = "button"
            else:
                mac.stop_check = lambda: "stopped"

    mac._as.CGEventPost.side_effect = post
    with pytest.raises((RuntimeError, InterruptedError), match="focus changed|stopped"):
        mac.type_text("0123456789中文")
    assert mac._as.CGEventPost.call_count == 2


def test_stale_or_password_fields_receive_no_input(mac):
    field = mac.snapshot()[1]
    mac._as.nodes["field"]["AXSubrole"] = "AXSecureTextField"
    with pytest.raises(TargetUnavailable):
        mac.set_value(field.id, "x")
    with pytest.raises(TargetUnavailable):
        mac.type_text("x")
    mac._as.AXUIElementSetAttributeValue.assert_not_called()
    mac._as.CGEventPost.assert_not_called()


def test_pointer_identity_includes_focus_and_rejects_covered_windows(mac):
    initial = deepcopy(mac.pointer_identity((10, 30)))
    mac._as.nodes["app"]["AXFocusedUIElement"] = "button"
    assert initial != mac.pointer_identity((10, 30))
    mac._as.nodes["button"]["AXWindow"] = "another"
    with pytest.raises(RuntimeError, match="covered"):
        mac.move_to(10, 30)
    mac._gui.moveTo.assert_not_called()


def test_retina_crop_and_window_move_rejection(mac, monkeypatch):
    mac._bounds = Mock(return_value=(-100, 20, 250, 120))
    grab = Mock(return_value=Image.new("RGB", (100, 40)))
    monkeypatch.setattr(ImageGrab, "grab", grab)
    image, origin = mac.capture((-150, 20, 100, 20))
    grab.assert_called_once_with(bbox=(-100, 20, -50, 40))
    assert image.size == (50, 20) and origin == (-100, 20)
    mac._bounds.side_effect = [(-100, 20, 250, 120), (-99, 20, 250, 120)]
    with pytest.raises(RuntimeError, match="moved"):
        mac.capture()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS native PyObjC")
def test_native_ax_value_and_in_memory_unicode_event(monkeypatch):
    import ApplicationServices as api

    mac = MacOSBackend()
    data = {
        api.kAXPositionAttribute: api.AXValueCreate(api.kAXValueCGPointType, (-15.0, 23.0)),
        api.kAXSizeAttribute: api.AXValueCreate(api.kAXValueCGSizeType, (90.0, 36.0)),
    }
    monkeypatch.setattr(mac, "_attr", lambda e, k: data[k])
    assert mac._bounds(None) == (-15, 23, 90, 36)
    event = api.CGEventCreateKeyboardEvent(None, 0, True)
    api.CGEventKeyboardSetUnicodeString(event, 4, "测🙂试")
    assert api.CGEventKeyboardGetUnicodeString(event, 20, None, None) == (4, "测🙂试")
