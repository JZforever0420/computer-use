"""AppKit document sheets, using only fake AX objects, pixels and input events."""

from unittest.mock import Mock

import pytest
from PIL import Image, ImageGrab
from test_macos_backend import mac, running_editor  # noqa: F401

from src.agent import Agent
from src.backends.macos import WindowBindingLost
from src.execution import TargetUnavailable
from src.models import Action
from src.pointer_guard import PointerGuard
from src.vision_frames import VisionFrames

EDITOR = "com.apple.TextEdit"
POINT = (180, 130)


def attach(api, sheet):
    nodes = api.nodes
    nodes["window"]["AXChildren"] = ["field", "button", sheet]
    nodes["app"].update(AXFocusedWindow=sheet, AXFocusedUIElement=sheet)
    nodes[sheet] = dict(AXRole="AXSheet", AXModal=True, AXTitle="Options",
                        AXParent="window", AXWindow="window", AXChildren=["panel"])
    # Controls belong to the document's AXWindow, but their top-level UI is the sheet.
    owner = dict(AXWindow="window", AXTopLevelUIElement=sheet)
    nodes["panel"] = dict(owner, AXRole="AXGroup", AXParent=sheet, AXChildren=["cancel", "name"])
    nodes["cancel"] = dict(owner, AXRole="AXButton", AXParent="panel", AXTitle="Cancel")
    nodes["name"] = dict(owner, AXRole="AXTextField", AXParent="panel",
                         AXTitle="Name", AXNumberOfCharacters=0, AXValue="")


@pytest.fixture
def dialog(mac, running_editor, monkeypatch):
    api = mac._as
    attach(api, "sheet")
    api.AXUIElementCopyElementAtPosition.return_value = (0, "cancel")
    bounds = {"window": (0, 0, 800, 600), "cancel": (160, 120, 40, 20)}
    mac._bounds = lambda e: bounds.get(e, (100, 80, 200, 120))
    mac._gui.position.return_value = POINT
    mac.paced = False
    monkeypatch.setattr(ImageGrab, "grab", Mock(return_value=Image.new("RGB", (200, 120))))
    return mac


@pytest.mark.parametrize("focus", ["sheet", "name"])
def test_parent_title_binds_only_its_sheet_and_allows_one_verified_control(dialog, focus, tmp_path):
    api = dialog._as
    api.nodes["app"]["AXFocusedUIElement"] = focus
    api.nodes[focus]["AXFocused"] = True
    assert "sheet" in dialog.switch_app(EDITOR, "Demo").lower()
    assert dialog.window_matches("Demo") and not dialog.window_matches("Options")
    assert "Demo" in dialog.switch_app(EDITOR)
    obs = dialog.observe()
    assert {e.name for e in obs.elements if e.actions} == {"Cancel", "Name"}
    assert not any(c.args[:2] == ("field", "AXValue")
                   for c in api.AXUIElementCopyAttributeValue.call_args_list)
    dialog.capture()
    ImageGrab.grab.assert_called_once_with(bbox=(100, 80, 300, 200))
    button = next(e for e in obs.elements if e.name == "Cancel")
    result = Agent(backend=dialog, output_dir=tmp_path).perform(
        Action(kind="invoke_element", element_id=button.id), obs
    )
    assert result.ok
    api.AXUIElementPerformAction.assert_called_once_with("cancel", "AXPress")
    api.nodes["window"]["AXTitle"] = "Another document"
    assert not dialog.window_matches("Demo")
    with pytest.raises(WindowBindingLost):
        dialog.snapshot()


def test_unbound_and_foreign_controls_never_expose_the_parent_field(dialog):
    api = dialog._as
    api.nodes["root"]["AXFocusedApplication"] = "app"
    with pytest.raises(WindowBindingLost):
        dialog.snapshot()
    dialog.switch_app(EDITOR)
    api.nodes["field"].update(AXRole="AXTextField", AXTitle="Private", AXValue="hidden")
    api.nodes["panel"]["AXChildren"].append("field")  # Stale entry outside the sheet.
    assert all(e.name != "Private" for e in dialog.snapshot())
    assert not any(c.args[:2] == ("field", "AXValue")
                   for c in api.AXUIElementCopyAttributeValue.call_args_list)


@pytest.mark.parametrize("case", ["foreign_pid", "wrong_parent", "multiple", "nested", "focus"])
def test_ambiguous_or_unrelated_dialog_cannot_be_bound(dialog, case):
    api = dialog._as
    nodes = api.nodes
    if case == "foreign_pid":
        api.AXUIElementGetPid.side_effect = lambda el, _: (0, 99 if el == "sheet" else 42)
    elif case == "wrong_parent":
        nodes["sheet"]["AXParent"] = "other_window"
    elif case == "focus":
        nodes["app"]["AXFocusedUIElement"] = "field"
    else:
        nodes["extra"] = {"AXRole": "AXSheet"}
        nodes["window" if case == "multiple" else "sheet"]["AXChildren"].append("extra")
    with pytest.raises(TargetUnavailable):
        dialog.switch_app(EDITOR, "Demo")
    with pytest.raises(WindowBindingLost):
        dialog.snapshot()
    api.AXUIElementPerformAction.assert_not_called()
    ImageGrab.grab.assert_not_called()


@pytest.mark.parametrize("hit", [None, "button", "sheet", "cancel"])
def test_image_cannot_target_parent_blank_sheet_or_detached_control(dialog, hit):
    dialog.switch_app(EDITOR)
    api = dialog._as
    api.AXUIElementCopyElementAtPosition.return_value = (0, hit)
    if hit == "cancel":
        api.nodes["cancel"]["AXParent"] = "window"
    with pytest.raises(RuntimeError):
        dialog.point_labels(POINT)
    dialog._gui.click.assert_not_called()


@pytest.mark.parametrize("closed", [True, False])
def test_sheet_transition_invalidates_old_control_frame_and_hover(dialog, closed):
    api = dialog._as
    dialog.switch_app(EDITOR)
    old = next(e.id for e in dialog.snapshot() if e.name == "Cancel")
    frames = VisionFrames()
    frames.capture(dialog, hints=False)
    guard = PointerGuard(use_visual=False)
    guard.arm(dialog, POINT)
    if closed:
        api.nodes["window"]["AXChildren"] = ["field", "button"]
        api.nodes["app"].update(AXFocusedWindow="window", AXFocusedUIElement="field")
        api.AXUIElementCopyElementAtPosition.return_value = (0, "button")
    else:
        attach(api, "next_sheet")  # Same title, bounds, hit and control labels.
    with pytest.raises(TargetUnavailable):
        dialog.invoke(old)
    dialog.snapshot()
    with pytest.raises(RuntimeError):
        frames.map_points(dialog, frames.last_id, [(80, 50)])
    with pytest.raises(RuntimeError):
        guard.check(dialog)
    assert not frames.last_id and guard.point is None
    with pytest.raises(TargetUnavailable):
        dialog.invoke(old)
    api.AXUIElementPerformAction.assert_not_called()
    dialog._gui.click.assert_not_called()


@pytest.mark.parametrize("case", ["batch", "double", "key", "newline", "coordinate"])
def test_no_implicit_or_repeated_sheet_action(dialog, tmp_path, case):
    dialog.switch_app(EDITOR)
    obs = dialog.observe()
    ids = {e.name: e.id for e in obs.elements}
    action = {
        "batch": Action(kind="invoke_element", element_id=ids["Cancel"]),
        "double": Action(kind="invoke_element", element_id=ids["Cancel"], gesture="double"),
        "key": Action(kind="key", keys=["enter"]),
        "newline": Action(kind="type", text="demo\n", element_id=ids["Name"]),
        "coordinate": Action(kind="click", x=POINT[0], y=POINT[1]),
    }[case]
    result = Agent(backend=dialog, output_dir=tmp_path).perform(action, obs, native_only=case == "batch")
    assert not result.ok and "sheet" in result.error.lower()
    dialog._as.AXUIElementPerformAction.assert_not_called()
    dialog._as.CGEventPost.assert_not_called()
    dialog._gui.press.assert_not_called()
    dialog._gui.click.assert_not_called()


@pytest.mark.parametrize("label", ["", "Replace…", "Don’t Save", "不存储"])
def test_unidentified_or_destructive_sheet_button_is_blocked(dialog, tmp_path, label):
    dialog._as.nodes["cancel"]["AXTitle"] = label
    dialog.switch_app(EDITOR)
    obs = dialog.observe()
    button = next(e for e in obs.elements if e.role == "AXButton")
    # Explicit approval cannot establish the identity of an unnamed target.
    result = Agent(backend=dialog, output_dir=tmp_path).perform(
        Action(kind="invoke_element", element_id=button.id), obs, force=not label
    )
    assert not result.ok
    assert ("blocked by safety policy" if label else "Unidentified") in result.error
    dialog._as.AXUIElementPerformAction.assert_not_called()
    dialog._gui.click.assert_not_called()


def test_name_lookup_cannot_carry_a_button_into_a_new_sheet(dialog, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src import mcp_server as server

    dialog.switch_app(EDITOR)
    agent = Agent(backend=dialog, output_dir=tmp_path)
    monkeypatch.setattr(server, "_get_agent", lambda: agent)
    monkeypatch.setattr(server, "_agent", agent)
    monkeypatch.setattr(server, "_snapshot", dialog.observe())
    monkeypatch.setattr(server, "_arm", Mock(side_effect=AssertionError))
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(server, "_mac_frames", None)
    monkeypatch.setattr(server, "_interaction", None)
    attach(dialog._as, "next_sheet")
    result = server.act(kind="click", target="Cancel")
    assert "NOT EXECUTED" in result and "changed during lookup" in result
    dialog._as.AXUIElementPerformAction.assert_not_called()
