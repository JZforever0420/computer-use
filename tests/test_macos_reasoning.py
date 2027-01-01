"""Model-directed recovery without OCR, file I/O or live desktop input."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP
from PIL import Image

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
