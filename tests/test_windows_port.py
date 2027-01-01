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


def test_three_independent_drags_refresh_each_start_and_return_local_result(scene):
    steps = [
        {"kind": "drag", "point": [50, y], "end_point": [end, y], "target": "separate segment"}
        for y, end in [(24, 164), (45, 128), (66, 92)]
    ]
    b = scene.b
    b.paced = True
    b.move_to = lambda x, y: setattr(b, "cursor", (x, y))
    events = []

    def motion(p):
        events.append(p)
        b.cursor = p

    b.move = motion
    scene.steps = steps
    result = batch(scene)
    assert "completed=3/3" in result[0].text and token(result) != scene.frame
    assert b.presses == [(-299, 69), (-299, 111), (-299, 153)]
    for p in b.presses:
        assert p in events
    view = scene.frames.evidence
    assert not view.full and "Local result" in result[0].text
    x, y, w, h = view.state.bounds
    assert w * h < 480 * 240 * 0.6
    assert all(x <= a < x + w and y <= c < y + h for a, c in b.presses)


def test_click_with_native_conflict_refuses_without_retargeting(scene):
    b = scene.b
    b.action_caption = lambda point: "Triangle"
    b.icon_controls = lambda: [("Line", (-351, 31, -327, 53)), ("Triangle", (-351, 55, -327, 77))]
    result = tool("act", kind="click", frame=scene.frame, point=[30, 20], target="Line tool")
    assert not b.presses
    assert "NOT EXECUTED" in result[0].text and "(30, 11)" in result[0].text
    assert "conflicts" in result[0].text


def test_unexpected_close_is_never_an_implicit_match(scene):
    scene.b.action_caption = lambda p: "关闭"
    scene.b.icon_controls = list
    reply = tool("act", kind="click", frame=scene.frame, point=[30, 20], target="文件菜单")
    assert "NOT EXECUTED" in reply[0].text and not scene.b.presses


@pytest.mark.parametrize("feedback,expected_image", [(True, True), ("auto", False)])
def test_only_auto_omits_image_after_verified_text(scene, feedback, expected_image):
    reply = tool("act", kind="type", frame=scene.frame, next_frame=feedback, text="abc")
    assert len(reply) == (2 if expected_image else 1)
    assert scene.b.typed == ["abc"] and "verified" in reply[0].text
    assert bool(scene.frames.last_id) == expected_image


def test_explicit_batch_image_keeps_full_coordinates(scene):
    scene.steps = [
        {"kind": "drag", "point": [50, y], "end_point": [115, y], "target": "move"}
        for y in (21, 66)
    ]
    reply = batch(scene, next_frame=True)
    assert token(reply) != scene.frame and scene.frames.evidence.full
    assert scene.frames.evidence.state.size == (240, 120)


def test_parallel_geometry_only_reports_observed_spans():
    from src.win_visual import straight_lines

    picture = Image.new("RGB", (500, 280), "white")
    assert not straight_lines(picture)
    for y, end in [(30, 423), (100, 300), (170, 180)]:
        ImageDraw.Draw(picture).line([(35, y), (end, y)], fill="black", width=3)
    hint = straight_lines(picture)
    assert "(30, 35, 423)" in hint and "(170, 35, 180)" in hint
    assert "x,y1,y2" in straight_lines(picture.transpose(Image.Transpose.ROTATE_90))


@pytest.mark.parametrize("next_value", ["true", "false", "auto"])
def test_quoted_feedback_compatibility_only_for_explicit_modes(scene, next_value):
    reply = tool(
        "act", kind="click", frame=scene.frame, point=[30, 20], target="box", next_frame=next_value
    )
    assert len(reply) == (1 if next_value == "false" else 2)
    assert scene.b.presses == [(-339, 61)]


def test_invalid_feedback_never_selects_a_default(scene):
    from pydantic import TypeAdapter, ValidationError

    from src.win_visual import FeedbackMode

    for invalid in (1, "yes", "no", "AUTO", []):
        with pytest.raises(ValidationError):
            TypeAdapter(FeedbackMode).validate_python(invalid)


def test_projected_hint_coordinates_use_local_scale_ignore_credentials_and_duplicates():
    from src.win_visual import button_hints, projected_icons

    state = SimpleNamespace(bounds=(-300, 0, 900, 600), size=(300, 200))
    controls = [
        (label, (-300 + 40 * i, 90, -270 + 40 * i, 120))
        for i, label in enumerate(
            ["登录", "Brush", "Delete", "Square", "Close", "Circle", "account", "a@b.com", "Circle"]
        )
    ]
    icons = projected_icons(controls, state)
    hint = button_hints(icons, state)
    assert "Brush(18,35)" in hint and "Square(45,35)" in hint
    assert all(x not in hint for x in ("登录", "account", "Circle", "a@b.com"))


@pytest.mark.parametrize("focus_ok", [True, False])
def test_drag_focus_is_valid_only_on_verified_original_surface(scene, focus_ok):
    scene.steps = [
        {"kind": "drag", "point": [50, y], "end_point": [115, y], "target": "move"}
        for y in (21, 66)
    ]
    scene.b.change = lambda b: setattr(b, "focus", 68)
    surface = Mock(return_value=focus_ok)
    scene.b.focus_on_surface = surface
    result = batch(scene)
    assert len(scene.b.presses) == (2 if focus_ok else 1)
    assert ("completed=2/2" if focus_ok else "UNVERIFIED") in result[0].text
    surface.assert_called_once_with([(-299, 63), (-169, 63)], 68)


def test_missing_key_diagnostic_precedes_feedback_and_keeps_valid_frame(scene):
    args = {"keys": None, "frame": scene.frame, "next_frame": "true"}
    reply = tool("act", kind="key", **args)
    assert "missing keys" in reply[0].text
    with pytest.raises(Exception, match="missing keys"):
        tool("gesture", action="key", modifiers=["ctrl"], **args)
    assert not scene.b.typed and scene.frames.last_id == scene.frame


def test_selection_handles_are_not_a_reason_to_drop_a_segment():
    from src.win_visual import straight_lines

    im = Image.new("RGB", (580, 360), "white")
    drawer = ImageDraw.Draw(im)
    for y, end in [(45, 510), (150, 360), (255, 180)]:
        drawer.line([(40, y), (end, y)], fill="black", width=3)
    for x in (40, 180):
        drawer.rectangle((x - 4, 251, x + 4, 259), fill="white", outline="black")
    hint = straight_lines(im)
    assert "(255, 40, 180)" in hint and "(150, 40, 360)" in hint
    drawer.rectangle((40, 305, 430, 316), outline="black")
    assert "310," not in straight_lines(im)


def test_controlled_full_feedback_retains_window_for_same_drag_batch(scene):
    s._config.agent.windows_batch_feedback = "full"
    scene.steps = [
        {"kind": "drag", "point": [50, y], "end_point": [115, y], "target": "move"}
        for y in (21, 66)
    ]
    reply = batch(scene)
    assert token(reply) != scene.frame and scene.frames.evidence.full
    assert scene.frames.evidence.state.size == (240, 120)


@pytest.mark.parametrize("reason", ["pointer_motion", "hotkey", "physical_input"])
def test_interruption_log_distinguishes_input_without_storing_content(scene, reason):
    import json

    def after(b):
        if reason == "pointer_motion":
            b.cursor = (-199, 62)
        else:
            scene.agent.stop_source = reason
            scene.agent.stop_event.set()

    scene.b.change = after
    scene.steps[0]["target"] = "private test description"
    text = batch(scene)[0].text
    assert "STOPPED" in text and f"Source={reason}" in text
    event = json.loads(
        (scene.agent.output_dir / "interaction.jsonl").read_text(encoding="utf8").splitlines()[-1]
    )
    assert event["stop_source"] == reason and event["unverified"]
    assert "private" not in str(event) and "points" not in event
    assert len(scene.b.presses) == 1


@pytest.mark.parametrize("failure", [False, True])
def test_confirmed_save_does_not_repeat_when_refreshing_title(scene, monkeypatch, failure):
    from src import save_dialog

    scene.b.binding = (14, 29)
    scene.b.release_binding = Mock()
    scene.b.changed_title_hint = Mock(
        side_effect=OSError("gone") if failure else None, return_value=" Current ref=w90."
    )
    open_dialog = Mock()
    save = Mock(return_value="executed: saved file")
    monkeypatch.setattr(save_dialog, "open_save_dialog", open_dialog)
    monkeypatch.setattr(save_dialog, "save_as", save)
    result = tool("save_as", title="w42", path="sample.png")[0].text
    assert result.startswith("executed: saved") and ("ref=w90" in result) == (not failure)
    open_dialog.assert_called_once()
    save.assert_called_once()
    scene.b.release_binding.assert_called_once()


def test_pending_endpoint_handles_warn_only_before_a_model_escape(scene):
    def show_handles(b):
        if len(b.presses) < 2:
            return
        pen = ImageDraw.Draw(b.image)
        for x, y in [(-319, 161), (1, 161)]:
            x, y = x + 400, y - 20
            pen.rectangle((x - 5, y - 5, x + 5, y + 5), outline="black", fill="white")

    scene.b.change = show_handles
    reply = batch(scene)
    assert "Endpoint handles" in reply[0].text
    new = token(reply)
    result = tool("act", kind="key", keys=["Escape"])
    assert "NOT EXECUTED" in result[0].text and not scene.b.typed
    assert scene.frames.last_id == new
    assert tool("act", kind="key", keys=["esc"])[0].text.startswith("executed")
    assert scene.b.typed == [["esc"]]


@pytest.mark.parametrize("case", ["filled", "line", "light outline", "dark outline"])
def test_only_outline_near_the_actual_endpoint_is_an_edit_handle(case):
    import numpy as np

    from src.win_visual import hollow_handle

    dark = case == "light outline"
    picture = Image.new("RGB", (65, 49), "black" if dark else "white")
    pen = ImageDraw.Draw(picture)
    fg = "white" if dark else "black"
    if case == "line":
        pen.line((0, 24, 32, 24), fill=fg, width=4)
    else:
        pen.rectangle((28, 20, 36, 28), outline=fg, fill=fg if case == "filled" else None, width=2)
    assert hollow_handle(np.asarray(picture)) == case.endswith("outline")


@pytest.mark.parametrize("background,panel", [("#ababab", "white"), ("#555555", "black")])
def test_inset_bounds_skip_ambiguous_or_clipped_panels(background, panel):
    from src.win_visual import surface_hint

    im = Image.new("RGB", (640, 400), background)
    assert surface_hint(im) == ""
    pen = ImageDraw.Draw(im)
    pen.rectangle((90, 80, 320, 295), fill=panel)
    assert "[90,80] to [320,295]" in surface_hint(im)
    pen.rectangle((370, 60, 560, 273), fill=panel)
    assert not surface_hint(im)
    pen.rectangle((0, 0, 639, 399), fill=panel)
    assert not surface_hint(im)


def test_independent_pointer_stop_latches_for_followup_tools_until_resume(scene):
    scene.b.change = lambda b: setattr(b, "cursor", (-197, 18))
    assert batch(scene)[0].text.startswith("STOPPED")
    assert "pointer motion" in tool("act", kind="key", keys=["enter"])[0].text
    assert tool("observe", mode="tree")[0].text.startswith("STOPPED")
    assert not scene.b.typed
    scene.b.observe = Mock(return_value=Observation())
    tool("observe", mode="tree", resume=True)
    assert not scene.agent.stop_event.is_set() and not scene.frames.last_id
    assert tool("act", kind="key", keys=["left"])[0].text.startswith("executed:")


@pytest.mark.parametrize(("gesture", "count"), [("left", 1), ("double", 2), ("triple", 3)])
def test_visual_clicks_use_native_sequence_guard(scene, gesture, count):
    result = tool(
        "act",
        kind="click",
        gesture=gesture,
        frame=scene.frame,
        point=[30, 20],
        target="Card",
        next_frame="auto",
    )
    assert token(result) != scene.frame
    assert scene.b.presses == [(-339, 61)] * count


def test_visual_double_click_never_repeats_on_changed_target(scene):
    scene.b.change = lambda b: b.labels.update({b.cursor: "Other"})
    result = tool(
        "act",
        kind="click",
        gesture="double",
        frame=scene.frame,
        point=[30, 20],
        target="Card",
        next_frame="auto",
    )
    assert "UNVERIFIED" in result[0].text
    assert len(scene.b.presses) == 1


@pytest.mark.parametrize("feedback", [True, "auto"])
def test_disabled_control_auto_reports_without_repeat_image(scene, feedback):
    from src.win_visual import DisabledControl

    scene.b.point_label = Mock(side_effect=DisabledControl("Disabled control 'Insert'"))
    result = tool(
        "act", kind="click", frame=scene.frame, point=[30, 20], target="Insert", next_frame=feedback
    )
    assert "Disabled control 'Insert'" in result[0].text
    assert len(result) == (1 if feedback == "auto" else 2)
    assert not scene.b.presses


@pytest.mark.parametrize("case", ["ok", "explicit", "unchanged", "changed", "missing", "duplicate"])
def test_checkbox_receipt_needs_distinct_stable_controls_and_all_state_changes(scene, case):
    scene.steps[1] = {"kind": "click", "target": "second", "point": [160, 70]}

    def read(pt):
        active = pt in scene.b.presses
        if case == "missing" and active:
            return None
        name = "first" if pt[0] < -200 or case == "duplicate" else "second"
        rid = 77 if active and case == "changed" else pt[0]
        return (rid,), (0, 0, 10, 10), name, active and case != "unchanged"

    scene.b.checkbox_state = read
    result = batch(scene, next_frame=True if case == "explicit" else "auto")
    assert "completed=2/2" in result[0].text
    assert len(scene.b.presses) == 2
    if case == "ok":
        assert len(result) == 1 and "'first'=checked, 'second'=checked" in result[0].text
        assert not scene.frames.last_id
    else:
        assert token(result) != scene.frame


@pytest.mark.parametrize("change", ["hover", "different", "new_control"])
def test_prior_hover_is_restored_only_with_exact_original_evidence(scene, change):
    scene.steps[1] = {"kind": "click", "target": "second", "point": [160, 70]}
    b = scene.b
    second = (-79, 161)
    b.cursor = second
    xy = (second[0] + 400, second[1] - 20)

    def read(pt):
        rid = -1 if b.presses and pt == second and change == "new_control" else pt[0]
        x, y = pt
        return (rid,), (x - 8, y - 8, x + 8, y + 8), str(pt), pt in b.presses

    b.checkbox_state = read
    b.change = lambda _: b.image.putpixel(xy, (230, 230, 230))

    def move(x, y):
        b.move((x, y))
        if change == "hover":
            b.image.putpixel(xy, (255, 255, 255))

    b.move_to = move
    result = batch(scene)
    if change == "hover":
        assert "completed=2/2" in result[0].text and len(b.presses) == 2
    else:
        assert "completed=1/2" in result[0].text and len(b.presses) == 1


def test_visual_square_centers_are_only_advertised_with_native_evidence(scene):
    b = scene.b
    for x in (110, 200, 300):
        ImageDraw.Draw(b.image).rectangle((x, 98, x + 24, 122), outline="black", width=2)
    image = tool("vision", window="Board", max_side=480)
    assert "Verified checkbox centers" not in image[0].text

    def read(pt):
        return ((pt[0],), (0, 0, 5, 5), "a", False) if pt[0] < -150 else None

    b.checkbox_state = read
    message = tool("vision", window="Board", max_side=480)[0].text
    assert "Verified checkbox centers" in message
    assert message.count("=off") == 2


@pytest.mark.parametrize("kind", ["key", "type"])
@pytest.mark.parametrize("stale", [True, False])
def test_keyboard_frame_guard_is_independent_of_requesting_an_image(scene, kind, stale):
    if stale:
        scene.b.focus = 879
    args = {"keys": ["right"]} if kind == "key" else {"text": "abc"}
    old_grabs = scene.b.grab_count
    result = tool("act", kind=kind, frame=scene.frame, **args)
    assert len(result) == 1
    assert scene.b.grab_count == old_grabs
    if stale:
        assert "NOT EXECUTED" in result[0].text and not scene.b.typed
    else:
        assert "executed:" in result[0].text and "expired" in result[0].text
        assert len(scene.b.typed) == 1 and not scene.frames.last_id
