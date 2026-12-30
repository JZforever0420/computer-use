"""In-memory MCP round trips. No desktop backend, window or key hook is created."""

import base64
import io
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

from src.config import Config
from src.interaction import Interaction
from src.safety import SafetyPolicy

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeWindow:
    def __init__(self):
        self.handle = 7
        self.access = []
        self.captured = []
        self.checked = []
        self.allowed = {"control", "image"}

    def remember_window(self):
        self.saved = self.handle

    def window_matches(self, title):
        return title == "Board"

    def check_foreground(self):
        if self.handle != self.saved:
            raise RuntimeError("foreground changed")

    def check_access(self, operation):
        if operation not in self.allowed:
            raise PermissionError("denied")
        self.access.append(operation)

    def check_points(self, points, drop_window):
        self.checked.append((points, drop_window))

    def frame_identity(self):
        return self.handle

    def capture(self, region):
        rect = region or (-900, 20, 400, 200)
        self.captured.append(rect)
        return Image.new("RGB", rect[2:], "#28639b"), rect[:2]

    def capture_display(self, region):
        return self.capture(region or (-1024, 0, 1024, 768))


class FakeInput:
    def __init__(self):
        self.held = False
        self.calls = []

    def run(self, action, *, guard, wait, **kwargs):
        guard()
        self.calls.append((action, kwargs))
        if action == "down":
            self.held = True
        elif action == "up":
            self.release()
        return action

    def release(self):
        self.held = False


@pytest.fixture
async def rig(tmp_path):
    b = FakeWindow()
    agent = SimpleNamespace(
        backend=b,
        view=SimpleNamespace(enabled=True),
        safety=SafetyPolicy(),
        output_dir=tmp_path,
        overlay=None,
        _wait=Mock(),
    )
    mcp = FastMCP("interaction-test")
    with patch("src.interaction.Gestures", return_value=FakeInput()):
        bridge = Interaction()
    config = Config()
    config.agent.vision = True
    config.agent.display_capture = True
    arm, finish, reset = Mock(), Mock(), Mock()
    bridge.register(mcp, lambda: agent, arm, finish, reset, config)
    async with create_connected_server_and_client_session(mcp) as client:
        yield SimpleNamespace(
            client=client,
            agent=agent,
            backend=b,
            bridge=bridge,
            config=config,
            arm=arm,
            finish=finish,
            reset=reset,
            mouse=bridge.mouse,
        )
    bridge.release()


async def capture(rig, **kwargs):
    result = await rig.client.call_tool("vision", kwargs)
    assert not result.isError and [item.type for item in result.content] == ["text", "image"]
    info, image = result.content
    assert image.mimeType == "image/png"
    data = base64.b64decode(image.data, validate=True)
    with Image.open(io.BytesIO(data)) as png:
        assert png.format == "PNG" and png.getpixel((0, 0)) == (40, 99, 155)
        size = png.size
    token = re.search(r"frame=(\w+)", info.text)[1]
    assert token == rig.bridge.frames.last_id
    return token, size


async def gesture(rig, action, **kwargs):
    return await rig.client.call_tool("gesture", {"action": action, **kwargs})


async def test_wire_schema_image_and_zoomed_drag(rig, tmp_path):
    tools = {t.name: t.inputSchema for t in (await rig.client.list_tools()).tools}
    assert {"frame", "grid", "region", "display", "max_side"} <= tools["vision"][
        "properties"
    ].keys()
    motion = tools["gesture"]
    assert "action" in motion["required"]
    assert {"drag", "down", "move", "up", "hold_key", "scroll"} <= set(
        motion["properties"]["action"]["enum"]
    )
    token, size = await capture(rig, window="Board", max_side=200)
    assert size == (200, 100)
    zoom, size = await capture(rig, frame=token, region=[5, 6, 100, 50])
    assert size == (200, 100) and zoom != token
    assert rig.backend.captured[-1] == (-890, 32, 200, 100)
    result = await gesture(
        rig,
        "drag",
        frame=zoom,
        points=[[0, 0], [60, 45], [199, 99]],
        duration=0.75,
        modifiers=["shift"],
        drop_window="Canvas",
    )
    expected = [(-890, 32), (-830, 77), (-691, 131)]
    assert not result.isError
    action, args = rig.mouse.calls[0]
    assert action == "drag" and args["points"] == expected
    assert args["duration"] == 0.75 and args["modifiers"] == ["shift"]
    assert rig.backend.checked == [(expected, "Canvas")]
    assert rig.backend.access == ["image", "image", "control"]
    assert not rig.bridge.frames.last_id
    log = [json.loads(row) for row in (tmp_path / "interaction.jsonl").read_text().splitlines()]
    assert [row["tool"] for row in log] == ["vision", "vision", "gesture"]
    assert log[1]["zoom"] and log[-1]["ok"]
    assert all("data" not in row for row in log)
    assert not list(tmp_path.glob("*.png"))


@pytest.mark.parametrize("condition", ["config", "view", "app", "window", "display"])
async def test_disallowed_capture_does_not_read_pixels(rig, condition):
    options = {}
    if condition == "config":
        rig.config.agent.vision = False
    elif condition == "view":
        rig.agent.view.enabled = False
    elif condition == "app":
        rig.backend.allowed.remove("image")
    elif condition == "window":
        options["window"] = "Another window"
    else:
        rig.config.agent.display_capture = False
        options["display"] = True
    result = await rig.client.call_tool("vision", options)
    assert result.isError and all(item.type != "image" for item in result.content)
    assert not rig.backend.captured and not rig.bridge.frames.last_id


async def test_zoom_respects_original_monitor_permission(rig):
    token, size = await capture(rig, display=True, max_side=512)
    assert size == (512, 384)
    rig.config.agent.display_capture = False
    result = await rig.client.call_tool("vision", {"frame": token, "region": [1, 1, 128, 128]})
    assert result.isError and len(rig.backend.captured) == 1


@pytest.mark.parametrize(
    "case", ["changed_window", "replaced", "out_of_bounds", "malformed", "denied"]
)
async def test_rejects_stale_or_invalid_gestures_before_arming_input(rig, case):
    token, _ = await capture(rig)
    points = [[1, 2]]
    if case == "changed_window":
        rig.backend.handle += 1
    elif case == "replaced":
        await capture(rig)
    elif case == "out_of_bounds":
        points = [[400, 100]]
    elif case == "malformed":
        points = [[0]]
    else:
        rig.backend.allowed.remove("control")
    result = await gesture(rig, "click", frame=token, points=points)
    assert result.isError
    assert not rig.mouse.calls
    rig.arm.assert_not_called()
    rig.finish.assert_called_once_with(rig.agent, False)


@pytest.mark.parametrize(
    ("keys", "modifiers"),
    [
        (["AltLeft+F4"], []),
        (["F4"], ["alt"]),
        (["Control", "ALT", "Del"], []),
        (["CTRL+Shift+Delete"], []),
        (["L"], ["super"]),
    ],
)
@pytest.mark.parametrize("action", ["key", "hold_key"])
async def test_dangerous_aliases_and_split_modifiers_cannot_bypass_policy(
    rig, action, keys, modifiers
):
    result = await gesture(rig, action, keys=keys, modifiers=modifiers, duration=0.5)
    assert result.isError and "high-risk" in result.content[0].text
    rig.arm.assert_not_called()
    assert not rig.mouse.calls


async def test_key_repeat_and_hold_are_forwarded_without_changing_their_meaning(rig):
    assert not (await gesture(rig, "key", keys=["left"], repeat=4)).isError
    assert not (await gesture(rig, "hold_key", keys=["shift"], duration=0.3)).isError
    key, hold = rig.mouse.calls
    assert key[1]["repeat"] == 4 and key[1]["keys"] == ["left"]
    assert hold[1]["duration"] == 0.3


async def test_split_drag_preserves_mapping_then_releases_and_expires(rig):
    frame, _ = await capture(rig)
    assert not (await gesture(rig, "down", frame=frame, points=[[20, 8]])).isError
    assert rig.mouse.held
    assert (await rig.client.call_tool("vision", {})).isError
    assert not (await gesture(rig, "move", frame=frame, points=[[110, 40]])).isError
    assert rig.mouse.held
    assert not (await gesture(rig, "up", frame=frame)).isError
    assert [c[0] for c in rig.mouse.calls] == ["down", "move", "up"]
    assert rig.mouse.calls[1][1]["points"] == [(-790, 60)]
    assert not rig.mouse.held and not rig.bridge.frames.last_id


async def test_lost_focus_during_split_drag_releases_on_error(rig):
    frame, _ = await capture(rig)
    assert not (await gesture(rig, "down", frame=frame, points=[[20, 8]])).isError
    rig.backend.handle += 1
    assert (await gesture(rig, "move", frame=frame, points=[[110, 40]])).isError
    assert not rig.mouse.held and len(rig.mouse.calls) == 1
    rig.finish.assert_called_with(rig.agent, False)


@pytest.mark.parametrize("other", [{"frame": "old"}, {"window": "Board"}, {"display": True}])
async def test_explicit_focus_cannot_expand_capture_scope(rig, other):
    result = await rig.client.call_tool("vision", {"focus": "Board", **other})
    assert result.isError and not rig.backend.captured
    rig.arm.assert_not_called()


async def test_switch_and_capture_in_one_call(rig, monkeypatch):
    focus = Mock(return_value="Board")
    import sys

    monkeypatch.setitem(sys.modules, "src.app_switch", SimpleNamespace(focus_for_image=focus))
    original, _ = await capture(rig)
    zoom, _ = await capture(rig, focus="w9", region=[-850, 20, 100, 100])
    focus.assert_called_once()
    assert focus.call_args.args[:2] == (rig.backend, "w9")
    rig.finish.assert_called_once_with(rig.agent, False)
    assert zoom != original
    focus.side_effect = RuntimeError("Lost focus")
    result = await rig.client.call_tool("vision", {"focus": "w9"})
    assert result.isError and len(rig.backend.captured) == 2 and not rig.bridge.frames.last_id


async def test_failed_recapture_invalidates_previous_frame_even_if_focus_returns(rig):
    token, _ = await capture(rig)
    with patch.object(rig.backend, "remember_window", side_effect=RuntimeError("lost focus")):
        result = await rig.client.call_tool("vision", {})
        assert result.isError
    assert not rig.bridge.frames.last_id
    assert (await gesture(rig, "click", frame=token, points=[[120, 20]])).isError
    assert rig.mouse.calls == []


@pytest.mark.parametrize("popup_visible", [True, False])
async def test_only_an_owned_active_context_menu_can_receive_escape(
    rig, monkeypatch, popup_visible
):
    from src import menu_probe

    monkeypatch.setattr(rig.backend, "_auto", Mock(), raising=False)
    monkeypatch.setattr(rig.backend, "_foreground", Mock(return_value=7), raising=False)
    monkeypatch.setattr(rig.backend, "check_access", lambda op, hwnd=None: None)
    monkeypatch.setattr(menu_probe, "menu_origin", lambda _: SimpleNamespace(hwnd=7))
    state = SimpleNamespace(current=lambda b: popup_visible and len(rig.mouse.calls) == 1)
    monkeypatch.setattr(menu_probe, "detect", lambda *args: state)
    result = await gesture(rig, "right_click", points=[[102, 77]], dismiss_after=0.2)
    if popup_visible:
        assert [c[0] for c in rig.mouse.calls] == ["right_click", "key"]
        assert rig.mouse.calls[1][1]["keys"] == ["esc"]
        assert "Menu closed" in result.content[0].text
    else:
        assert [c[0] for c in rig.mouse.calls] == ["right_click"]
        assert "Menu check unavailable" in result.content[0].text


@pytest.mark.parametrize(
    "options",
    [
        {"action": "click", "dismiss_after": 1},
        {"action": "right_click", "dismiss_after": -1},
        {"action": "right_click", "dismiss_after": 25},
    ],
)
async def test_dismiss_duration_rejected_before_input(rig, options):
    result = await gesture(rig, points=[[22, 44]], **options)
    assert result.isError and not rig.mouse.calls


async def test_sequence_validates_all_chords_and_window_before_input(rig):
    for args in [
        {"sequence": ["a"]},
        {"window": "Board", "sequence": ["1", "alt+f4"]},
        {"window": "Board", "sequence": ["2"], "keys": ["ctrl"]},
        {"window": "Board", "sequence": ["2"], "repeat": 2},
        {"window": "Board", "sequence": list("password")},
    ]:
        assert (await gesture(rig, "key", **args)).isError
    assert not rig.mouse.calls
    sent = ["2", "2", "tab", "ctrl+a"]
    assert not (await gesture(rig, "key", sequence=sent, window="Board")).isError
    assert rig.mouse.calls[0][1]["sequence"] == sent


@pytest.mark.parametrize("reason", [None, "stopped by hotkey"])
async def test_sequence_partial_is_not_a_generic_retry(rig, reason):
    from src.gestures import SequenceInterrupted

    rig.mouse.run = Mock(side_effect=SequenceInterrupted(1, 3))
    rig.agent._stop_reason = lambda: reason
    result = await gesture(rig, "key", sequence=["2", "2", "tab"], window="Board")
    status = "STOPPED" if reason else "PARTIAL"
    assert result.content[0].text.startswith(status + ": completed=1/3")
    assert rig.mouse.run.call_count == 1


@pytest.mark.parametrize(
    ("after", "expected"),
    [(13, "focus unchanged"), (17, "focus changed"), (None, "unverified")],
)
async def test_tab_reports_actual_focus_not_just_key_delivery(rig, after, expected):
    rig.backend.focus_token = Mock(side_effect=[13, after])
    res = await gesture(rig, "key", keys=["shift", "tab"], window="Board")
    assert not res.isError and expected in res.content[0].text
    assert rig.backend.focus_token.call_count == 2 and len(rig.mouse.calls) == 1


async def test_ordinary_keys_do_not_read_focus_or_field_values(rig):
    rig.backend.focus_token = Mock(side_effect=AssertionError)
    res = await gesture(rig, "key", keys=["a"], window="Board")
    assert not res.isError
    rig.backend.focus_token.assert_not_called()
