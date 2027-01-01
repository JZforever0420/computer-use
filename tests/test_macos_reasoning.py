"""Model-directed recovery without OCR, file I/O or live desktop input."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP
from PIL import Image

from test_macos_backend import mac  # noqa: F401

from src import macos_tools, mcp_server as server
from src.agent import Agent
from src.config import Config
from src.models import Action, Element, Observation


@pytest.fixture
def session(tmp_path, monkeypatch):
    class Window:
        state = 1
        target = "canvas"
        labels = ("canvas",)
        position_now = (0, 0)
        rendered = Image.new("RGB", (320, 160), "#384558")
        clicks = 0

        def frame_identity(self):
            return self.state

        def check_foreground(self):
            return None

        def pointer_identity(self, point):
            return {"window": self.state, "focus": "field", "hit": self.target}

        def point_labels(self, point):
            return self.labels

        def capture(self, region=None):
            if region is None:
                return self.rendered.copy(), (-300, 10)
            x, y, w, h = region
            return self.rendered.crop((x + 300, y - 10, x + w + 300, y + h - 10)), (x, y)

        def position(self):
            return self.position_now

        def move_to(self, x, y):
            self.position_now = x, y

        def click_current(self):
            self.clicks += 1

    b = Window()
    a = Agent(backend=b, output_dir=tmp_path)
    a.view.ocr = Mock()
    a.view.ocr.search.side_effect = AssertionError("model pixel path must not require OCR")
    a.view.changes = Mock(return_value=(Observation(), ""))
    mcp = FastMCP("test")
    frames = macos_tools.register(mcp, lambda: a, server._reset_snapshot, Config())
    monkeypatch.setattr(server, "_get_agent", lambda: a)
    monkeypatch.setattr(server, "_agent", a)
    monkeypatch.setattr(server, "_interaction", None)
    monkeypatch.setattr(server, "_snapshot", Observation())
    monkeypatch.setattr(server, "_arm", Mock())
    monkeypatch.setattr(server, "_armed_until", 0)
    monkeypatch.setattr(server, "_mac_frames", frames)
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="darwin"))
    result = asyncio.run(mcp.call_tool("vision", {"max_side": 160}))
    assert result[1].mimeType == "image/png" and frames.last_id in result[0].text
    args = dict(kind="click", frame=frames.last_id, point=[80, 40], target="blue shape")
    return b, a, frames, args


def test_model_point_maps_scaled_frame_and_only_clicks_once(session):
    b, a, frames, args = session
    result = server.act(**args)
    assert "executed: click" in result and "frame @" in result
    assert b.position_now == (-139, 91) and b.clicks == 1
    assert not frames.last_id
    assert "REPLAN" in server.act(**args)
    assert b.clicks == 1


@pytest.mark.parametrize("case", ["window", "image", "hover", "hit", "label", "stale", "expired"])
def test_frame_rejects_changed_or_covered_target(session, case):
    b, _, frames, args = session
    if case == "window":
        b.state += 1
    elif case == "image":
        b.rendered.putpixel((161, 81), (0, 0, 0))
    elif case == "stale":
        args["frame"] += "x"
    elif case == "expired":
        frames._clock = lambda: float("inf")
    else:
        move = b.move_to

        def change(x, y):
            move(x, y)
            if case == "hover":
                b.rendered.paste("white", (148, 70, 175, 96))
            if case == "hit":
                b.target = "new"
            if case == "label":
                b.labels = ("Send",)
        b.move_to = change
    result = server.act(**args)
    assert "REPLAN" in result and "executed:" not in result and b.clicks == 0


@pytest.mark.parametrize("change", [
    {"force": True}, {"gesture": "double"}, {"point": [-1, 10]}, {"point": [160, 1]},
    {"point": [True, 2]}, {"kind": "type", "text": "x"}, {"target": ""},
    {"frame": ""}, {"point": None}, {"expect_label": "test"},
])
def test_no_unbound_or_combined_coordinate_actions(session, change):
    b, _, _, args = session
    assert "NOT EXECUTED" in server.act(**{**args, **change})
    assert b.position_now == (0, 0) and not b.clicks


@pytest.mark.parametrize("native", [True, False])
def test_frame_point_obeys_normal_risk_checks(session, native):
    b, _, _, args = session
    if native:
        b.labels = ("Send",)
    else:
        args["target"] = "Send"
    assert "BLOCKED" in server.act(**args)
    assert not b.clicks


@pytest.mark.parametrize("broken", [True, False])
def test_ocr_miss_or_failure_suggests_model_evidence(session, broken):
    _, a, _, _ = session
    a.view.read = Mock(return_value=(Observation(source="visual"), "OCR 0/0"))
    if broken:
        a.view.read.side_effect = ImportError("local recognizer unavailable")
    advice = server.observe(mode="ocr", query="missing label")
    assert "REPLAN" in advice and "vision" in advice and "point=" in advice


def test_legacy_type_does_not_ignore_requested_target():
    obs = Observation(elements=[Element(id="e3", role="AXTextField", focused=True)])
    with pytest.raises(macos_tools.TargetUnavailable):
        macos_tools.bind_action(None, Action(kind="type", text="x", target="e2"), obs, legacy=True)


def test_progress_reaches_model_without_reading_another_field(session):
    b, a, _, _ = session
    field = Element(id="e1", role="AXTextArea", focused=True)
    b.recovery_hint = Mock(return_value="READBACK: confirmed prefix 2/5")
    a.view.read = Mock(return_value=(Observation(elements=[field]), "e1"))
    assert "confirmed prefix 2/5" in server.observe(mode="tree")
    b.snapshot = Mock(return_value=[field])
    result = server._mac_replan(a, "UNVERIFIED: interrupted")
    assert "confirmed prefix 2/5" in result and "Read-only" in result
    assert not server._snapshot.elements


@pytest.fixture
def keypad(session, monkeypatch):
    """The calculator exposed two valid, adjacent refs. Only one was intended."""
    backend, agent, _, _ = session
    controls = Observation(elements=[
        Element(id="e19", name="All Clear", role="AXButton", actions=["press"]),
        Element(id="e20", name="Per cent", role="AXButton", actions=["press"]),
        Element(id="e21", name="附带明细", role="AXCheckBox", actions=["press"]),
    ])
    backend.invoke = Mock()
    agent.view.read = Mock(return_value=(controls, "buttons"))
    monkeypatch.setattr(server, "_snapshot", controls)
    return backend


@pytest.mark.parametrize("kwargs", [
    dict(kind="click", target="e20"),
    dict(kind="click", target="e20", control_name="All Clear"),
    dict(kind="click", target="e21", control_name="Per cent", force=True),
    dict(kind="click", target="e19", control_name="Clear"),
    dict(action_json=Action(kind="invoke_element", element_id="e20")),
])
def test_button_ref_needs_the_intended_label_before_any_press(keypad, kwargs):
    result = server.act(**kwargs)
    assert result.startswith("NOT EXECUTED") and "REPLAN" in result
    keypad.invoke.assert_not_called()
    assert not server._arm.called
    assert server.act(kind="click", target="All Clear").startswith("executed")
    keypad.invoke.assert_called_once_with("e19")


def test_matching_button_ref_and_caption_permit_just_one_press(keypad):
    assert server.act(kind="click", target="e19", control_name="All Clear").startswith("executed")
    assert "NOT EXECUTED" in server.act(kind="click", target="e19", control_name="All Clear")
    keypad.invoke.assert_called_once_with("e19")


def test_matching_name_never_substitutes_for_a_frame_point(session):
    backend, _, _, args = session
    assert "NOT EXECUTED" in server.act(**args, control_name="All Clear")
    assert backend.clicks == 0


def test_drag_on_scaled_frame_checks_both_points_before_one_press(session):
    b, a, frames, args = session
    args.update(kind="drag", end_point=[130, 55])
    presses = []

    def drag(end, *, verify):
        verify()
        presses.append((b.position(), end))

    b.drag_current = drag
    assert "executed: drag" in server.act(**args)
    assert not frames.last_id and "NOT EXECUTED" in server.act(**args)
    assert presses == [((-139, 91), (-39, 121))]
    assert b.clicks == 0 and a.pointer_guard.point is None


@pytest.mark.parametrize("change", [
    {"frame": ""}, {"end_point": None}, {"kind": "move"}, {"kind": "click"},
    {"end_point": [80, 40]}, {"end_point": [0, 80]}, {"end_point": [True, 15]},
    {"force": True}, {"text": "a"}, {"control_name": "X"}, {"point": None},
])
def test_drag_never_degrades_to_a_click_or_an_unbound_drag(session, change):
    b, _, _, args = session
    b.drag_current = Mock()
    args.update(kind="drag", end_point=[130, 55])
    assert "NOT EXECUTED" in server.act(**{**args, **change})
    b.drag_current.assert_not_called()
    assert b.clicks == 0 and b.position() == (0, 0)


@pytest.mark.parametrize("change", ["sensitive", "stale", "hit", "appearance", "takeover", "partial"])
def test_drag_revalidates_destination_and_does_not_replay_uncertain_input(session, change):
    b, _, _, args = session
    args.update(kind="drag", end_point=[130, 55])
    presses = []
    end = (-39, 121)
    if change == "sensitive":
        b.point_labels = lambda p: ("Delete",) if p == end else ()
    if change == "stale":
        b.rendered.putpixel((261, 111), (0, 0, 0))

    def drag(stop, *, verify):
        if change == "hit":
            identity = b.pointer_identity
            b.pointer_identity = lambda p: {} if p == end else identity(p)
        if change == "appearance":
            b.rendered.paste("white", (242, 96, 282, 127))
        if change == "takeover":
            b.position_now = (1, 1)
        verify()
        presses.append(stop)
        raise RuntimeError("Partial drag")

    b.drag_current = drag
    result = server.act(**args)
    if change == "partial":
        assert "UNVERIFIED" in result and presses == [end]
    else:
        assert ("BLOCKED" if change == "sensitive" else "NOT EXECUTED") in result
        assert not presses
    assert not b.clicks


@pytest.mark.parametrize("query", ["Ink Edit", "ink edit", "org.example.ink", "org.example.ink.mac"])
def test_mac_running_hint_never_activates_or_lists_unrelated_windows(query, monkeypatch):
    import sys
    from src.backends.macos import MacOSBackend

    app = Mock()
    app.isTerminated.return_value = False
    app.activationPolicy.return_value = 0
    app.processIdentifier.return_value = 8
    app.localizedName.return_value = "Ink Edit"
    app.bundleIdentifier.return_value = "org.example.ink.mac"
    running = [app]
    workspace = Mock()
    workspace.sharedWorkspace().runningApplications.return_value = running
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSWorkspace=workspace))
    b = MacOSBackend.__new__(MacOSBackend)
    b._as = Mock(kAXWindowsAttribute="windows", kAXRoleAttribute="role", kAXTitleAttribute="title")
    windows = ["Demo - Ink", "Unrelated"]
    b._attr = lambda e, k: {"windows": windows, "role": "AXWindow", "title": e}[k]
    hint = b._running_hint(query, "Demo")
    assert "org.example.ink.mac" in hint and "Demo - Ink" in hint
    assert "Unrelated" not in hint and "Demo" not in b._running_hint(query, "")
    windows.append("Demo - Ink 2")
    assert "Demo" not in b._running_hint(query, "Demo")
    assert not b._running_hint("org.example", "") and not b._running_hint("Ink", "")
    running.append(app)
    assert not b._running_hint(query, "Demo")
    app.activateWithOptions_.assert_not_called()
    b._as.AXUIElementSetAttributeValue.assert_not_called()


@pytest.mark.parametrize("stage", ["success", "covered", "changed", "sent"])
def test_model_selects_visible_scroll_region_and_distinguishes_preflight(session, stage):
    from src.backends.macos import MacOSBackend

    b, _, frames, args = session
    b.scroll = MacOSBackend.scroll.__get__(b)
    b._check_stop = Mock()
    b._gui = Mock()
    move = b.move_to

    def hover(x, y):
        move(x, y)
        if stage == "covered":
            raise RuntimeError("Control is covered.")
        if stage == "changed":
            b.rendered.paste("white", (148, 70, 175, 96))

    b.move_to = hover
    if stage == "sent":
        b._gui.scroll.side_effect = RuntimeError("after dispatch")
    args.update(kind="scroll", amount=-3)
    result = server.act(**args)
    if stage in ("success", "sent"):
        assert ("executed: scroll" if stage == "success" else "UNVERIFIED") in result
        b._gui.scroll.assert_called_once_with(3)
    else:
        assert "NOT EXECUTED" in result and "REPLAN" in result
        b._gui.scroll.assert_not_called()
    assert not b.clicks and not frames.last_id


@pytest.mark.parametrize("kind,amount", [("scroll", 0), ("click", 2), ("move", -1)])
def test_image_action_rejects_inconsistent_scroll_amount(session, kind, amount):
    b, _, _, args = session
    assert "NOT EXECUTED" in server.act(**{**args, "kind": kind, "amount": amount})
    assert not b.clicks and b.position() == (0, 0)

@pytest.mark.parametrize("role", ["AXTextField", "AXTextArea"])
def test_web_editor_uses_one_keyboard_path_even_if_ax_claims_selection_writable(mac, role):
    api = mac._as
    api.AXUIElementIsAttributeSettable.side_effect = lambda *args: (0, True)
    field = api.nodes["field"]
    field.update(AXRole=role, AXValue="old", AXNumberOfCharacters=3,
                 AXSelectedTextRange=(0, 3), AXParent="inner")
    api.nodes["inner"] = {"AXRole": "AXGroup", "AXParent": "web"}
    api.nodes["web"] = {"AXRole": "AXWebArea", "AXParent": "window"}
    api.kAXValueCFRangeType = 4
    api.AXValueGetValue = lambda r, *_: (True, r)

    def type_selection(tap, event):
        if not event["down"]:
            return
        start, length = field["AXSelectedTextRange"]
        value = field["AXValue"]
        value = value[:start] + event["s"] + value[start + length:]
        field.update(AXValue=value, AXNumberOfCharacters=len(value),
                     AXSelectedTextRange=(start + event["n"], 0))

    api.CGEventPost.side_effect = type_selection
    ref = mac.snapshot()[1]
    assert "verified by field readback" in mac.type_text("质检", ref.id)
    assert field["AXValue"] == "质检"
    assert api.CGEventPost.call_count == 4
    api.AXUIElementSetAttributeValue.assert_not_called()


@pytest.mark.parametrize("background,ink", [("white", "black"), ("black", "white")])
def test_icon_centers_use_resized_frame_not_desktop_pixels(session, background, ink):
    from PIL import ImageDraw
    b, _, frames, _ = session
    b.rendered = Image.new("RGB", (480, 260), background)
    draw = ImageDraw.Draw(b.rendered)
    for y in (46, 106, 166, 226):
        for x in (50, 114, 178, 242, 306):
            if y == 46 and x in (178, 242):
                continue
            draw.rectangle((x - 20, y - 14, x + 19, y + 13), outline=ink, width=4)
    original = b.rendered.tobytes()
    meta, _ = frames.capture(b, max_side=240, hints=False)
    assert "y=53 x=25,57,89,121,153" in meta
    assert "y=23 x=25,57,153" not in meta  # no inferred points across a wide gap
    assert frames.map_points(b, frames.last_id, [[58, 53]]) == [(-183, 117)]
    assert b.rendered.tobytes() == original
    assert not b.clicks


def test_icon_hints_never_gate_image_or_fabricate_positions(session, monkeypatch):
    b, _, frames, _ = session
    meta, raw = frames.capture(b)
    assert "icon centers" not in meta
    monkeypatch.setattr(frames, "_image_hint", Mock(side_effect=RuntimeError("vision unavailable")))
    new, data = frames.capture(b)
    assert raw == data and frames.last_id in new and "icon centers" not in new


@pytest.mark.parametrize("case", ["no_image", "wrong_crop", "new_window", "changed", "expired", "hit"])
def test_visual_click_then_delete_needs_fresh_stable_selection(session, case):
    b, _, frames, args = session
    b.press = Mock()
    assert "executed: click" in server.act(**args)
    if case == "wrong_crop":
        frames.capture(b, region=(-300, 10, 100, 60))
    elif case != "no_image":
        if case == "new_window":
            b.state += 1
        frames.capture(b)
        if case == "changed":
            b.rendered.putpixel((161, 81), (255, 0, 0))
        if case == "expired":
            frames._clock = lambda: float("inf")
        if case == "hit":
            b.pointer_identity = Mock(side_effect=[1, 2])
    for key in ("delete", "backspace"):
        result = server.act(kind="key", keys=[key])
        assert "NOT EXECUTED" in result and "REPLAN" in result and "selection" in result
    b.press.assert_not_called()
    assert not frames.last_id


@pytest.mark.parametrize("keys", [["delete"], ["command", "z"]])
def test_reviewed_selection_and_immediate_undo_are_supported(session, keys):
    b, _, frames, args = session
    b.press = Mock()
    assert "executed: click" in server.act(**args)
    if keys == ["delete"]:
        frames.capture(b, region=(-215, 60, 150, 80), max_side=120)
    assert "executed: key" in server.act(kind="key", keys=keys)
    b.press.assert_called_once_with(keys)
    assert frames.pending_click is None


def test_pale_and_unfilled_node_hints_report_bounds_in_frame_pixels(session):
    from PIL import ImageDraw
    b, _, frames, _ = session
    b.rendered = Image.new("RGB", (320, 160), "white")
    draw = ImageDraw.Draw(b.rendered)
    draw.polygon([(80, 22), (130, 55), (80, 88), (30, 55)], fill="#fff2cc")
    draw.rectangle((194, 38, 284, 72), outline="black", width=2)
    meta, _ = frames.capture(b, hints=False)
    assert "[80,55] 30,22,130,88" in meta
    assert "[239,55] 194,38,284,72" in meta
    assert b.clicks == 0
