"""Offline act calls on either side of a simulated model inference delay."""

from types import SimpleNamespace

import pytest
from PIL import Image

from src.agent import Agent
from src.execution import PointerRequired
from src.models import Action, Element, Observation

POINT = (-375, 82)
NEW = (-275, 82)
MOVE = Action(kind="move", x=POINT[0], y=POINT[1])
CLICK = Action(kind="click", x=POINT[0], y=POINT[1])
INVOKE = Action(kind="invoke_element", element_id="e1")
EMPTY = Observation()
TREE = Observation(
    elements=[
        Element(
            id="e1",
            role="ButtonControl",
            name="Next",
            bounds=(POINT[0] - 10, POINT[1] - 10, 20, 20),
            actions=["invoke"],
        )
    ]
)


class Desktop:
    def __init__(self):
        self.xy = (0, 0)
        self.moves = []
        self.inputs = []
        self.identity = {"window": 5, "focus": 8, "hit": 11}
        self.occluded = False

    def move_to(self, x, y):
        self.xy = x, y
        self.moves.append(self.xy)

    def position(self):
        return self.xy

    def pointer_identity(self, point):
        return self.identity

    def check_points(self, points, drop_window):
        if self.occluded:
            raise RuntimeError("Occluded")

    def control_point(self, element_id, point):
        return point

    def click_current(self, button="left"):
        self.inputs.append((button, self.xy))

    def invoke(self, element_id):
        self.inputs.append(("invoke", element_id))

    def set_value(self, element_id, text):
        self.inputs.append(("value", text))

    def press(self, keys):
        self.inputs.append(("key", keys))

    def type_text(self, text):
        self.inputs.append(("type", text))

    def scroll(self, x, y, amount):
        self.inputs.append(("scroll", amount))


@pytest.fixture
def rig(tmp_path):
    b = Desktop()
    agent = Agent(backend=b, output_dir=tmp_path)
    agent._wait = lambda dt: None
    return agent, b


def test_corrected_move_pins_destination_across_read_only_actions(rig, tmp_path):
    agent, b = rig
    b.control_point = lambda element_id, point: NEW
    result = agent.perform(MOVE, TREE)
    assert result.ok and b.moves == [POINT, NEW] and not b.inputs
    assert agent.pointer_guard.point == NEW
    assert Agent(backend=Desktop(), output_dir=tmp_path).pointer_guard.point is None
    assert agent.perform(Action(kind="wait", seconds=0), EMPTY).ok
    assert agent.perform(Action(kind="done"), EMPTY).ok
    assert agent.pointer_guard.point == NEW
    assert agent.perform(Action(kind="click", x=NEW[0], y=NEW[1]), EMPTY).ok
    assert b.inputs == [("left", NEW)] and b.moves == [POINT, NEW]
    assert agent.pointer_guard.point is None


@pytest.mark.parametrize(
    "action",
    [
        CLICK,
        INVOKE,
        Action(kind="key", keys=["tab"]),
        Action(kind="set_value", element_id="e1", text="测试"),
        Action(kind="type", text="测试"),
        Action(kind="scroll", x=NEW[0], y=NEW[1], amount=3),
    ],
)
@pytest.mark.parametrize("drift", ["pointer", "window", "focus", "hit", "occluded"])
def test_inference_drift_blocks_any_next_input_before_repositioning(rig, action, drift):
    agent, b = rig
    assert agent.perform(MOVE, EMPTY).ok
    if drift == "pointer":
        b.xy = NEW
    elif drift == "occluded":
        b.occluded = True
    else:
        b.identity[drift] += 1
    assert agent.perform(Action(kind="wait", seconds=0), EMPTY).ok
    result = agent.perform(action, TREE)
    assert not result.ok and result.error
    assert not b.inputs and b.moves == [POINT]


def test_explicit_retarget_replaces_previous_landing_and_allows_one_native_action(rig):
    agent, b = rig
    assert agent.perform(MOVE, TREE).ok
    b.xy = (10, 15)
    b.identity["window"] += 1
    assert agent.perform(Action(kind="move", x=NEW[0], y=NEW[1]), EMPTY).ok
    assert agent.pointer_guard.point == NEW
    assert agent.perform(INVOKE, TREE).ok
    assert b.inputs == [("invoke", "e1")] and agent.pointer_guard.point is None


def test_move_never_adopts_external_pointer_as_its_destination(rig):
    agent, b = rig
    original = agent.pointer_guard.arm

    def interfere(backend, point):
        assert point == POINT
        b.xy = NEW
        original(backend, point)

    agent.pointer_guard.arm = interfere
    assert not agent.perform(MOVE, TREE).ok
    assert agent.pointer_guard.point is None and not b.inputs


def test_legacy_no_image_adapter_retains_pointer_and_focus_checks(rig):
    agent, b = rig
    b.capture = lambda rect: (None, rect[:2])
    assert agent.perform(MOVE, EMPTY).ok
    assert agent.perform(CLICK, EMPTY).ok
    assert agent.perform(MOVE, EMPTY).ok
    b.identity["focus"] += 1
    assert not agent.perform(CLICK, EMPTY).ok
    assert b.inputs == [("left", POINT)]


def test_pointer_takeover_during_overlay_blocks_a_correction_move(rig):
    agent, b = rig
    agent.overlay = SimpleNamespace(
        banner=lambda text: None, cursor=lambda *xy: None, highlight=lambda *args: None
    )
    b.control_point = lambda element_id, point: NEW

    def move_during_calibration(dt):
        if dt == 0.16 and b.moves:
            b.xy = (26, 37)

    agent._wait = move_during_calibration
    result = agent.perform(CLICK, TREE)
    assert not result.ok and "moved" in result.error
    assert b.moves == [POINT] and not b.inputs


@pytest.mark.parametrize("correction", [False, True])
@pytest.mark.parametrize("kind", ["move", "click"])
def test_ocr_cannot_approve_a_different_focus_or_retarget_while_focus_changes(
    rig, correction, kind
):
    agent, b = rig
    b.capture = lambda rect: (Image.new("RGB", rect[2:]), rect[:2])

    def search(*args):
        b.identity["focus"] += 1
        return [{"text": "查看", "center": NEW if correction else POINT}]

    agent.view.ocr = SimpleNamespace(search=search)
    result = agent.perform(Action(kind=kind, x=POINT[0], y=POINT[1], target="查看"), EMPTY)
    assert not result.ok and "focus" in result.error
    assert b.moves == [POINT] and not b.inputs
    assert agent.pointer_guard.point is None


def test_hovered_target_pixel_change_during_lookup_cancels_press(rig):
    agent, b = rig
    color = "white"
    b.capture = lambda rect: (Image.new("RGB", rect[2:], color), rect[:2])
    assert agent.perform(MOVE, EMPTY).ok

    def query(element_id, point):
        nonlocal color
        color = "black"
        return point

    b.control_point = query
    result = agent.perform(CLICK, TREE)
    assert not result.ok and "appearance" in result.error
    assert b.moves == [POINT] and not b.inputs


def test_control_replaced_during_native_pattern_query_never_receives_fallback_click(rig):
    agent, b = rig
    assert agent.perform(MOVE, TREE).ok

    def unavailable(element_id):
        b.identity["hit"] += 1
        raise PointerRequired("No pattern")

    b.invoke = unavailable
    assert not agent.perform(INVOKE, TREE).ok
    assert not b.inputs and b.moves == [POINT]


def test_native_error_after_dispatch_is_not_retried_as_a_click(rig):
    agent, b = rig
    assert agent.perform(MOVE, EMPTY).ok

    def uncertain(element_id):
        b.inputs.append(("invoke", element_id))
        raise RuntimeError("Unknown result")

    b.invoke = uncertain
    assert not agent.perform(INVOKE, TREE).ok
    assert b.inputs == [("invoke", "e1")] and b.moves == [POINT]


def test_stop_after_first_press_blocks_partial_replay_on_new_popup(rig):
    agent, b = rig
    assert agent.perform(MOVE, EMPTY).ok

    def popup(dt):
        if b.inputs:
            b.occluded = True

    agent._wait = popup
    result = agent.perform(CLICK.model_copy(update={"gesture": "double"}), TREE)
    assert not result.ok and b.inputs == [("left", POINT)]
