"""No desktop or application is touched. All native inputs are recorded fakes."""

import threading
from types import SimpleNamespace

import pytest

from src.gestures import Gestures, _WindowsInput, normalize_keys


class Input:
    def __init__(self):
        self.events = []
        self.pointer = (-150, 50)
        self.pressed_inputs = set()
        self.released = threading.Event()

    def fail_safe(self):
        pass

    def move(self, point):
        self.pointer = point
        self.events.append(("move", point))

    def position(self):
        return self.pointer

    def check_key(self, name):
        if name == "invalid":
            raise ValueError("Invalid key")

    def check_point(self, point):
        if point[0] < -1920 or point[0] >= 1920:
            raise ValueError("Outside screen")

    def pressed(self, kind, name):
        return (kind, name) in self.pressed_inputs

    def set_pressed(self, kind, name, down):
        self.events.append((kind, name, down))
        if down:
            self.pressed_inputs.add((kind, name))
        else:
            self.pressed_inputs.discard((kind, name))
            if not self.pressed_inputs:
                self.released.set()

    def wheel(self, horizontal, amount):
        self.events.append(("wheel", horizontal, amount))


@pytest.fixture
def rig():
    io = Input()
    controller = Gestures(io)

    def run(action, wait=lambda dt: None, guard=lambda: None, **kw):
        return controller.run(action, guard=guard, wait=wait, **kw)

    yield controller, io, run
    controller.release()
    assert not io.pressed_inputs


def test_drag_smoothly_hits_every_waypoint_and_releases_in_reverse(rig):
    g, io, run = rig
    route = [(-800, 10), (-150, 10), (-150, 10), (-150, 590), (700, 590)]
    elapsed = []
    run("drag", points=route, duration=0.6, modifiers=["Ctrl"], wait=elapsed.append)
    assert not g.held and not io.pressed_inputs
    assert io.events[:3] == [("key", "ctrl", True), ("move", route[0]), ("button", "left", True)]
    assert io.events[-3:] == [
        ("move", route[-1]),
        ("button", "left", False),
        ("key", "ctrl", False),
    ]
    coords = [e[1] for e in io.events if e[0] == "move"]
    assert coords.index(route[1]) < coords.index(route[3])
    assert len(coords) >= 43
    assert coords[1][0] - coords[0][0] < coords[6][0] - coords[5][0]
    assert 0.6 <= sum(elapsed) < 0.8


def test_split_down_move_up_and_explicit_cleanup(rig):
    g, io, run = rig
    run("down", points=[(-100, 80)], modifiers=["shift"])
    assert g.held
    run("move", points=[(0, 80), (400, 100)], duration=0.05)
    assert io.pressed_inputs == {("button", "left"), ("key", "shift")}
    run("up", points=[(500, 70)])
    assert io.position() == (500, 70)
    assert not g.held and not io.pressed_inputs
    count = len(io.events)
    g.release()
    assert len(io.events) == count


@pytest.mark.parametrize("reason", ["deadline", "stop", "pointer"])
def test_idle_hold_is_released_on_timeout_stop_or_external_motion(reason):
    io = Input()
    g = Gestures(io, hold_timeout=0.15 if reason == "deadline" else 15)
    stop = threading.Event()

    def guard():
        if stop.is_set():
            raise InterruptedError

    try:
        g.run("down", guard=guard, wait=lambda dt: None, modifiers=["ctrl"])
        if reason == "pointer":
            io.pointer = (5, 7)
        if reason == "stop":
            stop.set()
        assert io.released.wait(1.5)
        assert not g.held and not io.pressed_inputs
        with pytest.raises(ValueError, match="No pending"):
            g.run("up", guard=lambda: None, wait=lambda dt: None)
        assert io.events.count(("button", "left", False)) == 1
    finally:
        g.release()


@pytest.mark.parametrize("reason", ["stop", "manual", "focus", "drag error"])
def test_interrupt_during_drag_stops_at_once(rig, reason):
    g, io, run = rig
    stopped = False

    def guard():
        if stopped:
            raise RuntimeError("Window changed")

    def wait(dt):
        nonlocal stopped
        if not g.held:
            return
        if reason == "stop":
            g.release()
        if reason == "manual":
            io.pointer = (44, 66)
        if reason == "focus":
            stopped = True
        if reason == "drag error":
            raise OSError("Unexpected error")

    with pytest.raises((RuntimeError, OSError)):
        run("drag", points=[(10, 20), (800, 700)], wait=wait, guard=guard, modifiers=["alt"])
    assert not io.pressed_inputs and not g.held
    assert ("move", (800, 700)) not in io.events


@pytest.mark.parametrize(
    ("action", "button", "count"),
    [
        ("click", "left", 1),
        ("double_click", "left", 2),
        ("middle_click", "middle", 1),
        ("right_click", "right", 1),
        ("triple_click", "left", 3),
    ],
)
def test_modified_clicks_have_correct_count(rig, action, button, count):
    _, io, run = rig
    run(action, modifiers=["ctrl"])
    assert io.events == [("key", "ctrl", True)] + [
        ("button", button, True),
        ("button", button, False),
    ] * count + [("key", "ctrl", False)]


@pytest.mark.parametrize(
    ("direction", "horizontal", "sign"),
    [("left", True, -1), ("right", True, 1), ("up", False, 1), ("down", False, -1)],
)
def test_scroll_axis_sign_and_modifiers(rig, direction, horizontal, sign):
    _, io, run = rig
    run("scroll", direction=direction, amount=4, modifiers=["shift"])
    assert io.events == [
        ("key", "shift", True),
        ("wheel", horizontal, 4 * sign),
        ("key", "shift", False),
    ]


def test_key_repeat_and_interruptible_hold(rig):
    _, io, run = rig
    run("key", keys=["Control+Right"], repeat=3)
    assert (
        io.events
        == [
            ("key", "ctrl", True),
            ("key", "right", True),
            ("key", "right", False),
            ("key", "ctrl", False),
        ]
        * 3
    )
    elapsed = []

    def wait(dt):
        assert io.pressed_inputs == {("key", "shift"), ("key", "right")}
        elapsed.append(dt)
        if sum(elapsed) > 0.06:
            raise InterruptedError("Esc")

    with pytest.raises(InterruptedError, match="Esc"):
        run("hold_key", keys=["shift", "right"], duration=8, wait=wait)
    assert not io.pressed_inputs and sum(elapsed) < 0.1
    assert normalize_keys(["Ctrl+Shift+Del"]) == ["ctrl", "shift", "delete"]


def test_invalid_input_and_foreign_modifiers_do_not_inject(rig):
    _, io, run = rig
    invalid = [
        ("drag", {"points": [(3, 7)]}),
        ("move", {"points": [(-4000, 0)]}),
        ("scroll", {"direction": "diagonal"}),
        ("key", {"keys": ["ctrl", "invalid"]}),
        ("key", {"keys": ["left"], "repeat": 101}),
        ("hold_key", {"keys": ["a"], "duration": float("nan")}),
        ("click", {"modifiers": ["space"]}),
    ]
    for action, kwargs in invalid:
        with pytest.raises(ValueError):
            run(action, **kwargs)
    io.pressed_inputs.add(("key", "alt"))
    with pytest.raises(InterruptedError):
        run("click")
    assert not io.events and io.pressed("key", "alt")
    io.pressed_inputs.clear()


def test_invalid_transition_unwinds_owned_modifiers(rig):
    g, io, run = rig
    run("down", modifiers=["ctrl"])
    with pytest.raises(ValueError):
        run("click")
    assert not io.pressed_inputs and not g.held


def test_keyboard_failure_releases_every_input(rig, monkeypatch):
    _, io, run = rig
    press = io.set_pressed

    def fail(kind, name, down):
        press(kind, name, down)
        if name == "a" and down:
            raise RuntimeError("Keyboard unavailable")

    monkeypatch.setattr(io, "set_pressed", fail)
    with pytest.raises(RuntimeError, match="unavailable"):
        run("key", keys=["ctrl", "a"])
    assert not io.pressed_inputs


def test_native_scroll_units_and_extended_flags():
    # Avoid constructing a real Win32 backend on any platform.
    backend = object.__new__(_WindowsInput)
    events = []
    backend._send = events.append
    backend.auto = SimpleNamespace(MouseInput=lambda *args: args, KeyboardInput=lambda *args: args)
    backend.mapping = {"left": 0x25}
    backend.con = SimpleNamespace(KEYEVENTF_KEYUP=2, KEYEVENTF_EXTENDEDKEY=1)
    backend.api = SimpleNamespace(MapVirtualKey=lambda vk, mode: vk)
    backend.wheel(True, -3)
    backend.wheel(False, 2)
    backend.set_pressed("key", "left", True)
    backend.set_pressed("key", "left", False)
    assert events == [(0, 0, -360, 0x1000), (0, 0, 240, 0x0800), (0x25, 0x25, 1), (0x25, 0x25, 3)]


def test_gap_between_valid_waypoints_cannot_trigger_an_early_drag(rig, monkeypatch):
    _, io, run = rig

    def invalid_gap(point):
        if abs(point[0]) < 40:
            raise ValueError("No monitor here")

    monkeypatch.setattr(io, "check_point", invalid_gap)
    with pytest.raises(ValueError, match="No monitor"):
        run("drag", points=[[-100, 50], [100, 50]], modifiers=["shift"])
    assert not io.events


def test_left_button_released_during_drag_does_not_continue_moving(rig):
    g, io, run = rig

    def wait(dt):
        if g.held:
            io.pressed_inputs.discard(("button", "left"))

    with pytest.raises(InterruptedError, match="Left button"):
        run("drag", points=[(10, 10), (300, 400)], wait=wait)
    assert io.position() == (10, 10)
    assert not g.held


def test_hold_completes_in_interruptible_slices(rig):
    _, io, run = rig
    delays = []
    run("hold_key", keys=["page_down"], modifiers=["ctrl"], duration=0.37, wait=delays.append)
    assert max(delays) <= 0.04 and sum(delays) == pytest.approx(0.37)
    assert io.events == [
        ("key", "ctrl", True),
        ("key", "pagedown", True),
        ("key", "pagedown", False),
        ("key", "ctrl", False),
    ]
    assert normalize_keys(["AltLeft", "F4"]) == ["alt", "f4"]


def test_absolute_events_reach_desktop_pixels_even_on_left_display():
    from src.gestures import _absolute

    for origin, size in [(-1920, 5760), (0, 3840), (-1080, 3240)]:
        for px in range(origin, origin + size):
            assert origin + _absolute(px, origin, size) * size // 65536 == px


def test_straight_line_instead_of_drag_is_reported():
    from PIL import Image, ImageDraw

    from src.interaction import drag_evidence

    before = Image.new("RGB", (300, 220), "white")
    path = [(25, 30), (220, 30), (25, 195), (220, 195)]
    after = before.copy()
    ImageDraw.Draw(after).line([path[0], path[-1]], fill="black", width=3)
    _, hits = drag_evidence((before, (0, 0)), (after, (0, 0)), path)
    assert hits == [True, False, False, True]
    ImageDraw.Draw(after).line(path, fill="black", width=3)
    assert all(drag_evidence((before, (0, 0)), (after, (0, 0)), path)[1])


@pytest.mark.parametrize("gesture, key", [("down", "left"), ("key", "a")])
def test_transient_up_failure_never_replays_the_down(rig, monkeypatch, gesture, key):
    controller, io, run = rig
    send = io.set_pressed
    failures = []

    def once(kind, name, down):
        if name == key and not down and not failures:
            failures.append(name)
            raise RuntimeError("Native release rejected")
        send(kind, name, down)

    monkeypatch.setattr(io, "set_pressed", once)
    if gesture == "down":
        run("down", modifiers=["ctrl"])
        controller.release()
    else:
        run("key", keys=["ctrl", "a"])
    assert failures == [key] and not io.pressed_inputs
    assert [e[2] for e in io.events if e[1] == key] == [True, False]
    assert io.events[-1] == ("key", "ctrl", False)


def test_release_already_delivered_is_not_repeated(rig, monkeypatch):
    _, io, run = rig
    send = io.set_pressed

    def sent_then_failed(kind, name, down):
        send(kind, name, down)
        if not down:
            raise OSError("Transport error after dispatch")

    monkeypatch.setattr(io, "set_pressed", sent_then_failed)
    run("click")
    assert io.events == [("button", "left", True), ("button", "left", False)]


def test_persistent_failure_unwinds_others_and_keeps_only_failed_release(rig, monkeypatch):
    controller, io, run = rig
    send = io.set_pressed
    attempts = []

    def fail_button_up(kind, name, down):
        if kind == "button" and not down:
            attempts.append(name)
            raise OSError("Native release rejected")
        send(kind, name, down)

    run("down", modifiers=["shift"])
    with monkeypatch.context() as patcher:
        patcher.setattr(io, "set_pressed", fail_button_up)
        with pytest.raises(ExceptionGroup, match="could not be released"):
            controller.release()
    assert attempts == ["left", "left"]
    assert controller.held and io.pressed_inputs == {("button", "left")}
    with pytest.raises(InterruptedError, match="Previous input released"):
        run("move", points=[(650, 320)])
    assert not controller.held and not io.pressed_inputs
    assert io.events[-2:] == [("key", "shift", False), ("button", "left", False)]
    assert io.position() == (-150, 50)


class OleInput(Input):
    """Two windows straddling zero and a fake monotonic event timeline."""

    def __init__(self):
        super().__init__()
        self.source = (51, 101)
        self.dest = (72, 202)
        self.front = self.source
        self.clock = 0.0
        self.timeline = []

    def wait(self, dt):
        self.clock += dt

    def drag_threshold(self):
        return 8, 8

    def move(self, point):
        self.timeline.append((self.clock, "move", point))
        super().move(point)

    def set_pressed(self, kind, name, down):
        self.timeline.append((self.clock, name, down))
        super().set_pressed(kind, name, down)

    def window_at(self, point):
        return self.source if point[0] < 0 else self.dest

    def foreground(self):
        return self.front


def test_cross_desktop_drag_has_threshold_and_drop_hover():
    io = OleInput()
    g = Gestures(io)
    source, target = (-1500, 250), (1800, 800)
    validated = []

    def check_drop():
        validated.append(io.position())
        assert g.held and io.pressed("key", "ctrl")
        io.front = io.dest  # target activation during OLE is legitimate

    msg = g.run(
        "drag",
        points=[source, target],
        duration=0.02,
        cross_window=True,
        modifiers=["ctrl"],
        before_drop=check_drop,
        guard=lambda: None,
        wait=io.wait,
    )
    assert "Verify destination" in msg
    assert not io.pressed_inputs and validated == [target]
    assert io.events[:2] == [("move", source), ("button", "left", True)]
    assert io.events[-2:] == [("button", "left", False), ("key", "ctrl", False)]
    moved = [(t, point) for t, kind, point in io.timeline if kind == "move"]
    assert len(moved) > 60
    first_crossing = next(
        t for t, p in moved if abs(p[0] - source[0]) >= 8 or abs(p[1] - source[1]) >= 8
    )
    modifier_at = next(t for t, k, down in io.timeline if k == "ctrl" and down)
    assert modifier_at - first_crossing >= 0.119
    assert [p for _, p in moved[-2:]] == [target, target]
    assert io.clock - moved[-2][0] >= 0.329


@pytest.mark.parametrize("foreground", ["source", "dest", "other"])
def test_failed_drop_cancels_ole_before_releasing_only_in_pinned_windows(foreground):
    io = OleInput()
    g = Gestures(io)

    def fail():
        io.front = getattr(io, foreground, (99, 999))
        raise RuntimeError("Invalid destination")

    with pytest.raises(RuntimeError, match="Invalid destination"):
        g.run(
            "drag",
            points=[(-100, 80), (400, 150)],
            modifiers=["ctrl"],
            cross_window=True,
            before_drop=fail,
            guard=lambda: None,
            wait=io.wait,
        )
    assert not io.pressed_inputs
    release_events = [e for e in io.events if e[0] != "move"]
    expected = [("key", "ctrl", False)]
    if foreground != "other":
        expected.extend([("key", "esc", True), ("key", "esc", False)])
    expected.append(("button", "left", False))
    assert release_events[-len(expected) :] == expected


def test_ole_destination_replaced_at_same_coordinate_is_cancelled():
    io = OleInput()
    g = Gestures(io)
    with pytest.raises(RuntimeError, match="Drop target changed"):
        g.run(
            "drag",
            points=[(-50, 10), (250, 10)],
            cross_window=True,
            before_drop=lambda: setattr(io, "dest", (72, 999)),
            guard=lambda: None,
            wait=io.wait,
        )
    assert io.events[-3:] == [
        ("key", "esc", True),
        ("key", "esc", False),
        ("button", "left", False),
    ]
    assert not g.held


def test_cross_window_threshold_preflight_and_emergency_interrupt():
    io = OleInput()
    g = Gestures(io)
    with pytest.raises(ValueError, match="threshold"):
        g.run(
            "drag", points=[(-1, 20), (2, 20)], cross_window=True, guard=lambda: None, wait=io.wait
        )
    assert io.events == []

    def interrupt(dt):
        if io.position()[0] > 100:
            g.release()

    with pytest.raises(InterruptedError):
        g.run(
            "drag",
            points=[(-80, 24), (120, 365)],
            cross_window=True,
            guard=lambda: None,
            wait=interrupt,
        )
    assert io.events.count(("button", "left", False)) == 1
    assert io.events.count(("key", "esc", True)) == 1
    assert not io.pressed_inputs


def test_copy_drag_cannot_silently_turn_into_move():
    io = OleInput()
    g = Gestures(io)
    with pytest.raises(InterruptedError, match="Drop modifiers changed"):
        g.run(
            "drag",
            points=[(-40, 10), (140, 10)],
            modifiers=["ctrl"],
            cross_window=True,
            before_drop=lambda: io.pressed_inputs.discard(("key", "ctrl")),
            guard=lambda: None,
            wait=io.wait,
        )
    assert io.events[-3:] == [
        ("key", "esc", True),
        ("key", "esc", False),
        ("button", "left", False),
    ]
    assert not io.pressed_inputs


def test_middle_drag_is_one_hold_over_the_entire_path(rig):
    _, io, run = rig
    t = []
    route = [(18, 110), (94, 160), (130, 265)]
    run("middle_click", points=route, duration=0.65, wait=t.append)
    assert [e for e in io.events if e[0] == "button"] == [
        ("button", "middle", True),
        ("button", "middle", False),
    ]
    assert (
        io.events.index(("button", "middle", True))
        < io.events.index(("move", route[1]))
        < io.events.index(("move", route[2]))
        < io.events.index(("button", "middle", False))
    )
    assert 0.65 <= sum(t) < 1


def test_middle_hold_respects_duration_and_releases_on_user_input(rig):
    _, io, run = rig
    waits = []
    run("middle_click", points=[(10, 60)], duration=1.2, wait=waits.append)
    assert sum(waits) >= 1.2

    def interrupt(dt):
        if ("button", "middle") in io.pressed_inputs:
            raise InterruptedError("takeover")

    with pytest.raises(InterruptedError):
        run("middle_click", points=[(10, 60), (28, 90)], duration=0.6, wait=interrupt)
    assert not io.pressed_inputs


@pytest.mark.parametrize(
    "action,points",
    [
        ("down", [(81, 72)]),
        ("click", [(81, 72)]),
        ("right_click", [(81, 72)]),
        ("drag", [(81, 72), (226, 223)]),
        ("middle_click", [(81, 72), (226, 223)]),
    ],
)
def test_pointer_moves_in_last_button_state_query_before_press(rig, monkeypatch, action, points):
    _, io, run = rig
    original = io.pressed

    def interfere(kind, name):
        if kind == "button" and io.position() == points[0]:
            io.pointer = (82, 72)
        return original(kind, name)

    monkeypatch.setattr(io, "pressed", interfere)
    with pytest.raises(InterruptedError, match="Pointer moved"):
        run(action, points=points)
    assert not any(e[0] == "button" for e in io.events)


@pytest.mark.parametrize("action, completed", [("double_click", 1), ("triple_click", 2)])
def test_multiclick_rechecks_focus_before_each_press(rig, action, completed):
    _, io, run = rig

    def guard():
        if io.events.count(("button", "left", False)) == completed:
            raise InterruptedError("window changed")

    with pytest.raises(InterruptedError, match="window changed"):
        run(action, guard=guard)
    assert io.events == [("button", "left", True), ("button", "left", False)] * completed


def test_new_popup_never_receives_second_click_even_if_foreground_is_unchanged():
    io = OleInput()
    g = Gestures(io)

    def hover_popup(dt):
        if ("button", "left", False) in io.events:
            io.window_at = lambda point: (108, 11)

    with pytest.raises(InterruptedError, match="occluded"):
        g.run("double_click", points=[(-20, 60)], guard=lambda: None, wait=hover_popup)
    assert io.events.count(("button", "left", True)) == 1
    assert not io.pressed_inputs


def test_recheck_guard_after_ole_lookups_before_press():
    io = OleInput()
    g = Gestures(io)
    looked_up = False

    def changed(point):
        nonlocal looked_up
        looked_up = True
        return io.source if point[0] < 0 else io.dest

    def guard():
        if looked_up:
            raise InterruptedError("Focus changed during endpoint query")

    io.window_at = changed
    with pytest.raises(InterruptedError, match="Focus changed"):
        g.run("drag", points=[(-200, 100), (300, 50)], cross_window=True, guard=guard, wait=io.wait)
    assert not any(e[0] == "button" for e in io.events)


def test_recheck_ole_targets_before_crossing_drag_threshold():
    io = OleInput()
    g = Gestures(io)

    def lose_destination(dt):
        if g.held:
            io.dest = (1007, 101)

    with pytest.raises(InterruptedError, match="before drag threshold"):
        g.run(
            "drag",
            points=[(-200, 100), (300, 50)],
            cross_window=True,
            guard=lambda: None,
            wait=lose_destination,
        )
    assert all(abs(e[1][0] + 200) < 8 for e in io.events if e[0] == "move")
    assert io.events[-1] == ("button", "left", False)
    assert not g.held


def test_click_at_current_point_never_adopts_motion_during_initial_guard(rig):
    _, io, run = rig

    def guard():
        io.pointer = (333, 444)

    with pytest.raises(InterruptedError, match="Pointer moved"):
        run("click", guard=guard)
    assert not io.events


@pytest.mark.parametrize(
    "action,points",
    [
        ("triple_click", [(61, 38)]),
        ("double_click", []),
        ("down", [(61, 38)]),
        ("middle_click", [(61, 38), (100, 80)]),
        ("drag", [(61, 38), (100, 80)]),
    ],
)
def test_first_button_down_checks_prior_landing_exactly_once(rig, action, points):
    _, io, run = rig
    events = []
    start = points[0] if points else io.position()

    def verify():
        assert events[-1] == ("guard", start)
        assert io.position() == start
        assert not any(e[0] == "button" for e in io.events)
        events.append(("verify", start))

    run(
        action,
        points=points,
        modifiers=["shift"],
        guard=lambda: events.append(("guard", io.position())),
        before_press=verify,
    )
    assert events.count(("verify", start)) == 1
    assert any(e[0] == "button" for e in io.events)


@pytest.mark.parametrize("reason", ["rejected", "cancelled", "moved"])
def test_failed_landing_verification_does_not_press_and_releases_modifiers(rig, reason):
    _, io, run = rig
    stopped = False

    def verify():
        nonlocal stopped
        if reason == "rejected":
            raise RuntimeError("Focus changed")
        if reason == "cancelled":
            stopped = True
        if reason == "moved":
            io.pointer = (46, 72)

    def guard():
        if stopped:
            raise InterruptedError("Stop")

    with pytest.raises((RuntimeError, InterruptedError)):
        run("right_click", modifiers=["ctrl"], guard=guard, before_press=verify)
    assert io.events == [("key", "ctrl", True), ("key", "ctrl", False)]


def test_explicit_move_to_same_pixel_refreshes_hover_without_a_click(rig):
    _, io, run = rig
    point = io.position()
    run("move", points=[point])
    assert io.events == [("move", point)]


def test_no_refresh_move_while_a_drag_is_held(rig):
    _, io, run = rig
    point = io.position()
    run("down", points=[point])
    io.events.clear()
    run("move", points=[point])
    assert not io.events
    run("up")


def test_sequence_releases_each_chord_and_allows_repeated_digits(rig):
    _, io, run = rig
    result = run("key", sequence=["1", "4", "1", "-", "ctrl+a"])
    assert "completed=5/5" in result
    assert io.events == [
        ("key", k, down) for k in ["1", "4", "1", "-"] for down in (True, False)
    ] + [
        ("key", "ctrl", True),
        ("key", "a", True),
        ("key", "a", False),
        ("key", "ctrl", False),
    ]
    assert not io.pressed_inputs


@pytest.mark.parametrize("series", [[], ["a", "invalid"], ["a", "alt"], ["1+2"], ["a"] * 25])
def test_sequence_preflight_rejects_all_before_input(rig, series):
    _, io, run = rig
    with pytest.raises(ValueError):
        run("key", sequence=series)
    assert not io.events


def test_sequence_reports_only_fully_released_steps_on_focus_loss(rig):
    from src.gestures import SequenceInterrupted

    _, io, run = rig

    def guard():
        if io.events and not io.pressed_inputs:
            raise RuntimeError("focus lost")

    with pytest.raises(SequenceInterrupted, match="completed=1/3") as exc:
        run("key", guard=guard, sequence=["a", "b", "c"])
    assert isinstance(exc.value.__cause__, RuntimeError)
    assert io.events == [("key", "a", True), ("key", "a", False)]
    assert not io.pressed_inputs


def test_infer_only_unambiguous_layout_shift_never_ctrl_or_alt():
    io = object.__new__(_WindowsInput)
    io.mapping = {"*": 0x138, "8": 0x38, "(": 0x139, "9": 0x39, "@": 0x632, "2": 0x32}
    assert io.expand_step(["*"]) == ["shift", "8"]
    assert io.expand_step(["("]) == ["shift", "9"]
    assert io.expand_step(["@"]) == ["@"]
    assert io.expand_step(["ctrl", "*"]) == ["ctrl", "*"]
    io.mapping["x"] = 0x38
    assert io.expand_step(["*"]) == ["*"]


def test_uppercase_key_in_sequence_does_not_change_shortcut_or_named_key():
    from src.gestures import key_sequence

    assert key_sequence(["S", "r", "ctrl+A", "shift+R", "Enter"]) == [
        ["shift", "s"],
        ["r"],
        ["ctrl", "a"],
        ["shift", "r"],
        ["enter"],
    ]
