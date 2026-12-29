"""Move the target on hover. A retry is allowed to move, never to click twice."""

from types import SimpleNamespace

import pytest

from src.agent import Agent
from src.models import Action, Element, Observation, Target
from src.targeting import point_and_verify, target_at

POINT = (-512, 65)
TARGET = Target(source="control", label="Apply", element_id="e10", center=POINT)


class Pointer:
    def __init__(self, *positions):
        self.positions = iter(positions)
        self.moves = []
        self.clicks = []

    def move_to(self, x, y):
        self.moves.append((x, y))

    def position(self):
        return self.moves[-1]

    def click_current(self):
        self.clicks.append(self.position())

    def control_point(self, element_id, point):
        assert element_id == "e10"
        return next(self.positions)

    def check_foreground(self):
        pass


def aim(backend, click=True, target=TARGET):
    return point_and_verify(
        SimpleNamespace(backend=backend), POINT, target, click=click, wait=lambda t: None
    )


def test_target_moves_after_arrival_click_once_at_verified_position():
    destination = (-297, 65)
    b = Pointer(destination, destination)
    feedback = aim(b)
    assert b.moves == [POINT, destination] and b.clicks == [destination]
    assert "2 attempt" in feedback


@pytest.mark.parametrize(
    "sequence, reason",
    [
        ([(-297, 65), POINT], "oscillated"),
        ([(-300, 40), (-250, 40), (-210, 40)], "3 attempts"),
    ],
)
def test_target_oscillates_or_keeps_moving_abort(sequence, reason):
    b = Pointer(*sequence)
    with pytest.raises(RuntimeError, match=reason):
        aim(b)
    assert b.clicks == [] and len(b.moves) <= 3


def test_hover_only_and_raw_coordinates():
    b = Pointer(POINT)
    assert "control" in aim(b, click=False)
    assert b.clicks == []
    assert "position only" in aim(b, target=None)
    assert b.clicks == [POINT]


def test_moved_by_user_between_lookup_and_click():
    b = Pointer(POINT)
    calls = iter([POINT, (0, 0)])
    b.position = lambda: next(calls)
    with pytest.raises(RuntimeError, match="moved during"):
        aim(b)
    assert not b.clicks


def test_ocr_target_verified_after_hover_and_no_duplicate_clicks():
    b = Pointer()
    b.capture = lambda region: (None, (region[0], region[1]))
    hits = iter([[{"text": "保存", "center": (-480, 63)}]] * 2)
    ocr = SimpleNamespace(search=lambda *args: next(hits))
    view = SimpleNamespace(backend=b, ocr=ocr, enabled=True)
    t = Target(source="ocr", label="保存", center=POINT)
    action = Action(kind="click", x=POINT[0], y=POINT[1])
    assert target_at(action, Observation(targets=[t])) == t
    point_and_verify(view, POINT, t, click=True, wait=lambda t: None)
    assert b.clicks == [(-480, 63)]
    ocr.search = lambda *args: [{"text": "保存", "center": POINT}] * 2
    with pytest.raises(RuntimeError, match="ambiguous"):
        point_and_verify(view, POINT, t, click=True, wait=lambda t: None)
    assert len(b.clicks) == 1


def test_coordinate_over_destructive_control_is_gated(tmp_path):
    b = Pointer()
    agent = Agent(backend=b, output_dir=tmp_path)
    el = Element(
        id="e10", role="ButtonControl", name="Delete", actions=["invoke"], bounds=(-530, 45, 50, 40)
    )
    result = agent.perform(Action(kind="click", x=-510, y=60), Observation(elements=[el]))
    assert not result.ok and "blocked" in result.error
    assert not b.moves and not b.clicks


def test_stop_during_model_call_prevents_execution(tmp_path):
    b = Pointer()
    b.observe = lambda: Observation(elements=[Element(id="e1", role="Button", name="Go")])
    agent = Agent(backend=b, output_dir=tmp_path)

    def decide(**kwargs):
        agent.stop_event.set()
        return Action(kind="click", x=10, y=20)

    agent.brain = SimpleNamespace(decide=decide)
    records = agent.run("test")
    assert not b.moves and not b.clicks and "stopped" in records[0].error


def test_autonomous_guess_cannot_click_without_a_matching_target(tmp_path):
    b = Pointer()
    b.observe = lambda: Observation(elements=[Element(id="e9", role="Button", name="Next")])
    brain = SimpleNamespace(decide=lambda **kwargs: Action(kind="click", x=200, y=60))
    records = Agent(backend=b, brain=brain, output_dir=tmp_path).run("按下一步")
    assert not records[0].ok and "No observed target" in records[0].error
    assert not b.moves and not b.clicks


@pytest.mark.parametrize(
    "gesture, expected",
    [
        ("right", ["right"]),
        ("middle", ["middle"]),
        ("double", ["left", "left"]),
        ("triple", ["left", "left", "left"]),
    ],
)
def test_verified_gestures_keep_each_requested_press(gesture, expected):
    b = Pointer(POINT)
    hits = []
    b.click_current = lambda button="left": hits.append(button)
    point_and_verify(
        SimpleNamespace(backend=b), POINT, TARGET, click=True, wait=lambda t: None, gesture=gesture
    )
    assert hits == expected


def test_do_not_finish_multi_click_after_interruption():
    b = Pointer(POINT)

    def stop(t):
        if b.clicks:
            raise InterruptedError("stop")

    with pytest.raises(InterruptedError):
        point_and_verify(
            SimpleNamespace(backend=b), POINT, TARGET, click=True, wait=stop, gesture="double"
        )
    assert b.clicks == [POINT]
