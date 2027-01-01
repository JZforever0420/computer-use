"""AX and Quartz regressions. No desktop reads, input events, or permission prompts."""

import sys
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageGrab

from src.backends import mac_pacing
from src.backends.macos import MacOSBackend, WindowBindingLost
from src.execution import PointerRequired, TargetUnavailable
from src.perception import merge_button_labels


class FakeAX(SimpleNamespace):
    kAXErrorAPIDisabled = -25211
    kAXErrorActionUnsupported = -25206
    kAXErrorCannotComplete = -25204
    kAXErrorAttributeUnsupported = -25205
    kAXErrorNoValue = -25212
    kCGHIDEventTap = 0
    kCGEventFlagMaskCommand = 1 << 20
    kCGEventFlagMaskControl = 1 << 18
    kCGEventFlagMaskAlternate = 1 << 19
    kCGEventFlagMaskShift = 1 << 17

    def __getattr__(self, name):
        if name.startswith("kAX") and name.endswith("Attribute"):
            return name[1:-9]
        raise AttributeError(name)


@pytest.fixture
def mac(monkeypatch):
    if sys.platform == "darwin":
        # Import the real Cocoa segmenter before replacing the AX test modules.
        import Foundation  # noqa: F401
    else:
        # Non-Mac tests use single-codepoint examples only.
        monkeypatch.setattr(mac_pacing, "graphemes", iter)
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
        CGEventCreateKeyboardEvent=lambda source, key, down: {"down": down, "code": key},
        CGEventSetFlags=lambda event, flags: event.update(flags=flags),
        CGEventKeyboardSetUnicodeString=lambda event, n, s: event.update(n=n, s=s),
        CGEventPost=Mock(),
    )
    monkeypatch.setitem(sys.modules, "ApplicationServices", api)
    monkeypatch.setitem(sys.modules, "objc", SimpleNamespace(error=ValueError))
    backend = MacOSBackend()
    backend._pause = Mock(side_effect=lambda _: backend._check_stop())
    backend._gui = Mock()
    backend._gui.isValidKey.side_effect = lambda key: key in {"command", "shift", "s", "a"}
    backend._gui.isShiftCharacter.return_value = False
    backend._gui.platformModule.keyboardMapping = {"s": 1, "a": 0}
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
    api.nodes["app"]["AXFrontmost"] = True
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
    events = [c.args[1] for c in mac._as.CGEventPost.call_args_list]
    mask = mac._as.kCGEventFlagMaskCommand
    assert events == [{"code": 1, "down": d, "flags": mask if d else 0} for d in (True, False)]
    with pytest.raises(TargetUnavailable):
        mac.press(["command", "nonexistent"])
    with pytest.raises(TargetUnavailable):
        mac.press(["command", "s", "a"])
    assert mac._as.CGEventPost.call_count == 2
    mac._gui.hotkey.assert_not_called()
    mac._gui.press.assert_not_called()


def test_command_a_keycode_zero_and_multiple_flags(mac):
    mac.press(["⌘", "shift", "a"])
    events = [c.args[1] for c in mac._as.CGEventPost.call_args_list]
    mask = mac._as.kCGEventFlagMaskCommand | mac._as.kCGEventFlagMaskShift
    assert events == [{"code": 0, "down": d, "flags": mask if d else 0} for d in (True, False)]


def test_tab_does_not_inherit_chord_modifiers(mac):
    mac._gui.isValidKey.side_effect = lambda key: key == "tab"
    mac._gui.platformModule.keyboardMapping = {"tab": 48}
    mac.press(["tab"])
    events = [c.args[1] for c in mac._as.CGEventPost.call_args_list]
    assert events == [{"code": 48, "down": d, "flags": 0} for d in (True, False)]


def test_quartz_preserves_utf16_and_reports_readback_without_echo(mac):
    text = "a b中🙂01234文\nΩ"
    field = mac.snapshot()[1]

    def post(tap, event):
        if event["down"]:
            mac._as.nodes["field"]["AXValue"] += event["s"]

    mac._as.CGEventPost.side_effect = post
    result = mac.type_text(text.replace("\n", "\r\n"), field.id)
    calls = [c.args[1] for c in mac._as.CGEventPost.call_args_list]
    assert [e["down"] for e in calls] == [True, False] * len(text)
    assert all(e["flags"] == 0 for e in calls)
    assert [e["n"] for e in calls] == [len(c.encode("utf-16-le")) // 2 for c in text for _ in range(2)]
    assert [e["s"] for e in calls[::2]] == list(text)
    assert mac._as.nodes["field"]["AXValue"] == text
    assert "verified by field readback" in result and text not in result


def test_write_only_once_when_native_insertion_fails(mac):
    mac._as.AXUIElementIsAttributeSettable.side_effect = lambda *args: (0, True)
    mac._as.AXUIElementSetAttributeValue.return_value = -25204
    with pytest.raises(RuntimeError, match="AXUIElementSetAttributeValue"):
        mac.type_text("中文")
    mac._as.AXUIElementSetAttributeValue.assert_called_once_with("field", "AXSelectedText", "中")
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


@pytest.mark.parametrize("end", [(490, 200), (10, 2), (-120, 30), (33, 29), (32, 29)])
def test_pointer_trajectory_has_precise_landing_and_unique_deadlines(end):
    start = (32, 29)
    path = list(mac_pacing.trajectory(start, end, (-130, 0, 700, 220)))
    if end == start:
        assert not path
        return
    assert path[-1][1] == end
    assert all(a[0] < b[0] and a[1] != b[1] for a, b in zip(path, path[1:]))
    assert all(0 < t <= 0.81 and -130 <= x < 570 and 0 <= y < 220 for t, (x, y) in path)
    if end == (490, 200):
        assert len(path) > 10
        # A curved trajectory, with larger steps near the middle.
        mid = len(path) // 2
        assert path[mid][1][0] - path[mid - 1][1][0] > path[1][1][0] - path[0][1][0]
        assert any(abs((x - 32) * 171 - (y - 29) * 458) > 4000 for _, (x, y) in path)


def wire_pointer(mac, interrupt=None):
    mac._gui.position.return_value = (45, 30)
    mac._bounds = lambda e: (160, 70, 60, 40) if e == "button" else (0, 0, 450, 320)

    def step(x, y, *, _pause):
        assert not _pause
        mac._gui.position.return_value = (x, y)
        if interrupt:
            interrupt()

    mac._gui.moveTo.side_effect = step


@pytest.mark.parametrize("reason", ["physical_pointer", "stop", "focus", "window", "covered"])
def test_pointer_interruption_never_repositions_or_clicks(mac, reason):
    def interrupt():
        if reason == "physical_pointer":
            mac._gui.position.return_value = (300, 200)
        elif reason == "stop":
            mac.stop_check = lambda: "stopped"
        elif reason == "window":
            mac._as.nodes["app"]["AXFocusedWindow"] = "other"
        elif reason == "covered":
            mac._as.nodes["button"]["AXWindow"] = "other"
        else:
            mac._as.nodes["app"]["AXFocusedUIElement"] = "button"

    wire_pointer(mac, interrupt)
    with pytest.raises((RuntimeError, InterruptedError)):
        mac.invoke(mac.snapshot()[2].id)
    if reason != "covered":
        assert mac._gui.moveTo.call_count == 1
    mac._gui.click.assert_not_called()
    mac._as.AXUIElementPerformAction.assert_not_called()


def test_native_press_follows_trajectory_exactly_once(mac):
    wire_pointer(mac)
    mac.invoke(mac.snapshot()[2].id)
    assert mac._gui.moveTo.call_count > 5
    assert mac.position() == (190, 90)
    mac._as.AXUIElementPerformAction.assert_called_once_with("button", "AXPress")
    mac._gui.click.assert_not_called()


def test_rhythm_has_word_and_sentence_pauses_and_bounded_total_delay():
    steps = mac_pacing.typing_steps("abc def, yes.\nOK", paced=True, native=True)
    delays = [pause for pause, _ in steps]
    assert delays[0] == 0 and 0 < delays[3] < delays[1] < delays[4] < delays[8] < delays[13]
    for native in (True, False):
        text = "abcdefghijklmnop! " * 150
        groups = mac_pacing.typing_steps(text, paced=True, native=native)
        assert "".join(chunk for _, chunk in groups) == text
        assert 0 < sum(t for t, _ in groups) <= 10.00001
        assert len(groups) < len(text)


@pytest.mark.skipif(sys.platform != "darwin", reason="Cocoa text segmentation")
@pytest.mark.usefixtures("accept_field_edits")
def test_mac_pacing_preserves_composed_characters_across_native_and_quartz(mac):
    pieces = ["e\u0301", "🇨🇳", "👩🏽‍💻", "。", "好"]
    text = "".join(pieces)
    assert list(mac_pacing.graphemes(text)) == pieces
    mac.type_text(text)
    events = [c.args[1] for c in mac._as.CGEventPost.call_args_list]
    assert [e["s"] for e in events if e["down"]] == pieces
    assert all(e["n"] == len(e["s"].encode("utf-16-le")) // 2 for e in events)
    mac._as.AXUIElementIsAttributeSettable.side_effect = lambda *a: (0, True)
    mac.type_text(text)
    calls = mac._as.AXUIElementSetAttributeValue.call_args_list
    assert [call.args[2] for call in calls] == pieces


@pytest.mark.parametrize("reason", ["focus", "protected", "denied", "stop", "disabled"])
def test_partial_ax_edit_is_never_reported_as_not_executed(mac, reason):
    api = mac._as
    api.AXUIElementIsAttributeSettable.side_effect = lambda *a: (0, True)

    def insert(control, attr, fragment):
        assert (control, attr, fragment) == ("field", "AXSelectedText", "a")
        if reason == "focus":
            api.nodes["app"]["AXFocusedUIElement"] = "button"
        elif reason == "protected":
            api.nodes["field"]["AXProtectedContent"] = True
        elif reason == "denied":
            api.AXUIElementIsAttributeSettable.side_effect = lambda *a: (0, False)
        elif reason == "disabled":
            api.nodes["field"]["AXEnabled"] = False
        else:
            mac.stop_check = lambda: "stopped"
        return 0

    api.AXUIElementSetAttributeValue.side_effect = insert
    with pytest.raises((InterruptedError, RuntimeError), match="1/3.*Do not replay") as error:
        mac.type_text("abc")
    assert "abc" not in str(error.value)
    assert not isinstance(error.value, TargetUnavailable)
    api.AXUIElementSetAttributeValue.assert_called_once()
    api.CGEventPost.assert_not_called()


@pytest.mark.usefixtures("accept_field_edits")
def test_atomic_replacement_and_opt_out_do_not_stream(mac):
    api = mac._as
    api.AXUIElementIsAttributeSettable.side_effect = lambda *a: (0, True)
    field = mac.snapshot()[1]
    mac.set_value(field.id, "replace")
    api.AXUIElementSetAttributeValue.assert_called_once_with("field", "AXValue", "replace")
    api.AXUIElementSetAttributeValue.reset_mock()
    mac.paced = False
    mac.type_text("whole text")
    api.AXUIElementSetAttributeValue.assert_called_once_with("field", "AXSelectedText", "whole text")
    mac.move_to(20, 40)
    mac._gui.moveTo.assert_called_once_with(20, 40)


def test_landing_patch_never_selects_another_window_or_an_ambiguous_surface(mac, monkeypatch):
    from io import BytesIO

    data = BytesIO()
    Image.new("RGB", (60, 40), "blue").save(data, "PNG")
    rep = Mock()
    rep.alloc.return_value.initWithCGImage_.return_value.representationUsingType_properties_.return_value = data.getvalue()
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSBitmapImageFileTypePNG=4, NSBitmapImageRep=rep,
    ))
    rect = {"X": 10, "Y": 10, "Width": 100, "Height": 80}
    windows = [{"id": 8, "pid": 999, "bounds": rect}, {"id": 5, "pid": 1, "bounds": rect}]
    quartz = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1, kCGWindowListOptionIncludingWindow=8,
        kCGWindowNumber="id", kCGWindowOwnerPID="pid", kCGWindowBounds="bounds",
        kCGWindowImageBoundsIgnoreFraming=1, kCGWindowImageNominalResolution=16,
        CGWindowListCopyWindowInfo=lambda *_: windows, CGWindowListCreateImage=Mock(),
    )
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    mac._as.AXUIElementGetPid = Mock(return_value=(0, 1))
    mac._bounds = Mock(return_value=(10, 10, 100, 80))
    mac.capture = Mock(return_value="visible area")
    region = (-10, -10, 50, 40)
    image, origin = mac.capture_landing(region)
    quartz.CGWindowListCreateImage.assert_called_once_with(((10, 10), (30, 20)), 8, 5, 17)
    assert origin == (10, 10) and image.size == (30, 20)
    windows.append({"id": 7, "pid": 1, "bounds": rect})
    assert mac.capture_landing(region) == "visible area"
    mac.capture.assert_called_once_with(region)
    mac._as.nodes["button"]["AXWindow"] = "another"
    with pytest.raises(RuntimeError, match="covered"):
        mac.capture_landing(region)
    assert quartz.CGWindowListCreateImage.call_count == 1
    mac._as.CGPreflightScreenCaptureAccess.return_value = False
    with pytest.raises(PermissionError, match="Screen Recording"):
        mac.capture_landing(region)


@pytest.fixture
def running_editor(mac, monkeypatch):
    app = Mock()
    app.bundleIdentifier.return_value = "com.apple.TextEdit"
    app.processIdentifier.return_value = 42
    app.isTerminated.return_value = False
    lookup = Mock()
    lookup.runningApplicationsWithBundleIdentifier_.return_value = [app]
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSRunningApplication=lookup))
    api = mac._as
    api.nodes["app"]["AXWindows"] = ["window"]
    api.nodes["field"].update(AXRole="AXTextArea", AXNumberOfCharacters=0)
    api.nodes["other_app"] = {"AXFocusedWindow": "other_window"}
    api.nodes["other_window"] = {"AXRole": "AXWindow", "AXTitle": "Demo"}
    api.nodes["root"]["AXFocusedApplication"] = "other_app"
    api.AXUIElementCreateApplication = Mock(return_value="app")
    api.AXUIElementGetPid = Mock(return_value=(0, 42))
    api.kAXRaiseAction = "AXRaise"

    def activate(element, attr, value):
        assert (element, attr, value) == ("app", "AXFrontmost", True)
        api.nodes["root"]["AXFocusedApplication"] = "app"
        api.nodes["app"]["AXFrontmost"] = True
        return 0

    api.AXUIElementSetAttributeValue.side_effect = activate
    return lookup


def test_switch_checks_owner_empty_state_and_invalidates_old_controls(mac, running_editor):
    old = mac.snapshot()[0].id
    assert "empty=True" in mac.switch_app("com.apple.TextEdit", "Demo")
    mac._as.AXUIElementSetAttributeValue.assert_called_once()
    mac._as.AXUIElementPerformAction.assert_not_called()
    assert not any(c.args[:2] == ("field", "AXValue")
                   for c in mac._as.AXUIElementCopyAttributeValue.call_args_list)
    with pytest.raises(TargetUnavailable, match="Unknown element"):
        mac._element(old)
    mac._as.nodes["field"]["AXNumberOfCharacters"] = 3
    assert "empty=False" in mac.switch_app("com.apple.TextEdit")
    mac._as.nodes["field"]["AXProtectedContent"] = True
    assert "empty=" not in mac.switch_app("com.apple.TextEdit")
    mac._as.nodes["root"]["AXFocusedApplication"] = "other_app"
    assert not mac.window_matches("Demo")  # Same title, different AX window.
    with pytest.raises(WindowBindingLost):
        mac.snapshot()
    assert "Released" in mac.switch_app("")
    assert mac.window_matches("Demo")


@pytest.mark.parametrize("case", [
    "absent", "multiple", "fragment", "duplicate", "minimized", "wrong_pid",
    "sheet", "missing_id", "terminated", "wrong_id",
])
def test_bad_switch_never_activates_or_falls_through(mac, running_editor, case):
    api = mac._as
    apps = running_editor.runningApplicationsWithBundleIdentifier_.return_value
    if case == "absent":
        apps.clear()
    elif case == "multiple":
        apps.append(apps[0])
    elif case == "duplicate":
        api.nodes["app"]["AXWindows"].append("other_window")
    elif case == "minimized":
        api.nodes["window"]["AXMinimized"] = True
    elif case == "wrong_pid":
        api.AXUIElementGetPid.return_value = (0, 51)
    elif case == "sheet":
        api.nodes["button"]["AXRole"] = "AXSheet"
    elif case == "terminated":
        apps[0].isTerminated.return_value = True
    elif case == "wrong_id":
        apps[0].bundleIdentifier.return_value = "com.example.Unrelated"
    with pytest.raises(TargetUnavailable):
        mac.switch_app("" if case == "missing_id" else "com.apple.TextEdit",
                       "Dem" if case == "fragment" else "Demo")
    with pytest.raises(WindowBindingLost):
        mac.check_foreground()
    api.AXUIElementSetAttributeValue.assert_not_called()
    api.AXUIElementPerformAction.assert_not_called()
    api.CGEventPost.assert_not_called()


def test_switch_raises_only_the_requested_window(mac, running_editor):
    api = mac._as
    api.nodes["second"] = {"AXRole": "AXWindow", "AXTitle": "Second"}
    api.nodes["app"].update(AXWindows=["second", "window"], AXFocusedWindow="second")

    def do_raise(window, action):
        assert (window, action) == ("window", "AXRaise")
        api.nodes["app"]["AXFocusedWindow"] = window
        return 0

    api.AXUIElementPerformAction.side_effect = do_raise
    assert "Active window" in mac.switch_app("com.apple.TextEdit", "Demo")
    api.AXUIElementPerformAction.assert_called_once()


def test_switch_timeout_and_stop_do_not_repeat_activation(mac, running_editor):
    api = mac._as
    api.AXUIElementSetAttributeValue.side_effect = None  # Request accepted, focus unchanged.
    with pytest.raises(TargetUnavailable, match="verify"):
        mac.switch_app("com.apple.TextEdit", "Demo")
    mac.stop_check = lambda: "stop"
    with pytest.raises(InterruptedError):
        mac.switch_app("com.apple.TextEdit", "Demo")
    api.AXUIElementSetAttributeValue.assert_called_once()
    api.CGEventPost.assert_not_called()


@pytest.mark.parametrize("case", ["new_sheet", "foreign_focus", "timeout"])
def test_bound_window_rechecked_before_any_input(mac, running_editor, case):
    mac.switch_app("com.apple.TextEdit", "Demo")
    api = mac._as
    if case == "new_sheet":
        api.nodes["button"]["AXRole"] = "AXSheet"
    elif case == "foreign_focus":
        api.nodes["field"]["AXWindow"] = "other_window"
    else:
        base = api.AXUIElementCopyAttributeValue.side_effect
        api.AXUIElementCopyAttributeValue.side_effect = (
            lambda e, k, out: (-25204, None) if k == "AXChildren" else base(e, k, out)
        )
    with pytest.raises(WindowBindingLost):
        mac.press(["cmd", "a"])
    assert not mac.window_matches("Demo")
    api.CGEventPost.assert_not_called()


def test_bound_window_lost_after_update_is_unverified(mac, running_editor, tmp_path):
    from src.agent import Agent
    from src.models import Action

    mac.switch_app("com.apple.TextEdit", "Demo")
    agent = Agent(backend=mac, output_dir=tmp_path)
    obs = mac.observe()
    field = next(el for el in obs.elements if el.role == "AXTextArea")

    def replace_once(control, name, text):
        mac._as.nodes["root"]["AXFocusedApplication"] = "other_app"
        return 0

    mac._as.AXUIElementSetAttributeValue.reset_mock()
    mac._as.AXUIElementSetAttributeValue.side_effect = replace_once
    result = agent.perform(Action(kind="set_value", element_id=field.id, text="demo"), obs)
    assert not result.ok and result.failure == "unverified"
    mac._as.AXUIElementSetAttributeValue.assert_called_once()


def test_switch_bypasses_stale_workspace_only_when_target_is_really_frontmost(mac, running_editor):
    api = mac._as
    api.AXUIElementCopyAttributeValue.side_effect = (
        lambda e, k, _: (-25204, None) if e == "root" else (0, api.nodes[e].get(k))
    )
    api.nodes["app"]["AXFrontmost"] = False
    # No NSWorkspace available in the fake AppKit module.
    assert "empty=True" in mac.switch_app("com.apple.TextEdit", "Demo")
    assert mac.window_matches("Demo")
    assert mac.focus_token() == "field"
    api.nodes["app"]["AXFrontmost"] = False
    assert not mac.window_matches("Demo")
    with pytest.raises(WindowBindingLost):
        mac.snapshot()


@pytest.mark.parametrize("case", ["cold", "running", "pid", "timeout", "race", "stop", "title"])
def test_cold_start_is_single_and_pinned(mac, running_editor, monkeypatch, case):
    from src.backends import mac_launch

    bundle_id = "com.apple.TextEdit"
    lookup = running_editor.runningApplicationsWithBundleIdentifier_
    running = lookup.return_value[0]
    running.isFinishedLaunching.return_value = True
    running.bundleURL.return_value = "verified-url"
    workspace = Mock()
    config = Mock()
    monkeypatch.setattr(sys.modules["AppKit"], "NSWorkspace", SimpleNamespace(
        sharedWorkspace=lambda: workspace), raising=False)
    monkeypatch.setattr(sys.modules["AppKit"], "NSWorkspaceOpenConfiguration",
                        SimpleNamespace(configuration=lambda: config), raising=False)
    monkeypatch.setattr(mac_launch, "_installed_url", Mock(return_value="verified-url"))
    api = mac._as
    dispatched = workspace.openApplicationAtURL_configuration_completionHandler_

    def open_app(url, options, completion):
        assert url == "verified-url" and options is config
        api.nodes["root"]["AXFocusedApplication"] = "app"
        lookup.side_effect = None
        if case == "timeout":
            return
        if case == "pid":
            lookup.return_value = [Mock(wraps=running)]
            lookup.return_value[0].processIdentifier.return_value = 77
        completion(running, None)

    dispatched.side_effect = open_app
    if case != "running":
        lookup.side_effect = [[], [running] if case == "race" else [], *[[running]] * 6]
    if case == "timeout":
        monkeypatch.setattr(mac_launch, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 9])))
    if case == "stop":
        mac.stop_check = Mock(side_effect=[None, "stopped"])
        with pytest.raises(InterruptedError):
            mac.switch_app(bundle_id, launch=True)
        dispatched.assert_not_called()
        return
    if case in ("timeout", "pid"):
        with pytest.raises(TargetUnavailable, match="launch|Launch"):
            mac.switch_app(bundle_id, launch=True)
        with pytest.raises(WindowBindingLost):
            mac.check_foreground()
    else:
        result = mac.switch_app(bundle_id, launch=True)
        assert "empty=True" in result
        assert result.startswith("Launched.") == (case not in {"running", "race"})
        if case == "title":
            api.nodes["window"]["AXTitle"] = "Another document"
            with pytest.raises(WindowBindingLost):
                mac.snapshot()
    if case in {"running", "race"}:
        dispatched.assert_not_called()
    else:
        dispatched.assert_called_once()
        config.setCreatesNewApplicationInstance_.assert_called_once_with(False)
        config.setAllowsRunningApplicationSubstitution_.assert_called_once_with(False)
        api.AXUIElementSetAttributeValue.assert_not_called()
    api.CGEventPost.assert_not_called()


@pytest.mark.parametrize("bundle_id", [
    "file:///Applications/Demo.app", "/tmp/Test.app", "com.demo.App --flag",
    "com.demo;anything", "com.tencent.xinWeChat", "com.example.one",
])
def test_cold_start_rejects_invalid_or_ambiguous_installations(mac, running_editor, monkeypatch, bundle_id):
    from src.backends import mac_launch

    workspace = Mock()
    running_editor.runningApplicationsWithBundleIdentifier_.return_value = []
    monkeypatch.setattr(sys.modules["AppKit"], "NSWorkspace", SimpleNamespace(
        sharedWorkspace=lambda: workspace), raising=False)
    monkeypatch.setattr(sys.modules["AppKit"], "NSWorkspaceOpenConfiguration", Mock(), raising=False)
    urls = [Mock() for _ in range(2)]
    for item, name in zip(urls, ["One", "Two"]):
        item.path.return_value = f"/Applications/{name}.app"
    workspace.URLsForApplicationsWithBundleIdentifier_.return_value = urls
    bundle = Mock()
    bundle.bundleIdentifier.return_value = "com.example.one"
    bundle.objectForInfoDictionaryKey_.return_value = "APPL"
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSBundle=SimpleNamespace(bundleWithURL_=lambda url: bundle)))
    monkeypatch.setattr(mac_launch.Path, "resolve", lambda p: p)
    with pytest.raises(TargetUnavailable):
        mac.switch_app(bundle_id, launch=True)
    workspace.openApplicationAtURL_configuration_completionHandler_.assert_not_called()


def test_switch_rechecks_identity_before_dispatch(mac, running_editor):
    old = mac._select_running_window
    running, app, window = old("com.apple.TextEdit", "")
    mac._select_running_window = Mock(side_effect=[
        (running, app, window), (running, app, "other_window"),
    ])
    with pytest.raises(TargetUnavailable, match="changed"):
        mac.switch_app("com.apple.TextEdit")
    mac._as.AXUIElementSetAttributeValue.assert_not_called()
    mac._as.AXUIElementPerformAction.assert_not_called()


@pytest.mark.parametrize("when", ["before_request", "before_post", "protected", "secure_role"])
def test_key_rechecks_observed_focus(mac, when):
    mac.snapshot()
    mac.require_key_focus()
    nodes = mac._as.nodes
    if when == "before_request":
        nodes["app"]["AXFocusedUIElement"] = "button"
    elif when == "before_post":
        mac._gui.failSafeCheck.side_effect = lambda: nodes["app"].update(AXFocusedUIElement="button")
    elif when == "secure_role":
        nodes["field"]["AXRole"] = "AXSecureTextField"
    else:
        nodes["field"]["AXProtectedContent"] = True
    with pytest.raises(TargetUnavailable, match="focus"):
        mac.press(["cmd", "a"])
    mac._as.CGEventPost.assert_not_called()
    mac._gui.press.assert_not_called()


def test_scroll_rechecks_same_window_control_after_hover(mac):
    from src.models import Action

    wire_pointer(mac)
    target = mac.snapshot()[2]
    action = Action(kind="scroll", x=190, y=90, amount=2, element_id=target.id)
    mac.scroll_target(action, None, None)
    mac._gui.scroll.assert_called_once_with(-2)
    mac._gui.scroll.reset_mock()
    mac.move_to = lambda *_: mac._as.nodes["button"].update(AXDescription="Different")
    with pytest.raises(TargetUnavailable, match="changed"):
        mac.scroll_target(action, None, None)
    mac._gui.scroll.assert_not_called()


def test_replan_refreshes_only_original_window_and_redacts_values(mac, tmp_path, monkeypatch):
    from src import mcp_server as server
    from src.agent import Agent

    agent = Agent(backend=mac, output_dir=tmp_path)
    monkeypatch.setattr(server, "_get_agent", lambda: agent)
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(server, "_arm", Mock())
    monkeypatch.setattr(server, "_armed_until", 0)
    monkeypatch.setattr(server, "_snapshot", mac.observe())
    previous = server._snapshot.elements[1].id
    mac._as.nodes["field"].update(AXValue="private value", AXFocused=False)
    mac._as.nodes["app"]["AXFocusedUIElement"] = "button"
    mac._as.nodes["button"]["AXFocused"] = True
    result = server.act(kind="type", target=previous, text="original request")
    assert "REPLAN: fresh controls" in result and "private value" not in result
    assert "保存" in result and "focused" in result
    assert previous not in {el.id for el in server._snapshot.elements}
    mac._as.CGEventPost.assert_not_called()
    mac._as.nodes["unrelated"] = {"AXTitle": "Other"}
    mac._as.nodes["app"]["AXFocusedWindow"] = "unrelated"
    result = server.act(kind="key", keys=["cmd", "a"], window="Demo")
    assert "REPLAN" in result and "保存" not in result and not server._snapshot.elements
    mac._as.nodes["app"]["AXFocusedWindow"] = "window"
    with pytest.raises(TargetUnavailable):
        mac.require_key_focus()
    assert not any(c.args[:2] == ("unrelated", "AXChildren")
                   for c in mac._as.AXUIElementCopyAttributeValue.call_args_list)
    mac._as.CGEventPost.assert_not_called()


def test_input_preserves_draft_changed_after_observation(mac):
    node = mac._as.nodes["field"]
    node["AXNumberOfCharacters"] = 0
    ref = mac.snapshot()[1].id
    node.update(AXValue="new draft", AXNumberOfCharacters=9)
    with pytest.raises(TargetUnavailable, match="length changed"):
        mac.type_text("do not append", ref)
    with pytest.raises(TargetUnavailable, match="length changed"):
        mac.set_value(ref, "do not replace")
    mac._as.AXUIElementSetAttributeValue.assert_not_called()
    mac._as.CGEventPost.assert_not_called()


def test_mac_refresh_preserves_full_labels_for_safety(mac, tmp_path):
    from src.agent import Agent
    from src.macos_tools import refresh_controls
    from src.models import Action

    mac._as.nodes["button"]["AXDescription"] = "Label " * 20 + "删除"
    agent = Agent(backend=mac, output_dir=tmp_path)
    mac.snapshot()
    refreshed, text = refresh_controls(agent, "Demo")
    assert "删除" not in text
    button = next(e for e in refreshed.elements if e.role == "AXButton")
    result = agent.perform(Action(kind="invoke_element", element_id=button.id), refreshed)
    assert not result.ok and "blocked by safety" in result.error
    mac._as.AXUIElementPerformAction.assert_not_called()


def test_editor_post_click_returns_a_fresh_focused_ref_without_text(mac, tmp_path):
    from src.agent import Agent

    mac._as.nodes["field"]["AXValue"] = "do not echo"
    agent = Agent(backend=mac, output_dir=tmp_path)
    first, _ = agent.view.read("tree")
    old = first.elements[1]
    after, text = agent.view.changes(origin=old)
    assert len(after.elements) == 1 and after.elements[0].id != old.id
    assert after.elements[0].id in text and "focused" in text and "do not echo" not in text


@pytest.fixture
def accept_field_edits(mac):
    """Model the caret at the end of a field for the dispatch tests."""
    field = mac._as.nodes["field"]

    def post(tap, event):
        if event["down"]:
            field["AXValue"] += event["s"]

    def write(control, attribute, text):
        assert control == "field"
        field["AXValue"] = text if attribute == "AXValue" else field["AXValue"] + text
        return 0

    mac._as.CGEventPost.side_effect = post
    mac._as.AXUIElementSetAttributeValue.side_effect = write


@pytest.mark.parametrize("stop_after", [1, 2])
def test_unpaced_quartz_stop_counts_the_last_dispatched_pair(mac, stop_after):
    mac.paced = False
    post = mac._as.CGEventPost

    def request_stop(tap, event):
        if not event["down"] and post.call_count == 2 * stop_after:
            mac.stop_check = lambda: "stopped"

    post.side_effect = request_stop
    with pytest.raises(InterruptedError, match=f"Sent {stop_after}/2 .*Do not replay"):
        mac.type_text("0123456789a")
    assert [call.args[1]["down"] for call in post.call_args_list] == [True, False] * stop_after


@pytest.mark.parametrize("kind", ["type", "set_value"])
def test_partial_field_readback_is_unverified_and_never_replayed(mac, tmp_path, kind):
    from src.agent import Agent
    from src.models import Action

    api = mac._as
    api.AXUIElementIsAttributeSettable.side_effect = lambda *a: (0, True)
    agent = Agent(backend=mac, output_dir=tmp_path)
    obs = mac.observe()
    field = next(e for e in obs.elements if e.role == "AXTextField")

    def truncate(control, attribute, text):
        # A text length limit silently drops all but the first two characters.
        node = api.nodes[control]
        node["AXValue"] = (node["AXValue"] + text)[:2]
        return 0

    api.AXUIElementSetAttributeValue.side_effect = truncate
    result = agent.perform(Action(kind=kind, element_id=field.id, text="abc"), obs)
    assert not result.ok and result.failure == "unverified"
    assert "readback mismatch" in result.error and "Do not replay" in result.error
    assert "ab" not in result.error
    assert api.AXUIElementSetAttributeValue.call_count == (3 if kind == "type" else 1)
    api.CGEventPost.assert_not_called()


@pytest.mark.parametrize("before,after", [(None, "edit"), ("old", None)])
def test_missing_insertion_readback_does_not_claim_a_match_or_mismatch(mac, before, after):
    mac._field_text = Mock(side_effect=[before, after, after, after])
    mac.paced = False
    result = mac.type_text("edit")
    assert "readback unconfirmed" in result and "Do not replay" in result
    assert "verified by" not in result and "mismatch" not in result
    assert mac._as.CGEventPost.call_count == 2


def test_delayed_selection_readback_retries_only_reads_and_normalizes_newlines(mac):
    mac.paced = False
    mac._field_text = Mock(side_effect=["A old B", "A x B", "A x\r\ny B"])
    assert "verified by field readback" in mac.type_text("x\ny")
    assert mac._as.CGEventPost.call_count == 2


def test_unchanged_selection_is_not_proof_of_insertion(mac):
    mac._as.nodes["field"]["AXValue"] = "same"
    mac.paced = False
    with pytest.raises(RuntimeError, match="Do not replay.*readback unchanged") as error:
        mac.type_text("same")
    assert not isinstance(error.value, TargetUnavailable)
    assert mac._as.CGEventPost.call_count == 2


def test_covered_landing_is_not_an_uncertain_press(mac, tmp_path):
    from src.agent import Agent
    from src.models import Action

    wire_pointer(mac, lambda: mac._as.nodes["button"].update(AXWindow="cover"))
    agent = Agent(backend=mac, output_dir=tmp_path)
    obs = mac.observe()
    action = Action(kind="invoke_element", element_id=obs.elements[2].id)
    record = agent.perform(action, obs)
    assert record.failure == "not_executed" and "covered" in record.error
    mac._as.AXUIElementPerformAction.assert_not_called()
    mac._gui.click.assert_not_called()


def test_failed_press_remains_uncertain_after_dispatch(mac, tmp_path):
    from src.agent import Agent
    from src.models import Action

    wire_pointer(mac)
    mac._as.AXUIElementPerformAction.return_value = mac._as.kAXErrorCannotComplete
    agent = Agent(backend=mac, output_dir=tmp_path)
    obs = mac.observe()
    record = agent.perform(Action(kind="invoke_element", element_id=obs.elements[2].id), obs)
    assert record.failure == "unverified"
    mac._as.AXUIElementPerformAction.assert_called_once()
    mac._gui.click.assert_not_called()


def test_mac_key_cannot_reuse_pre_input_focus(mac, tmp_path, monkeypatch):
    from src import mcp_server as server
    from src.agent import Agent

    agent = Agent(backend=mac, output_dir=tmp_path)
    monkeypatch.setattr(server, "_get_agent", lambda: agent)
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(server, "_arm", Mock())
    monkeypatch.setattr(server, "_armed_until", 0)
    monkeypatch.setattr(server, "_snapshot", mac.observe())
    assert "executed: key" in server.act(kind="key", keys=["a"])
    assert "REPLAN" in server.act(kind="key", keys=["a"])
    mac._gui.press.assert_called_once_with("a")


@pytest.mark.parametrize("when", ["before", "during", "stable"])
def test_selection_drift_in_focused_field_never_replaces_another_range(mac, when):
    api = mac._as
    field = api.nodes["field"]
    field.update(AXValue="ab", AXSelectedTextRange=(2, 0))
    api.kAXValueCFRangeType = 4
    api.AXValueGetValue = lambda value, kind, _: (True, value)
    api.AXUIElementIsAttributeSettable.side_effect = lambda *args: (0, True)

    def write(element, feature, value):
        assert (element, feature) == ("field", "AXSelectedText")
        field["AXValue"] += value
        # AX ranges use UTF-16 offsets, so the emoji advances the caret by two.
        n = len(field["AXValue"].encode("utf-16-le")) // 2
        field["AXSelectedTextRange"] = (0, 1) if when == "during" else (n, 0)
        return 0

    api.AXUIElementSetAttributeValue.side_effect = write
    ref = mac.snapshot()[1].id
    if when == "before":
        field["AXSelectedTextRange"] = (1, 0)
        with pytest.raises(TargetUnavailable, match="selection"):
            mac.type_text("🙂x", ref)
        api.AXUIElementSetAttributeValue.assert_not_called()
    elif when == "during":
        with pytest.raises(RuntimeError, match="1/2.*selection") as error:
            mac.type_text("🙂x", ref)
        assert not isinstance(error.value, TargetUnavailable)
        assert field["AXValue"] == "ab🙂"
        api.AXUIElementSetAttributeValue.assert_called_once()
    else:
        assert "verified by field readback" in mac.type_text("🙂x", ref)
        assert field["AXValue"] == "ab🙂x"


@pytest.mark.parametrize("scenario", ["covered", "fallback", "user_moved"])
def test_previous_hover_does_not_block_verified_retarget(mac, tmp_path, scenario):
    from src.agent import Agent
    from src.models import Action

    wire_pointer(mac)
    agent = Agent(backend=mac, output_dir=tmp_path, use_visual_fallback=False)
    obs = mac.observe()
    agent.pointer_guard.arm(mac, mac.position())
    target = Action(kind="invoke_element", element_id=obs.elements[2].id)
    if scenario == "user_moved":
        mac._gui.position.return_value = (47, 31)
        assert not agent.perform(target, obs).ok
        mac._gui.moveTo.assert_not_called()
        mac._as.AXUIElementPerformAction.assert_not_called()
        mac._gui.click.assert_not_called()
        return
    if scenario == "covered":
        wire_pointer(mac, lambda: mac._as.nodes["button"].update(AXWindow="cover"))
        assert agent.perform(target, obs).failure == "not_executed"
        mac._as.AXUIElementPerformAction.assert_not_called()
        mac._as.nodes["button"]["AXWindow"] = "window"
        obs = mac.observe()
        target.element_id = obs.elements[2].id
        assert agent.perform(target, obs).ok
        mac._as.AXUIElementPerformAction.assert_called_once()
        mac._gui.click.assert_not_called()
    else:
        mac._as.AXUIElementPerformAction.return_value = mac._as.kAXErrorActionUnsupported
        assert agent.perform(target, obs).ok
        mac._gui.click.assert_called_once_with(button="left")
    assert agent.pointer_guard.point is None


def test_disabling_pacing_does_not_allow_press_through_cover(mac):
    wire_pointer(mac)
    mac.paced = False
    ref = mac.snapshot()[2].id
    mac._as.nodes["button"]["AXWindow"] = "cover"
    with pytest.raises(TargetUnavailable, match="covered"):
        mac.invoke(ref)
    mac._as.AXUIElementPerformAction.assert_not_called()
    mac._gui.moveTo.assert_not_called()


@pytest.fixture
def selected_draft(mac):
    """A nonempty UTF-16 selection, with an emoji before and inside it."""
    api = mac._as
    api.kAXValueCFRangeType = 4
    api.AXValueGetValue = lambda value, kind, _: (True, value)
    api.AXUIElementIsAttributeSettable.side_effect = lambda *args: (0, True)
    field = api.nodes["field"]
    field.update(AXValue="前🙂旧🙂后", AXSelectedTextRange=(3, 3))
    mac.paced = False
    return field


@pytest.fixture
def interrupted_edit(mac, selected_draft):
    def interrupt(control, attr, value):
        assert value == "🦊文abc"
        selected_draft.update(AXValue="前🙂🦊文后", AXSelectedTextRange=(6, 0))
        mac.stop_check = lambda: "stopped"
        return 0

    mac._as.AXUIElementSetAttributeValue.side_effect = interrupt
    with pytest.raises(InterruptedError, match="Sent 1/1.*Do not replay"):
        mac.type_text("🦊文abc")
    mac.stop_check = None
    return selected_draft


def test_recovery_checks_actual_prefix_blocks_replay_and_accepts_explicit_suffix(mac, interrupted_edit):
    write = mac._as.AXUIElementSetAttributeValue
    mac.invalidate_observation()
    hint = mac.recovery_hint()
    assert "confirmed prefix 2/5 Unicode code points" in hint
    assert all(fragment not in hint for fragment in ("前🙂", "旧", "🦊文", "abc", "后"))
    with pytest.raises(RuntimeError, match="Do not replay") as exc:
        mac.type_text("🦊文abc")
    assert "🦊" not in str(exc.value)
    write.assert_called_once()
    assert mac.recovery_hint() == hint

    def finish(control, attr, value):
        assert value == "abc"
        interrupted_edit.update(AXValue="前🙂🦊文abc后", AXSelectedTextRange=(9, 0))
        return 0

    write.side_effect = finish
    assert "verified by field readback" in mac.type_text("abc")
    assert write.call_count == 2 and mac.recovery_hint() == ""


@pytest.mark.parametrize("node,attr,changed", [
    ("app", "AXFocusedWindow", "other"),
    ("app", "AXFocusedUIElement", "button"),
    ("field", "AXWindow", "other"),
    ("field", "AXProtectedContent", True),
])
def test_recovery_never_reads_an_unrelated_or_protected_field(mac, interrupted_edit, node, attr, changed):
    api = mac._as
    old = api.nodes[node].get(attr)
    api.nodes[node][attr] = changed
    api.AXUIElementCopyAttributeValue.reset_mock()
    assert mac.recovery_hint() == ""
    assert all(c.args[1] != "AXValue" for c in api.AXUIElementCopyAttributeValue.call_args_list)
    api.nodes[node][attr] = old
    assert "confirmed prefix 2/5" in mac.recovery_hint()
    api.AXUIElementSetAttributeValue.assert_called_once()


@pytest.mark.parametrize("value,selection", [
    ("前🙂🦊文后", (5, 0)),  # caret drift
    ("前🙂🦊文后", (6, 1)),  # active selection
    ("前🙂🦊错后", (6, 0)),  # same length, different prefix
    ("前🙂🦊文错", (6, 0)),  # unrelated surrounding edit
    ("前🙂旧🙂后", (3, 3)),  # no observed edit
    (None, (6, 0)),
])
def test_recovery_does_not_infer_progress_from_step_count(mac, interrupted_edit, value, selection):
    interrupted_edit.update(AXValue=value, AXSelectedTextRange=selection)
    hint = mac.recovery_hint()
    assert "unconfirmed" in hint and "Do not replay" in hint and "/" not in hint
    mac._as.AXUIElementSetAttributeValue.assert_called_once()


def test_late_complete_readback_and_expired_recovery_do_not_write(mac, interrupted_edit, monkeypatch):
    interrupted_edit.update(AXValue="前🙂🦊文abc后", AXSelectedTextRange=(9, 0))
    assert "all 5/5 Unicode code points confirmed" in mac.recovery_hint()
    with pytest.raises(RuntimeError, match="Do not replay"):
        mac.type_text("🦊文abc")
    monkeypatch.setattr("src.backends.macos.time", SimpleNamespace(monotonic=lambda: float("inf")))
    assert mac.recovery_hint() == "" and mac._interrupted_input is None
    mac._as.AXUIElementSetAttributeValue.assert_called_once()


def test_ax_timeout_on_first_write_can_still_leave_a_readable_edit(mac, selected_draft):
    def timeout(control, attr, value):
        selected_draft.update(AXValue="前🙂X后", AXSelectedTextRange=(4, 0))
        return mac._as.kAXErrorCannotComplete

    mac._as.AXUIElementSetAttributeValue.side_effect = timeout
    with pytest.raises(RuntimeError, match="outcome unknown.*Do not replay") as exc:
        mac.type_text("XYZ")
    assert not isinstance(exc.value, TargetUnavailable)
    assert "confirmed prefix 1/3" in mac.recovery_hint()
    mac._as.AXUIElementSetAttributeValue.assert_called_once()
    mac._as.CGEventPost.assert_not_called()


@pytest.mark.parametrize("typed,after", [("X", "abX"), ("a", "aaa")])
def test_readback_rejects_an_insertion_at_the_wrong_location(mac, selected_draft, typed, after):
    selected_draft.update(AXValue="ab" if typed == "X" else "aa", AXSelectedTextRange=(0, 0))

    def misplaced(control, attr, value):
        selected_draft.update(AXValue=after, AXSelectedTextRange=(3, 0))
        return 0

    mac._as.AXUIElementSetAttributeValue.side_effect = misplaced
    with pytest.raises(RuntimeError, match="readback mismatch") as exc:
        mac.type_text(typed)
    assert not isinstance(exc.value, TargetUnavailable)
    assert "unconfirmed" in mac.recovery_hint()
    mac._as.AXUIElementSetAttributeValue.assert_called_once()


@pytest.mark.parametrize("selection", [(2, 0), (3, 2), (0, 99)])
def test_invalid_utf16_selection_never_dispatches(mac, selected_draft, selection):
    selected_draft["AXSelectedTextRange"] = selection
    with pytest.raises(TargetUnavailable, match="selection"):
        mac.type_text("new")
    assert mac.recovery_hint() == ""
    mac._as.AXUIElementSetAttributeValue.assert_not_called()
    mac._as.CGEventPost.assert_not_called()


def test_quartz_progress_only_after_original_window_and_caret_return(mac, selected_draft):
    api = mac._as
    api.AXUIElementIsAttributeSettable.side_effect = lambda *args: (0, False)

    def lose_window(tap, event):
        if not event["down"]:
            selected_draft.update(AXValue="前🙂🦊后", AXSelectedTextRange=(5, 0))
            api.nodes["app"]["AXFocusedWindow"] = "other"

    api.CGEventPost.side_effect = lose_window
    with pytest.raises(RuntimeError, match="Sent 1/1.*Do not replay"):
        mac.type_text("🦊文abc")
    assert mac.recovery_hint() == ""
    api.nodes["app"]["AXFocusedWindow"] = "window"
    selected_draft["AXSelectedTextRange"] = (0, 0)
    assert "unconfirmed" in mac.recovery_hint()
    selected_draft["AXSelectedTextRange"] = (5, 0)
    assert "confirmed prefix 1/5" in mac.recovery_hint()
    assert api.CGEventPost.call_count == 2


@pytest.mark.parametrize("missing", ["AXSelectedTextRange", "AXWindow"])
def test_missing_original_anchor_prevents_recovery_and_native_errors_are_redacted(
    mac, selected_draft, missing
):
    selected_draft.pop(missing)

    def failed(control, attr, value):
        selected_draft.update(AXWindow="window", AXValue="前🙂X后", AXSelectedTextRange=(4, 0))
        raise mac._objc_error("native error echoing " + value)

    mac._as.AXUIElementSetAttributeValue.side_effect = failed
    with pytest.raises(RuntimeError, match="Do not replay") as error:
        mac.type_text("XYZ")
    assert "XYZ" not in str(error.value)
    assert mac.recovery_hint() == ""
    mac._as.AXUIElementSetAttributeValue.assert_called_once()
