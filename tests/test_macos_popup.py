"""Reproduce Electron's two accessibility trees for an expanded HTML select."""

from unittest.mock import Mock

import pytest
from test_macos_backend import mac, running_editor  # noqa: F401

from src.execution import TargetUnavailable


@pytest.fixture
def popup(mac, running_editor):
    api = mac._as
    api.kAXErrorFailure = -25200
    nodes = api.nodes
    nodes["window"].update(AXChildren=["choice", "native"])
    owner = dict(AXWindow="window", AXTopLevelUIElement="window")
    nodes["choice"] = dict(owner, AXRole="AXPopUpButton", AXExpanded=True,
                           AXChildren=["web"], AXParent="window")
    nodes["web"] = dict(owner, AXRole="AXMenu", AXChildren=["w1", "w2"], AXParent="choice")
    nodes["w1"] = dict(owner, AXRole="AXMenuItem", AXValue="Diagram", AXParent="web")
    nodes["w2"] = dict(owner, AXRole="AXMenuItem", AXValue="Page", AXParent="web")
    nodes["native"] = dict(AXRole="AXMenu", AXChildren=["n1", "n2"])
    nodes["n1"] = dict(AXRole="AXMenuItem", AXTitle="Diagram", AXParent="native")
    nodes["n2"] = dict(AXRole="AXMenuItem", AXTitle="Page", AXParent="native")
    nodes["app"].update(AXFocusedUIElement="w1")
    rects = {"choice": (90, 64, 76, 20), "native": (80, 54, 97, 58),
             "n1": (80, 59, 97, 24), "n2": (80, 83, 97, 24), "window": (0, 0, 700, 450)}
    mac._bounds = lambda e: rects.get(e, (0, 0, 0, 0))
    api.AXUIElementCopyElementAtPosition.return_value = (0, "n2")
    mac.paced = False
    mac.switch_app("com.apple.TextEdit", "Demo")
    item = next(e for e in mac.snapshot() if e.name == "Page")
    return mac, item.id, rects


def test_native_item_with_authoritative_proxy_and_owner(popup):
    backend, ref, _ = popup
    assert "Page" in backend.point_labels((128, 95))
    backend.invoke(ref)
    backend._as.AXUIElementPerformAction.assert_called_once_with("n2", "AXPress")


@pytest.mark.parametrize("case", [
    "moved", "proxy", "foreign", "other", "no menu", "two menus", "collapsed", "disabled",
    "not focused", "off window", "hidden", "stale", "wrong order", "other parent", "wrong type",
])
def test_detached_menu_needs_current_proof(popup, case):
    backend, ref, rects = popup
    api = backend._as
    nodes = api.nodes
    if case == "moved":
        rects["choice"] = (290, 310, 76, 20)
    elif case == "proxy":
        nodes["w1"]["AXValue"] = "Different menu"
    elif case == "foreign":
        api.AXUIElementGetPid.side_effect = lambda e, _: (0, 7 if e == "native" else 42)
    elif case == "other":
        nodes["n2"]["AXWindow"] = "other_window"
    elif case == "no menu":
        nodes["window"]["AXChildren"].remove("native")
    elif case == "two menus":
        nodes["window"]["AXChildren"].append("web")
    elif case == "collapsed":
        nodes["choice"]["AXExpanded"] = False
    elif case == "disabled":
        nodes["n2"]["AXEnabled"] = False
    elif case == "not focused":
        nodes["app"]["AXFocusedUIElement"] = "field"
    elif case == "off window":
        rects["window"] = (0, 0, 76, 100)
    elif case == "hidden":
        rects["n2"] = (0, 0, 0, 0)
    elif case == "stale":
        nodes["native"]["AXChildren"].pop()
    elif case == "wrong order":
        nodes["web"]["AXChildren"].reverse()
    elif case == "other parent":
        nodes["web"]["AXWindow"] = "other_window"
    elif case == "wrong type":
        nodes["native"]["AXRole"] = "AXSheet"
    with pytest.raises(TargetUnavailable):
        backend.invoke(ref)
    api.AXUIElementPerformAction.assert_not_called()


def test_popup_landing_uses_actual_surface(popup):
    backend, _, _ = popup
    image = object()
    backend.capture = Mock(return_value=image)
    assert backend.capture_landing((120, 88, 16, 16)) is image


@pytest.mark.parametrize("code,valid", [(-25200, True), (-25204, False), (-25211, False)])
def test_absent_electron_top_level_link_is_not_an_ax_timeout(popup, code, valid):
    backend, ref, _ = popup
    api = backend._as
    read = api.AXUIElementCopyAttributeValue.side_effect
    api.AXUIElementCopyAttributeValue.side_effect = lambda e, attr, arg: (
        (code, None) if e in ("n2", "native") and attr == "AXTopLevelUIElement"
        else read(e, attr, arg)
    )
    if valid:
        backend.invoke(ref)
        api.AXUIElementPerformAction.assert_called_once_with("n2", "AXPress")
    else:
        with pytest.raises((TargetUnavailable, PermissionError)):
            backend.invoke(ref)
        api.AXUIElementPerformAction.assert_not_called()
