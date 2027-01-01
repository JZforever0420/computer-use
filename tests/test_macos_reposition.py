"""Window movement uses fake AppKit displays and AX objects, never a real desktop."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_macos_backend import mac, running_editor  # noqa: F401
from test_macos_sheets import EDITOR, attach

from src.backends.macos import WindowBindingLost
from src.execution import TargetUnavailable


def screen(frame, usable):
    def rect(x, y, w, h):
        return SimpleNamespace(origin=SimpleNamespace(x=x, y=y),
                               size=SimpleNamespace(width=w, height=h))

    return SimpleNamespace(frame=lambda: rect(*frame), visibleFrame=lambda: rect(*usable))


@pytest.fixture
def desk(mac, running_editor):
    kit = sys.modules["AppKit"]
    kit.NSScreen = Mock()
    kit.NSScreen.screens.return_value = [screen((0, 0, 1200, 800), (20, 50, 1180, 720))]
    kit.NSEvent = Mock()
    kit.NSEvent.pressedMouseButtons.return_value = 0
    kit.NSEvent.mouseLocation.return_value = (21, 31)
    mac.switch_app(EDITOR, "Demo")
    api = mac._as
    api.rects = {"window": (100, 60, 600, 400)}
    mac._bounds = lambda obj: api.rects.get(obj, (0, 0, 0, 0))
    api.AXUIElementIsAttributeSettable.side_effect = lambda e, k, _: (0, k == "AXPosition")
    api.kAXValueCGPointType = 1
    api.AXValueCreate = Mock(side_effect=lambda kind, point: point)

    def apply(obj, attr, point):
        assert (obj, attr) == ("window", "AXPosition")
        x, y, _, _ = api.rects["window"]
        for name, (a, b, w, h) in api.rects.items():
            api.rects[name] = a + point[0] - x, b + point[1] - y, w, h
        return 0

    api.AXUIElementSetAttributeValue.reset_mock()
    api.AXUIElementSetAttributeValue.side_effect = apply
    yield mac
    api.AXUIElementPerformAction.assert_not_called()
    api.CGEventPost.assert_not_called()
    mac._gui.click.assert_not_called()
    mac._gui.moveTo.assert_not_called()


def test_moves_are_explicit_reversible_and_retire_all_control_refs(desk):
    old = desk.snapshot()[-1].id
    for direction, point in (("left", (20, 60)), ("center", (310, 190)),
                             ("right", (600, 190)), ("restore", (100, 60))):
        assert "Repositioned" in desk.reposition(direction, bundle_id=EDITOR, title="Demo")
        desk._as.AXUIElementSetAttributeValue.assert_called_with("window", "AXPosition", point)
        assert desk._observed_focus is None and not desk._elements
        with pytest.raises(TargetUnavailable, match="Unknown element"):
            desk._element(old)
        desk.switch_app(EDITOR)  # Reselection must retain the original position.
    with pytest.raises(TargetUnavailable):
        desk.reposition("restore")
    assert desk._as.AXUIElementSetAttributeValue.call_count == 4


@pytest.mark.parametrize("bundle_id,title", [("org.other", "Demo"), (EDITOR, "Dem"), ("", "DEMO")])
def test_name_must_match_the_current_selection_exactly(desk, bundle_id, title):
    with pytest.raises(TargetUnavailable, match="does not match"):
        desk.reposition("center", bundle_id=bundle_id, title=title)
    desk._as.AXUIElementSetAttributeValue.assert_not_called()


def test_move_sheet_with_parent_and_respect_its_overhang_on_another_display(desk):
    sys.modules["AppKit"].NSScreen.screens.return_value.append(
        screen((-960, 200, 960, 800), (-960, 220, 950, 750))
    )
    api = desk._as
    attach(api, "sheet")
    api.rects.update(window=(-800, -100, 600, 400), sheet=(-830, -60, 660, 150))
    desk.switch_app(EDITOR)
    assert "Repositioned" in desk.reposition("right")
    assert api.rects["window"] == (-640, -100, 600, 400)
    assert api.rects["sheet"] == (-670, -60, 660, 150)
    assert "Repositioned" in desk.reposition("restore")
    assert api.rects["sheet"] == (-830, -60, 660, 150)


@pytest.mark.parametrize("case", ["released", "pending", "wrong_app", "fullscreen", "minimized",
                                  "large", "ambiguous", "readonly", "unknown", "denied", "drag"])
def test_no_dispatch_without_a_unique_movable_foreground_selection(desk, case):
    api, kit = desk._as, sys.modules["AppKit"]
    if case == "released":
        desk.switch_app("")
    elif case == "pending":
        desk.begin_switch()
    elif case == "wrong_app":
        api.nodes["root"]["AXFocusedApplication"] = "other_app"
    elif case == "fullscreen":
        api.nodes["window"]["AXFullScreen"] = True
    elif case == "minimized":
        api.nodes["window"]["AXMinimized"] = True
    elif case == "large":
        api.rects["window"] = 50, 50, 1190, 600
    elif case == "ambiguous":
        kit.NSScreen.screens.return_value *= 2
    elif case == "readonly":
        api.AXUIElementIsAttributeSettable.side_effect = lambda *_: (0, False)
    elif case == "denied":
        api.AXIsProcessTrusted.return_value = False
    elif case == "drag":
        kit.NSEvent.pressedMouseButtons.return_value = 1
    with pytest.raises((TargetUnavailable, WindowBindingLost, PermissionError, InterruptedError)):
        desk.reposition("unknown" if case == "unknown" else "left")
    api.AXUIElementSetAttributeValue.assert_not_called()


@pytest.mark.parametrize("case", ["focus", "pointer", "title", "pid", "replaced", "stop", "sheet"])
def test_live_changes_during_preparation_cancel_the_move(desk, case):
    api = desk._as

    def change(kind, point):
        if case == "focus":
            api.nodes["app"]["AXFocusedUIElement"] = "button"
        elif case == "pointer":
            sys.modules["AppKit"].NSEvent.mouseLocation.return_value = (100, 100)
        elif case == "title":
            api.nodes["window"]["AXTitle"] = "renamed"
        elif case == "pid":
            api.AXUIElementGetPid.return_value = (0, 43)
        elif case == "replaced":
            api.nodes["app"]["AXWindows"] = ["other_window"]
        elif case == "stop":
            desk.stop_check = lambda: "Esc"
        elif case == "sheet":
            attach(api, "new_sheet")
        return point

    api.AXValueCreate.side_effect = change
    with pytest.raises((TargetUnavailable, WindowBindingLost, InterruptedError)):
        desk.reposition("right")
    api.AXUIElementSetAttributeValue.assert_not_called()


@pytest.mark.parametrize("case", ["timeout", "refused", "replaced", "stale_sheet"])
def test_unconfirmed_dispatch_never_raises_or_retries_another_window(desk, case):
    api = desk._as
    if case == "stale_sheet":
        attach(api, "sheet")
        api.rects["sheet"] = 150, 80, 220, 100
        desk.switch_app(EDITOR)

    def fail(obj, attr, point):
        if case == "replaced":
            api.nodes["app"]["AXWindows"] = ["other_window"]
        if case == "stale_sheet":
            api.rects[obj] = (*point, 600, 400)
        return {"timeout": api.kAXErrorCannotComplete, "refused": -25206}.get(case, 0)

    api.AXUIElementSetAttributeValue.side_effect = fail
    with pytest.raises(WindowBindingLost):
        desk.reposition("right")
    api.AXUIElementSetAttributeValue.assert_called_once_with("window", "AXPosition", (600, 60))


@pytest.mark.parametrize("case", ["moved", "released"])
def test_restore_never_overrides_external_moves_or_new_selections(desk, case):
    desk.reposition("left")
    if case == "moved":
        desk._as.rects["window"] = (80, 60, 600, 400)
    else:
        desk.switch_app("")
        desk.switch_app(EDITOR)
    with pytest.raises(TargetUnavailable):
        desk.reposition("restore")
    assert desk._as.AXUIElementSetAttributeValue.call_count == 1


@pytest.mark.parametrize("moved", [True, False])
def test_timeout_is_resolved_by_readback_and_does_not_lose_the_original(desk, moved):
    desk.reposition("left")
    setter = desk._as.AXUIElementSetAttributeValue
    normal = setter.side_effect

    def timeout(*args):
        if moved:
            normal(*args)
        return desk._as.kAXErrorCannotComplete

    setter.side_effect = timeout
    if moved:
        assert "Repositioned" in desk.reposition("right")
    else:
        with pytest.raises(WindowBindingLost):
            desk.reposition("right")
    setter.side_effect = normal
    desk.reposition("restore")
    assert desk._as.rects["window"] == (100, 60, 600, 400)
    assert setter.call_count == 3
