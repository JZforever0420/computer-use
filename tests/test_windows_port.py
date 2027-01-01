"""Windows MCP, real dispatch code with recorded in-memory input and window pixels."""

import asyncio
import base64
import io
import re
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw

if sys.platform != "win32":
    pytest.skip("Windows MCP contract", allow_module_level=True)

from src import mcp_server as s
from src.agent import Agent
from src.config import Config
from src.gestures import Gestures
from src.models import Observation
from src.win_frames import WindowsFrames


class Panel:
    def __init__(self):
        self.hwnd = 711
        self.focus = 42
        self.cursor = (-340, 60)
        self.image = Image.new("RGB", (480, 240), "white")
        self.grab_count = 0
        self.presses = []
        self.down = None
        self.labels = {}
        self.change = None
        self.overlap = False
        self.deny = False
        self.typed = []

    def frame_identity(self):
        return self.hwnd

    def focus_token(self):
        return self.focus

    def focus_at_point(self, pt, token):
        return self.focus == token and token == 43

    def check_access(self, op):
        if self.deny:
            raise PermissionError("access denied")

    def window_matches(self, title):
        return title == "Board" and self.hwnd == 711

    def check_batch_window(self):
        if self.overlap:
            raise RuntimeError("modal")

    def remember_window(self):
        pass

    def check_foreground(self):
        pass

    def check_points(self, points, drop_window):
        pass

    def point_label(self, p):
        return self.labels.get(p, "Card")

    def pointer_identity(self, p):
        return {"window": self.hwnd, "hit": self.point_label(p), "focus": self.focus}

    def capture(self, area):
        self.grab_count += 1
        if not area:
            return self.image.copy(), (-400, 20)
        x, y, w, h = area
        return self.image.crop((x + 400, y - 20, x + 400 + w, y - 20 + h)), (x, y)

    capture_visual = capture

    def position(self):
        return self.cursor

    def move(self, pt):
        self.cursor = pt

    move_to = move

    def check_point(self, pt):
        assert -400 <= pt[0] < 80 and 20 <= pt[1] < 260

    def pressed(self, kind, name):
        return bool(self.down and kind == "button" and name == "left")

    def fail_safe(self):
        pass

    def mark(self, pt):
        x, y = pt[0] + 400, pt[1] - 20
        ImageDraw.Draw(self.image).rectangle((x - 6, y - 6, x + 6, y + 6), fill="black")

    def set_pressed(self, kind, name, down):
        assert kind == "button" and name == "left"
        if down:
            self.down = self.cursor
            self.presses.append(self.cursor)
        else:
            if self.change != "no_effect":
                self.mark(self.cursor)
            self.down = None
            if callable(self.change):
                self.change(self)

    def scroll(self, x, y, amount):
        self.mark((x, y))

    def press(self, keys):
        self.typed.append(keys)

    def type_text(self, text, element_id=None):
        self.typed.append(text)
        return "verified by field readback"


def tool(name, **values):
    result = asyncio.run(s.mcp.call_tool(name, values))
    return result[0] if isinstance(result, tuple) else result


def token(reply):
    assert len(reply) == 2 and reply[1].mimeType == "image/png"
    return re.search(r"frame=(\w+)", reply[0].text)[1]


@pytest.fixture
def scene(tmp_path, monkeypatch):
    b = Panel()
    a = Agent(backend=b, output_dir=tmp_path)

    def wait(_):
        if a.stop_event.is_set():
            raise InterruptedError("stopped")

    a._wait = wait
    cfg = Config()
    cfg.indicator.overlay = False
    cfg.indicator.hotkey = ""
    monkeypatch.setattr(s, "_config", cfg)
    monkeypatch.setattr(s, "_agent", a)
    monkeypatch.setattr(s, "_snapshot", Observation())
    monkeypatch.setattr(s, "_armed_until", 0)
    monkeypatch.setattr(s, "_stop_event", a.stop_event)
    monkeypatch.setattr(s, "_ensure_listener", Mock())
    # The registered gesture and vision tools keep their original config reference.
    monkeypatch.setattr(s._interaction, "frames", WindowsFrames())
    monkeypatch.setattr(s._interaction, "mouse", Gestures(b))
    frame = token(tool("vision", window="Board", max_side=240))
    steps = [
        {"kind": "click", "target": "first", "point": [30, 20]},
        {"kind": "drag", "target": "second", "point": [40, 70], "end_point": [200, 70]},
    ]
    yield SimpleNamespace(b=b, agent=a, steps=steps, frame=frame, frames=s._interaction.frames)
    assert b.down is None


def batch(scene, **kwargs):
    return tool("act", kind="batch", frame=scene.frame, steps=scene.steps, window="Board", **kwargs)


def test_batch_maps_negative_origin_and_returns_only_one_new_image(scene):
    result = batch(scene)
    new = token(result)
    assert new != scene.frame and "completed=2/2" in result[0].text
    assert scene.b.presses == [(-339, 61), (-319, 161)]
    assert scene.b.position() == (1, 161)
    with Image.open(io.BytesIO(base64.b64decode(result[1].data))) as image:
        assert image.size == (240, 120) and image.getpixel((200, 70)) == (0, 0, 0)
    assert "NOT EXECUTED" in batch(scene)[0].text
    assert len(scene.b.presses) == 2


@pytest.mark.parametrize(
    "case",
    [
        "sensitive",
        "native",
        "same",
        "offscreen",
        "missing",
        "stale",
        "focus",
        "dialog",
        "pixels",
        "disabled",
        "too_many",
    ],
)
def test_prepare_every_step_before_any_input(scene, case):
    if case == "sensitive":
        scene.steps[1]["target"] = "删除"
    if case == "native":
        scene.b.labels[(1, 161)] = "Submit"
    if case == "same":
        scene.steps[1]["point"] = [30, 20]
    if case == "offscreen":
        scene.steps[1]["end_point"] = [240, 0]
    if case == "missing":
        del scene.steps[1]["end_point"]
    if case == "stale":
        scene.frames.clear()
    if case == "focus":
        scene.b.focus = 12
    if case == "dialog":
        scene.b.overlap = True
    if case == "pixels":
        scene.b.mark((-339, 61))
    if case == "disabled":
        scene.agent.view.enabled = False
    if case == "too_many":
        scene.steps *= 4
    result = batch(scene)
    assert result[0].text.startswith(("NOT EXECUTED", "BLOCKED"))
    assert not scene.b.presses


@pytest.mark.parametrize(
    "case",
    ["later_changed", "lost_focus", "moved", "no_effect", "window", "label", "stopped", "popup"],
)
def test_batch_never_replays_an_uncertain_step(scene, case):
    def after(b):
        if case == "later_changed":
            b.mark((1, 161))
        if case == "lost_focus":
            b.focus = 99
        if case == "moved":
            b.cursor = (-112, 203)
        if case == "window":
            b.hwnd = 987
        if case == "label":
            b.labels[(1, 161)] = "other"
        if case == "stopped":
            scene.agent.stop_event.set()
        if case == "popup":
            b.overlap = True

    scene.b.change = "no_effect" if case == "no_effect" else after
    result = batch(scene)
    text = result[0].text
    assert text.startswith(("PARTIAL", "STOPPED"))
    assert "completed=1/2" in text if case in ("later_changed", "label") else "UNVERIFIED" in text
    if case in ("window", "stopped", "moved"):
        assert len(result) == 1
    assert scene.b.presses == [(-339, 61)]


@pytest.mark.parametrize("kind", ["click", "drag", "scroll", "move", "key", "type", "gesture"])
def test_inline_image_has_fresh_coordinates_and_expires_previous(scene, kind):
    args = {"frame": scene.frame, "next_frame": True, "window": "Board"}
    if kind == "gesture":
        reply = tool("gesture", action="click", points=[[30, 20]], **args)
    elif kind == "key":
        reply = tool("act", kind=kind, keys=["left"], **args)
    elif kind == "type":
        reply = tool("act", kind=kind, text="test", **args)
    else:
        if kind == "drag":
            args["end_point"] = [130, 20]
        if kind == "scroll":
            args["amount"] = 2
        reply = tool("act", kind=kind, point=[30, 20], target="object", **args)
    fresh = token(reply)
    assert fresh != scene.frame and scene.frames.last_id == fresh
    assert scene.frames.map_points(scene.b, fresh, [[30, 20]]) == [(-339, 61)]
    with pytest.raises(RuntimeError):
        scene.frames.map_points(scene.b, scene.frame, [[30, 20]])


def test_automatic_feedback_cannot_capture_a_new_foreground(scene):
    scene.b.change = lambda b: setattr(b, "hwnd", 55)
    result = tool(
        "act", kind="click", frame=scene.frame, point=[30, 20], target="card", next_frame=True
    )
    assert len(result) == 1 and "No image returned" in result[0].text
    assert scene.frames.last_id == "" and len(scene.b.presses) == 1


def test_cropped_window_feedback_keeps_scale_and_forbids_batch(scene):
    crop = token(tool("vision", frame=scene.frame, region=[10, 5, 100, 50], max_side=120))
    reply = tool("act", kind="click", point=[42, 10], frame=crop, target="a", next_frame=True)
    scene.frame = token(reply)
    assert scene.frames.evidence.state.size == (120, 60)
    assert "NOT EXECUTED" in batch(scene)[0].text
    assert len(scene.b.presses) == 1


def test_full_image_editor_ref_is_bound_to_focus_for_one_type(scene):
    from src.models import Element

    scene.b.focused_edit = lambda expected: Element(
        id="e721", role="EditControl", focused=True, bounds=(22, 25, 83, 19)
    )
    view = tool("vision")
    assert "e721" in view[0].text
    args = {
        "kind": "type",
        "text": "保留  👩‍💻",
        "target": "e721",
        "frame": token(view),
        "next_frame": True,
    }
    reply = tool("act", **args)
    assert token(reply) != args["frame"]
    assert tool("act", **args)[0].text.startswith("NOT EXECUTED")
    assert scene.b.typed == ["保留  👩‍💻"]


def test_changed_focus_prevents_inline_key_or_type(scene):
    scene.b.focus = 143
    for kind, args in [("key", {"keys": ["left"]}), ("type", {"text": "x"})]:
        result = tool("act", kind=kind, frame=scene.frame, next_frame=True, **args)
        assert result[0].text.startswith("NOT EXECUTED")
    assert not scene.b.typed


def test_intended_checkbox_focus_gain_is_not_rejected(scene):
    scene.b.change = lambda b: setattr(b, "focus", 43)
    assert "completed=2/2" in batch(scene)[0].text


def test_other_field_gaining_focus_stops_batch(scene):
    scene.b.change = lambda b: setattr(b, "focus", 43)
    scene.b.focus_at_point = lambda *_: False
    assert "UNVERIFIED" in batch(scene)[0].text
    assert len(scene.b.presses) == 1


@pytest.mark.parametrize("position", [(0, 0), (15, 29), (38, 70), (95, 84)])
def test_local_checksums_match_original_even_at_partial_edge_tiles(position):
    from src.win_frames import _samples, _tiles

    im = Image.new("RGB", (96, 85), "#bca")
    state = SimpleNamespace(bounds=(-205, 20, 96, 85), tiles=_tiles(im))
    pt = (position[0] - 205, position[1] + 20)
    tiles, _ = _samples(im, state, [pt])
    assert tiles and all(state.tiles[key] == value for key, value in tiles.items())
    im.putpixel(position, (10, 30, 69))
    updated, _ = _samples(im, state, [pt])
    assert tiles != updated


def test_hover_only_change_does_not_count_as_a_completed_click(scene):
    b = scene.b
    move = b.move

    def hover(point):
        move(point)
        x, y = point[0] + 400, point[1] - 20
        b.image.putpixel((x, y), (230, 230, 230))

    b.move = hover
    b.change = "no_effect"
    result = batch(scene)
    assert "completed=0/2" in result[0].text and "UNVERIFIED" in result[0].text
    assert len(b.presses) == 1


def test_target_replaced_during_approach_returns_new_evidence_without_press(scene):
    b = scene.b
    move = b.move

    def hover(point):
        move(point)
        b.mark(point)

    b.move = hover
    result = batch(scene)
    assert result[0].text.startswith("NOT EXECUTED") and "hover" in result[0].text
    assert not b.presses and token(result) != scene.frame


@pytest.mark.parametrize(
    "kind,matching,explicit,ok",
    [
        ("key", True, False, False),
        ("type", True, False, True),
        ("type", False, False, False),
        ("type", True, True, False),
    ],
)
def test_renamed_document_returns_only_a_ref_unless_edit_ownership_is_proven(
    scene, kind, matching, explicit, ok
):
    from src.models import Element

    b = scene.b
    b.focused_edit = lambda expected: Element(id="e33", role="EditControl", focused=True)
    b.caption = "Document"
    b.frame_identity = lambda: (b.hwnd, 42, b.caption)
    b.frame_rename = lambda previous: (
        (b.frame_identity(), "Title changed. Current ref=w19.")
        if previous != b.frame_identity()
        else None
    )
    im = token(tool("vision"))

    def change(*args, **kwargs):
        b.caption = "Updated"
        if not matching:
            b.focus = 45
        return "verified by field readback"

    b.type_text = b.press = change
    options = {"keys": ["left"]} if kind == "key" else {"target": "e33", "text": "item"}
    result = tool(
        "act", kind=kind, frame=im, window="Board" if explicit else "", next_frame=True, **options
    )
    assert "ref=w19" in result[0].text
    if ok:
        assert token(result) != im
    else:
        assert len(result) == 1 and "Do not replay" in result[0].text


def test_old_token_cannot_destroy_new_valid_image(scene):
    old = scene.frame
    frame = token(tool("vision"))
    assert old != frame
    assert "NOT EXECUTED" in batch(scene)[0].text
    assert scene.frames.last_id == frame


def test_click_exposes_hit_label_without_retargeting_and_allows_inline_verification(scene):
    scene.b.action_caption = lambda point: "Alternate shape"
    reply = tool(
        "act",
        kind="click",
        frame=scene.frame,
        point=[30, 20],
        target="intended shape",
        verify=True,
        next_frame=True,
    )
    assert token(reply) != scene.frame and "Alternate shape" in reply[0].text
    assert "Local change" in reply[0].text and scene.b.presses == [(-339, 61)]


def test_no_trail_reports_evidence_and_one_image_without_replay(scene):
    scene.b.change = "no_effect"
    reply = tool(
        "act",
        kind="drag",
        frame=scene.frame,
        point=[30, 20],
        end_point=[110, 20],
        target="stroke",
        verify=True,
        next_frame=True,
    )
    assert token(reply) != scene.frame and "No trail" in reply[0].text
    assert len(scene.b.presses) == 1


@pytest.mark.parametrize("name", ["act", "gesture"])
def test_keyboard_feedback_uses_only_current_verified_frame_for_named_window(scene, name):
    args = {"action": "key"} if name == "gesture" else {"kind": "key"}
    scene.b.check_key = lambda k: None
    scene.b.set_pressed = Mock()
    reply = tool(name, **args, keys=["left"], window="Board", next_frame=True)
    assert token(reply) != scene.frame


def test_incomplete_gesture_does_not_consume_a_usable_frame(scene):
    with pytest.raises(Exception, match="No input"):
        tool("gesture", action="click", points=[[30, 20]], next_frame=True)
    assert scene.frames.last_id == scene.frame and not scene.b.presses


def test_implicit_key_view_does_not_authorize_focus_change(scene):
    scene.b.focus = 98
    result = tool("act", kind="key", keys=["left"], next_frame=True, window="Board")
    assert result[0].text.startswith("NOT EXECUTED") and not scene.b.typed
