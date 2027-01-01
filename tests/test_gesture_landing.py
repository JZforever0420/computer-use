"""Move, model delay and subsequent MCP tools with a fully simulated desktop."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

from src.config import Config
from src.gestures import Gestures
from src.interaction import Interaction
from src.pointer_guard import PointerGuard
from src.safety import SafetyPolicy

pytestmark = pytest.mark.anyio
HERE = (-279, 121)
THERE = (-195, 133)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Desktop:
    """Both sides see the same pointer, but neither can issue native input."""

    def __init__(self):
        self.pos = (-300, 80)
        self.window = self.binding = 7
        self.focus = 11
        self.hit = 23
        self.color = "white"
        self.binds = 0
        self.events = []
        self.pressed_inputs = set()

    def remember_window(self):
        self.binds += 1
        self.binding = self.window

    def check_foreground(self):
        if self.window != self.binding:
            raise RuntimeError("Window changed")

    def frame_identity(self):
        return self.window

    def pointer_identity(self, point):
        # Match the native Windows token, including keyboard focus inside
        # the GUI-thread info as well as the separate UIA focus identity.
        gui = (self.focus, 0, 0, 0, 0)
        native = (self.window, 19, 5, (), 144, 2, 144, 144, 22, (5, 19), (), gui)
        return point, native, self.hit, self.focus

    def capture(self, region):
        x, y, w, h = region or (-400, 20, 400, 200)
        return Image.new("RGB", (w, h), self.color), (x, y)

    def check_access(self, operation, hwnd=None):
        assert operation in ("image", "control")

    def position(self):
        return self.pos

    def move(self, point):
        self.pos = point
        self.events.append(("move", point))

    def pressed(self, kind, name):
        return (kind, name) in self.pressed_inputs

    def set_pressed(self, kind, name, down):
        self.events.append((kind, name, down))
        if down:
            self.pressed_inputs.add((kind, name))
            self.focus += 1  # Pressing a button can move focus legitimately.
        else:
            self.pressed_inputs.remove((kind, name))

    def wheel(self, horizontal, amount):
        self.events.append(("wheel", horizontal, amount))

    def check_point(self, point):
        pass

    def check_key(self, key):
        pass

    def fail_safe(self):
        pass


@pytest.fixture
async def rig(tmp_path):
    desktop = Desktop()
    agent = SimpleNamespace(
        backend=desktop,
        pointer_guard=PointerGuard(),
        view=SimpleNamespace(enabled=True),
        safety=SafetyPolicy(),
        output_dir=tmp_path,
        overlay=None,
        _wait=Mock(),
        _stop_reason=lambda: None,
    )
    mcp = FastMCP("gesture-landing")
    bridge = Interaction()
    bridge.mouse = Gestures(desktop)
    arm = Mock()
    config = Config()
    config.agent.vision = True
    bridge.register(mcp, lambda: agent, arm, Mock(), Mock(), config)
    async with create_connected_server_and_client_session(mcp) as client:

        async def call(action, **kwargs):
            return await client.call_tool("gesture", {"action": action, **kwargs})

        yield SimpleNamespace(
            b=desktop,
            guard=agent.pointer_guard,
            wait=agent._wait,
            arm=arm,
            bridge=bridge,
            client=client,
            call=call,
        )
    bridge.release()
    assert not desktop.pressed_inputs


async def land(rig):
    result = await rig.call("move", points=[HERE])
    assert not result.isError and rig.guard.point == HERE
    rig.wait.assert_any_call(0.08)
    rig.b.events.clear()


async def test_frame_move_pins_physical_endpoint_and_survives_another_image(rig):
    assert not (await rig.client.call_tool("vision", {"max_side": 200})).isError
    frame = rig.bridge.frames.last_id
    result = await rig.call("move", frame=frame, points=[[8, 18], [60, 50]])
    assert not result.isError and rig.guard.point == HERE
    assert rig.bridge.frames.last_id == frame
    assert not (await rig.client.call_tool("vision", {})).isError
    assert rig.guard.point == HERE
    rig.b.events.clear()
    assert not (await rig.call("click")).isError
    assert rig.b.events == [("button", "left", True), ("button", "left", False)]
    assert rig.guard.point is None


async def test_settle_does_not_adopt_an_unexpected_position(rig):
    def wait(dt):
        if dt == 0.08:
            rig.b.pos = THERE

    rig.wait.side_effect = wait
    result = await rig.call("move", points=[HERE])
    assert result.isError and rig.guard.point is None
    assert rig.b.pos == THERE and rig.b.events == [("move", HERE)]


@pytest.mark.parametrize(
    "action,options",
    [
        ("click", {}),
        ("double_click", {"points": [THERE]}),
        ("triple_click", {"points": [HERE]}),
        ("right_click", {"dismiss_after": 0}),
        ("middle_click", {"points": [HERE, THERE]}),
        ("drag", {"points": [HERE, THERE]}),
        ("down", {"points": [THERE]}),
        ("scroll", {"points": [THERE]}),
        ("key", {"keys": ["a"]}),
        ("hold_key", {"keys": ["shift"], "duration": 0.1}),
    ],
)
async def test_manual_move_during_inference_blocks_all_input_before_rebinding(rig, action, options):
    await land(rig)
    rig.b.pos = (-280, 121)
    binds = rig.b.binds
    result = await rig.call(action, **options)
    assert result.isError and "Pointer moved" in result.content[0].text
    assert rig.b.binds == binds and not rig.b.events
    assert rig.guard.point is None


@pytest.mark.parametrize(
    "field,value", [("window", 8), ("focus", 12), ("hit", 24), ("color", "red")]
)
async def test_same_coordinates_but_changed_target(rig, field, value):
    await land(rig)
    setattr(rig.b, field, value)
    assert (await rig.call("click", points=[HERE])).isError
    assert not rig.b.events and rig.b.binds == 1


@pytest.mark.parametrize(
    "action,options",
    [
        ("drag", {"points": [THERE, HERE]}),
        ("scroll", {}),
        ("key", {"keys": ["a"]}),
    ],
)
async def test_preflight_race_does_not_move_to_another_target_or_type(rig, action, options):
    await land(rig)
    rig.arm.side_effect = lambda _: setattr(rig.b, "focus", 42)
    assert (await rig.call(action, **options)).isError
    assert not rig.b.events


@pytest.mark.parametrize("points", [[], [HERE]])
async def test_target_can_change_even_after_initial_native_preflight(rig, points, monkeypatch):
    await land(rig)
    pressed = rig.b.pressed

    def change_after_guard(kind, name):
        rig.b.hit = 42
        return pressed(kind, name)

    monkeypatch.setattr(rig.b, "pressed", change_after_guard)
    result = await rig.call("click", points=points)
    assert result.isError and "changed" in result.content[0].text
    assert not rig.b.events


@pytest.mark.parametrize(
    "action,points",
    [
        ("double_click", []),
        ("click", [THERE]),
        ("drag", [HERE, THERE]),
        ("drag", [THERE, HERE]),
        ("middle_click", [HERE, THERE]),
    ],
)
async def test_deliberate_motion_and_first_press_focus_gain_are_allowed(rig, action, points):
    await land(rig)
    result = await rig.call(action, points=points)
    assert not result.isError and rig.guard.point is None
    assert rig.b.pos == (points[-1] if points else HERE)
    presses = [e for e in rig.b.events if e[0] == "button" and e[2]]
    assert len(presses) == (2 if action == "double_click" else 1)


@pytest.mark.parametrize(
    "action,change,expected",
    [
        ("double_click", "gain_focus", 2),
        ("triple_click", "gain_focus", 3),
        ("double_click", "new_control", 1),
        ("triple_click", "second_focus_change", 2),
        ("triple_click", "lost_provider", 1),
    ],
)
async def test_image_multiclick_checks_the_control_inside_one_window(rig, action, change, expected):
    result = await rig.client.call_tool("vision", {"max_side": 400})
    assert not result.isError
    identity = rig.b.pointer_identity

    def current(point):
        assert point == HERE
        completed = rig.b.events.count(("button", "left", False))
        if completed:
            if change == "lost_provider":
                raise RuntimeError("provider unavailable")
            if change == "new_control":
                rig.b.hit = 24
            if change != "second_focus_change":
                rig.b.focus = 12
        return identity(point)

    rig.b.pointer_identity = current
    result = await rig.call(action, frame=rig.bridge.frames.last_id, points=[[121, 101]])
    assert not result.isError
    text = result.content[0].text
    if change == "gain_focus":
        assert text.startswith("executed:")
    else:
        assert text.startswith(f"PARTIAL: completed={expected}/") and "Do not replay" in text
    assert rig.b.events.count(("button", "left", True)) == expected
    assert rig.b.events.count(("button", "left", False)) == expected


async def test_split_drag_does_not_arm_while_held(rig):
    await land(rig)
    assert not (await rig.call("down")).isError and rig.guard.point is None
    rig.wait.reset_mock()
    assert not (await rig.call("move", points=[THERE])).isError
    assert rig.guard.point is None and rig.bridge.mouse.held
    assert all(c.args != (0.08,) for c in rig.wait.call_args_list)
    assert not (await rig.call("up")).isError
    assert rig.b.pos == THERE and not rig.b.pressed_inputs


async def test_right_click_at_landing_preserves_verified_menu_dismissal(rig, monkeypatch):
    from src import menu_probe

    await land(rig)
    rig.b._auto = object()
    rig.b._foreground = rig.b.frame_identity
    origin = SimpleNamespace(hwnd=7)
    monkeypatch.setattr(menu_probe, "menu_origin", lambda b: origin)
    popup = SimpleNamespace(current=lambda b: ("key", "esc", True) not in b.events)
    detect = Mock(return_value=popup)
    monkeypatch.setattr(menu_probe, "detect", detect)
    result = await rig.call("right_click", dismiss_after=0.2)
    assert not result.isError and "Menu closed" in result.content[0].text
    detect.assert_called_once_with(rig.b, origin, HERE)
    assert rig.b.events == [
        ("button", "right", True),
        ("button", "right", False),
        ("key", "esc", True),
        ("key", "esc", False),
    ]


async def test_no_positional_replay_after_landing_failure(rig):
    await land(rig)
    rig.guard.mark_dirty()
    assert (await rig.call("click")).isError
    assert (await rig.call("click")).isError
    assert not rig.b.events
    await land(rig)
    assert not (await rig.call("click")).isError


async def test_same_absolute_coordinates_cannot_bypass_failed_guard(rig):
    await land(rig)
    rig.b.focus += 1
    assert (await rig.call("click", points=[HERE])).isError
    assert not rig.b.events and rig.guard.rejected
    assert (await rig.call("click", points=[HERE])).isError
    assert not rig.b.events
    assert not (await rig.client.call_tool("vision", {})).isError
    frame = rig.bridge.frames.last_id
    assert not (await rig.call("click", points=[[121, 101]], frame=frame)).isError
    assert not rig.guard.rejected
    assert rig.b.events[-2:] == [("button", "left", True), ("button", "left", False)]
