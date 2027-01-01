"""Same-document drag with simulated AX, button state and Quartz events only."""

import asyncio
import base64
import io
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from test_macos_reasoning import session  # noqa: F401

from src import mcp_server as server
from src.backends.mac_pacing import trajectory
from src.backends.macos import MacOSBackend, WindowBindingLost, _WindowBinding
from src.execution import TargetUnavailable

START, END = (100, 100), (300, 180)
BOUNDS = (20, 20, 400, 300)
PATH = [p for _, p in trajectory(START, END, BOUNDS)]


@pytest.fixture
def drag(monkeypatch):
    b = MacOSBackend.__new__(MacOSBackend)
    b._binding = _WindowBinding("app", "doc", 42, "example", "Drawing")
    b._window = "doc"
    b.stop_check = None
    b._gui = Mock()
    b._bounds = Mock(return_value=BOUNDS)
    b.check_foreground = Mock()
    b.focus_token = Mock(return_value="window")
    b._hit = Mock(return_value="canvas")
    b._attr = Mock(return_value="doc")
    b._pause = Mock(side_effect=lambda _: b._check_stop())
    state = SimpleNamespace(buttons=0, pos=START, sent=[], verify=Mock(), backend=b)
    b.position = lambda: state.pos
    event = SimpleNamespace(pressedMouseButtons=lambda: state.buttons)
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(NSEvent=event))

    def post(tap, ev):
        assert tap == 0 and ev["flags"] == ev["button"] == 0
        state.sent.append((ev["kind"], ev["point"]))
        state.pos = ev["point"]
        state.buttons = int(ev["kind"] != "up")
        if ev["kind"] == "down":
            b._hit.return_value = "drag preview"
            b.focus_token.return_value = "canvas"

    b._as = SimpleNamespace(
        kCGMouseButtonLeft=0, kCGHIDEventTap=0,
        kCGEventLeftMouseDown="down", kCGEventLeftMouseDragged="move", kCGEventLeftMouseUp="up",
        CGEventCreateMouseEvent=lambda _, k, p, button: dict(kind=k, point=p, button=button),
        CGEventSetFlags=lambda ev, flags: ev.update(flags=flags),
        CGEventSetLocation=lambda ev, point: ev.update(point=point),
        CGEventSetTimestamp=lambda ev, stamp: ev.update(stamp=stamp),
        CGEventPost=post,
    )
    return state


def test_drag_follows_paced_path_with_one_press_and_release(drag):
    b = drag.backend
    drag.verify.side_effect = lambda: (not drag.sent) or pytest.fail("verified too late")
    b.drag_current(END, verify=drag.verify)
    drag.verify.assert_called_once_with()
    assert drag.sent == [("down", START), *(("move", p) for p in PATH), ("up", END)]
    assert len(PATH) > 10 and b._pause.call_count >= len(PATH)
    assert b.check_foreground.call_count >= len(PATH) + 2 and not drag.buttons


@pytest.mark.parametrize("failure", [
    "unbound", "sheet", "outside", "short", "same", "button", "covered", "popup",
    "verify", "focus", "lost", "shifted", "stop", "pointer", "no_up", "no_down",
])
def test_drag_rejects_changed_or_unsafe_path_without_input(drag, failure):
    b, verify, end = drag.backend, drag.verify, END
    if failure == "unbound":
        b._binding = None
    elif failure == "sheet":
        b._window = "sheet"
    elif failure == "outside":
        end = (425, 110)
    elif failure == "short":
        end = (105, 105)
    elif failure == "same":
        end = START
    elif failure == "button":
        drag.buttons = 1
    elif failure == "covered":
        def hit(p):
            if p == PATH[5]:
                raise RuntimeError("Covered.")
            return "canvas"
        b._hit.side_effect = hit
    elif failure == "popup":
        b._attr.return_value = "menu"
    elif failure == "verify":
        verify.side_effect = RuntimeError("stale frame")
    elif failure == "focus":
        verify.side_effect = lambda: setattr(b.focus_token, "return_value", "different")
    elif failure == "lost":
        verify.side_effect = lambda: setattr(b.check_foreground, "side_effect", WindowBindingLost())
    elif failure == "shifted":
        verify.side_effect = lambda: setattr(b._bounds, "return_value", (21, 20, 400, 300))
    elif failure == "stop":
        verify.side_effect = lambda: setattr(b, "stop_check", lambda: "Esc")
    elif failure == "pointer":
        verify.side_effect = lambda: setattr(drag, "pos", (200, 200))
    else:
        original = b._as.CGEventCreateMouseEvent
        b._as.CGEventCreateMouseEvent = lambda *a: None if failure == "no_" + a[1] else original(*a)
    exc = InterruptedError if failure in ("stop", "pointer", "button") else TargetUnavailable
    with pytest.raises(exc):
        b.drag_current(end, verify=verify)
    assert not drag.sent


@pytest.mark.parametrize("failure", [
    "esc", "other_button", "takeover", "lost", "covered", "changed_bounds", "new_selection",
    "event", "post", "before_up", "down", "position_unavailable",
])
def test_drag_releases_at_actual_position_and_never_invites_replay(drag, failure):
    b = drag.backend
    post = b._as.CGEventPost

    def interrupt(tap, ev):
        post(tap, ev)
        if failure == "down" and ev["kind"] == "down":
            raise OSError("dispatch uncertain")
        if ev["kind"] == "move" and ev["point"] == END and failure == "before_up":
            b._hit.side_effect = RuntimeError("Covered.")
        if len(drag.sent) != 4:
            return
        if failure == "esc":
            b.stop_check = lambda: "Esc"
        elif failure == "other_button":
            drag.buttons = 3
        elif failure == "takeover":
            drag.pos = (140, 210)
        elif failure == "lost":
            b.check_foreground.side_effect = WindowBindingLost()
        elif failure == "covered":
            b._hit.side_effect = RuntimeError("Covered.")
        elif failure == "changed_bounds":
            b._bounds.return_value = (21, 20, 400, 300)
        elif failure == "new_selection":
            b._binding = None
        elif failure == "event":
            b._as.CGEventCreateMouseEvent = lambda *a: None
        elif failure == "position_unavailable":
            b.position = Mock(side_effect=RuntimeError("Cursor unavailable"))
        elif failure == "post":
            raise TargetUnavailable("Dispatch uncertain")

    b._as.CGEventPost = interrupt
    exc = InterruptedError if failure in ("esc", "other_button", "takeover") else RuntimeError
    with pytest.raises(exc, match="Do not replay") as raised:
        b.drag_current(END, verify=drag.verify)
    assert not isinstance(raised.value, TargetUnavailable)
    expected = {"takeover": (140, 210), "before_up": END, "down": START}.get(failure, PATH[2])
    assert drag.sent[-1] == ("up", expected) and not drag.buttons
    assert sum(e[0] == "up" for e in drag.sent) == sum(e[0] == "down" for e in drag.sent) == 1


@pytest.mark.skipif(sys.platform != "darwin", reason="Mac MCP schema")
def test_drag_and_scroll_send_reusable_cropped_images_over_mcp(session):
    from mcp.shared.memory import create_connected_server_and_client_session

    b, _, frames, _ = session
    crop = (-254, 42, 160, 80)
    frames.capture(b, region=crop, max_side=80, hints=False)
    sent = []

    def dispatch(*args, verify):
        verify()
        sent.append(args)
        b.rendered.paste("red", (46, 32, 206, 112))

    b.drag_current = b.scroll = dispatch

    async def run():
        async with create_connected_server_and_client_session(server.mcp) as client:
            for options in (dict(kind="drag", end_point=[60, 28]), dict(kind="scroll", amount=3)):
                prior = frames.last_id
                result = await client.call_tool("act", dict(
                    frame=prior, target="canvas", point=[30, 20], next_frame=True, **options
                ))
                assert not result.isError
                text, image = result.content
                assert frames.last_id != prior and f"frame={frames.last_id} " in text.text
                assert frames._current(b, frames.last_id).bounds == crop
                assert image.mimeType == "image/png"
                with Image.open(io.BytesIO(base64.b64decode(image.data))) as png:
                    assert png.size == (80, 40) and png.getpixel((40, 20)) == (255, 0, 0)
            plain = await client.call_tool("act", dict(
                kind="scroll", frame=frames.last_id, point=[30, 20], target="canvas", amount=-2
            ))
            assert len(plain.content) == 1 and plain.content[0].text == "executed: scroll"
            assert not frames.last_id

    asyncio.run(run())
    assert sent == [((-133, 99),), (-193, 83, 3), (-193, 83, -2)]


@pytest.mark.parametrize("case", [
    "window", "capture", "title", "cropped", "expanded", "disabled", "stop", "partial",
])
def test_no_image_or_replay_on_failed_dispatch_or_feedback(session, case):
    b, a, frames, args = session
    b.window_matches = Mock(return_value=True)
    original = b.capture

    def capture(region):
        if case == "capture":
            raise OSError("screenshot failed")
        if case == "title":
            b.window_matches.return_value = False
        if case == "stop":
            a.stop_event.set()
        if case == "disabled":
            a.view.enabled = False
        x, y, w, h = region
        return original((x, y, w + {"cropped": -1, "expanded": 1}.get(case, 0), h))

    def dispatch(end, *, verify):
        verify()
        if case == "partial":
            raise RuntimeError("uncertain")
        if case == "window":
            b.state += 1
        b.capture = Mock(side_effect=capture)

    b.drag_current = Mock(side_effect=dispatch)
    args.update(kind="drag", end_point=[130, 55], next_frame=True, window="Drawing")
    result = server.act(**args)
    assert isinstance(result, str) and "Do not replay" in result and not frames.last_id
    assert result.startswith("UNVERIFIED" if case == "partial" else "executed: drag")
    assert ("STOPPED" in result) == (case == "stop")
    if case == "window":
        b.capture.assert_not_called()
    b.drag_current.assert_called_once()


@pytest.mark.parametrize("case", ["double_click", "no_frame", "disabled", "policy"])
def test_next_frame_rejects_mixed_or_unauthorized_actions(session, case, monkeypatch):
    b, _, _, args = session
    b.scroll = b.drag_current = Mock()
    if case == "double_click":
        args.update(gesture="double")
    else:
        args.update(kind="scroll", amount=3)
    if case == "no_frame":
        args["frame"] = ""
    if case == "disabled":
        monkeypatch.setattr(server._config.agent, "vision", False)
    if case == "policy":
        args.update(kind="drag", amount=0, end_point=[130, 55])
        b.labels = ("Delete",)
    result = server.act(next_frame=True, **args)
    assert isinstance(result, str) and result.startswith(("NOT EXECUTED", "BLOCKED"))
    assert not b.clicks
    b.scroll.assert_not_called()


@pytest.mark.parametrize("where,change", [
    ("start", "hit"), ("destination", "hit"), ("start", "appearance"),
    ("destination", "control labels"),
])
def test_refused_drag_shows_hover_in_requested_frame_without_press(session, where, change):
    b, _, frames, args = session
    start, end = (-139, 91), (-39, 121)
    point = start if where == "start" else end
    args.update(kind="drag", end_point=[130, 55], next_frame=True)
    pressed = []

    def drag(stop, *, verify):
        assert b.position() == start and stop == end
        if change == "hit":
            original = b.pointer_identity
            b.pointer_identity = lambda p: {**original(p), "hit": "handle"} if p == point else original(p)
        elif change == "control labels":
            b.point_labels = lambda p: ("hover label",) if p == point else ("canvas",)
        else:
            b.rendered.paste("lime", (145, 61, 177, 101))
        verify()
        pressed.append(stop)

    b.drag_current = Mock(side_effect=drag)
    message, image = server.act(**args)
    assert message.startswith(f"NOT EXECUTED: Drag {where} {change} changed")
    assert "REPLAN" in message and "frame=" + frames.last_id in message
    assert frames.last_id and frames.last_id != args["frame"]
    assert frames.map_points(b, frames.last_id, [args["point"], args["end_point"]]) == [start, end]
    with Image.open(io.BytesIO(image.data)) as png:
        assert png.size == (160, 80)
        if change == "appearance":
            assert png.getpixel((80, 40)) == (0, 255, 0)
    b.drag_current.assert_called_once()
    assert not pressed and not b.clicks


@pytest.mark.parametrize("change", [
    "focus", "window", "covered", "takeover", "cancel", "during_image", "not_requested",
])
def test_refused_drag_drops_unsafe_or_unrequested_hover(session, change):
    b, a, frames, args = session
    args.update(kind="drag", end_point=[130, 55], next_frame=change != "not_requested")
    identity, capture = b.pointer_identity, b.capture
    pictures = []

    def after(region):
        pictures.append(region)
        image = capture(region)
        if change == "during_image":
            b.position_now = (0, 0)
        return image

    def drag(stop, *, verify):
        b.target = "handle"
        try:
            verify()
        finally:
            b.capture = after
            if change == "window":
                b.state += 1
            if change == "focus":
                b.pointer_identity = lambda p: {**identity(p), "focus": "other"}
            if change == "covered":
                b.check_points = Mock(side_effect=RuntimeError("covered"))
            if change == "takeover":
                b.position_now = (0, 0)
            if change == "cancel":
                a.stop_event.set()
        pytest.fail("No press expected")

    b.drag_current = Mock(side_effect=drag)
    result = server.act(**args)
    assert isinstance(result, str) and "frame=" not in result and not frames.last_id
    assert result.startswith("STOPPED" if change == "cancel" else "NOT EXECUTED")
    assert len(pictures) == int(change == "during_image")
    b.drag_current.assert_called_once()
    assert not b.clicks


@pytest.mark.parametrize("change", ["none", "focus", "takeover", "labels", "stop", "later_hit"])
def test_drag_probes_each_endpoint_before_pinning_ax_group(session, change):
    b, a, _, args = session
    args.update(kind="drag", end_point=[130, 55])
    start, end = (-139, 91), (-39, 121)
    queried, settled, pressed = set(), set(), []
    focus = ["canvas"]
    b.focus_token = lambda: focus[0]
    normal = b.pointer_identity

    def labels(point):
        queried.add(point)
        return b.labels

    def wait(delay):
        if delay != 0.04:
            return
        settled.update(queried)
        if end in settled:
            if change == "focus":
                focus[0] = "other"
            if change == "takeover":
                b.position_now = (1, 1)
            if change == "labels":
                b.labels = ("different",)
            if change == "stop":
                a.stop_event.set()
                raise InterruptedError("stopped")

    def identity(point):
        hit = point if point in settled else "previous group"
        if change == "later_hit" and b.position() == start:
            hit = "changed after motion"
        return {**normal(point), "hit": hit}

    def drag(stop, *, verify):
        verify()
        pressed.append(stop)

    b.point_labels, b.pointer_identity, b.drag_current = labels, identity, drag
    a._wait = wait
    result = server.act(**args)
    assert settled == {start, end}
    assert pressed == ([end] if change == "none" else [])
    if change in ("focus", "takeover", "labels", "stop"):
        assert b.position() != start
    if change != "none":
        assert result.startswith("STOPPED" if change == "stop" else "NOT EXECUTED")


@pytest.mark.parametrize("kind", ["click", "move"])
def test_single_frame_actions_return_fresh_image_without_implicit_second_input(session, kind):
    b, a, frames, args = session
    args.update(kind=kind, next_frame=True)
    send = b.move_to

    def move(x, y):
        send(x, y)
        b.rendered.paste("red", (5, 5, 65, 38))

    b.move_to = move
    text, image = server.act(**args)
    assert f"executed: {kind}" in text and f"frame={frames.last_id}" in text
    assert frames.last_id != args["frame"]
    with Image.open(io.BytesIO(image.data)) as png:
        assert png.size == (160, 80) and png.getpixel((10, 10)) == (255, 0, 0)
    a.view.changes.assert_not_called()
    assert "NOT EXECUTED" in server.act(**args)
    assert b.clicks == int(kind == "click")


@pytest.mark.parametrize("case", ["stale", "focus", "disabled", "point", "force", "unsafe", "valid"])
def test_key_feedback_only_scopes_image_and_never_replaces_focus(session, case, monkeypatch):
    b, _, frames, args = session
    b.press = Mock()
    b.require_key_focus = Mock()
    query = dict(kind="key", keys=["f2"], next_frame=True, frame=args["frame"])
    if case == "stale":
        frames.clear()
    elif case == "focus":
        b.require_key_focus.side_effect = TargetUnavailable("Changed")
    elif case == "disabled":
        monkeypatch.setattr(server._config.agent, "vision", False)
    elif case == "point":
        query["point"] = [1, 1]
    elif case == "force":
        query["force"] = True
    elif case == "unsafe":
        query["keys"] = ["command", "q"]
    result = server.act(**query)
    if case == "valid":
        assert result[0].startswith("executed: key") and frames.last_id != query["frame"]
        b.require_key_focus.assert_called_once()
        b.press.assert_called_once_with(["f2"])
    else:
        assert isinstance(result, str) and result.startswith(("NOT EXECUTED", "BLOCKED"))
        b.press.assert_not_called()


@pytest.mark.parametrize("keys", [["delete"], ["shift", "delete"], ["alt", "backspace"]])
def test_post_click_feedback_does_not_bypass_selection_pixel_check(session, keys):
    b, _, frames, args = session
    b.press = Mock()
    b.require_key_focus = Mock()
    text, _ = server.act(**args, next_frame=True)
    assert frames.last_id in text
    b.rendered.putpixel((161, 81), (255, 0, 0))
    denied = server.act(kind="key", keys=keys, frame=frames.last_id, next_frame=True)
    assert denied.startswith("NOT EXECUTED") and "selection" in denied
    assert not frames.last_id and b.clicks == 1
    b.press.assert_not_called()


@pytest.mark.parametrize("case", ["bare", "wrong", "confirmed", "separate"])
def test_auto_click_image_requires_model_to_return_frame_for_deletion(session, case):
    b, _, frames, args = session
    b.press = Mock()
    b.require_key_focus = Mock()
    text, _ = server.act(**args, next_frame=True)
    assert "Before Delete" in text and "next_frame=true" in text
    key_args = {}
    if case == "confirmed":
        key_args = dict(frame=frames.last_id, next_frame=True)
    if case == "wrong":
        key_args = dict(frame=args["frame"], next_frame=True)
    if case == "separate":
        frames.capture(b, hints=False)
    result = server.act(kind="key", keys=["delete"], **key_args)
    if case in ("bare", "wrong"):
        assert result.startswith("NOT EXECUTED") and not frames.last_id
        b.press.assert_not_called()
    else:
        assert "executed: key" in (result[0] if isinstance(result, list) else result)
        b.press.assert_called_once_with(["delete"])
    assert b.clicks == 1


@pytest.mark.parametrize("case", [
    "start", "destination", "no_request", "occluded", "focus", "pointer", "geometry", "esc", "late",
])
def test_pixel_change_before_motion_gives_observation_only_in_original_context(session, case):
    b, agent, frames, args = session
    args.update(kind="drag", end_point=[130, 55], next_frame=case != "no_request")
    origin = b.position()
    b.rendered.putpixel((161, 81) if case == "start" else (261, 111), (255, 0, 0))
    b.move_to = Mock()
    b.drag_current = Mock()
    read, checked = b.capture, b.pointer_identity
    full = []

    def capture(region):
        result = read(region)
        if region == (-300, 10, 320, 160):
            full.append(region)
            if len(full) == 2 and case == "late":
                b.position_now = (99, 88)
        return result

    def identity(point):
        if len(full) and point == (-39, 121):
            if case == "occluded":
                b.check_points = Mock(side_effect=RuntimeError("covered"))
            if case == "focus":
                b.pointer_identity = lambda p: {**checked(p), "focus": "new"}
            if case == "geometry":
                b.state += 1
            if case == "pointer":
                b.position_now = (1, 1)
            if case == "esc":
                agent.stop_event.set()
        return checked(point)

    b.pointer_identity, b.capture = identity, capture
    result = server.act(**args)
    b.move_to.assert_not_called()
    b.drag_current.assert_not_called()
    assert not b.clicks
    if case in ("start", "destination"):
        message, image = result
        assert f"NOT EXECUTED: Drag {case} changed" in message and "REPLAN" in message
        assert frames.last_id != args["frame"] and f"frame={frames.last_id}" in message
        assert image.data and len(full) == 2 and b.position() == origin
    else:
        assert not frames.last_id and isinstance(result, str)
        assert result.startswith("STOPPED" if case == "esc" else "NOT EXECUTED")
        assert len(full) == (2 if case == "late" else 1)


@pytest.fixture
def batch(session):
    b, agent, frames, _ = session
    # A 160x80 frame on a 320x160 document whose origin is on a secondary display.
    steps = [
        dict(kind="drag", point=[16, 25], end_point=[56, 25], target="first box"),
        dict(kind="drag", point=[98, 54], end_point=[140, 54], target="second box"),
    ]
    args = dict(kind="batch", frame=frames.last_id, steps=steps)
    points = frames.map_points(b, frames.last_id, [s["end_point"] for s in steps])
    b.focus_token = lambda: "field"
    b.require_key_focus = Mock()
    b.check_batch_window = Mock()
    frames.frame_focus = frames.last_id, "field"
    wait = agent._wait
    agent._wait = lambda delay: wait(0)  # skip animation time, retain Esc
    sent = []

    def place(point):
        sent.append(point)
        b.position_now = point
        x, y = point[0] + 300, point[1] - 10
        b.rendered.paste("red", (x - 13, y - 13, x + 14, y + 14))

    def drag(end, *, verify):
        verify()
        place(end)

    b.drag_current = drag
    b.click_current = lambda: place(b.position())
    return SimpleNamespace(b=b, agent=agent, frames=frames, args=args, sent=sent, ends=points)


def _batch_message(result):
    return result[0] if isinstance(result, list) else result


@pytest.mark.parametrize("reuse_palette", [True, False])
def test_batch_dispatches_each_drag_once_and_expires_the_original_image(batch, reuse_palette):
    if reuse_palette:
        batch.args["steps"][1]["point"] = batch.args["steps"][0]["point"]
    text, image = server.act(**batch.args)
    assert "executed: batch" in text and "completed=2/2" in text
    assert batch.frames.last_id != batch.args["frame"] and f"frame={batch.frames.last_id}" in text
    with Image.open(io.BytesIO(image.data)) as png:
        for step in batch.args["steps"]:
            assert png.getpixel(tuple(step["end_point"])) == (255, 0, 0)
    assert "REPLAN" in _batch_message(server.act(**batch.args))
    assert batch.sent == batch.ends


@pytest.mark.parametrize("change", [
    "pixels", "hit", "labels", "focus", "window", "pointer", "esc", "uncertain", "no_effect",
])
def test_batch_never_rebinds_or_replays_after_change(batch, change):
    b = batch.b
    first, second = batch.ends
    initial = b.rendered.copy()
    drag, identity = b.drag_current, b.pointer_identity

    def dispatch(end, *, verify):
        drag(end, verify=verify)
        if change == "pixels":
            b.rendered.putpixel((second[0] + 300, second[1] - 10), (1, 2, 3))
        elif change == "hit":
            b.pointer_identity = lambda p: {**identity(p), "hit": "new"} if p == second else identity(p)
        elif change == "labels":
            b.point_labels = lambda p: ("different",) if p == second else b.labels
        elif change == "focus":
            b.focus_token = lambda: "other"
        elif change == "window":
            b.state += 1
        elif change == "pointer":
            b.position_now = (1, 2)
        elif change == "esc":
            batch.agent.stop_event.set()
        elif change == "uncertain":
            raise RuntimeError("dispatch uncertain")
        elif change == "no_effect":
            b.rendered = initial

    b.drag_current = dispatch
    text = _batch_message(server.act(**batch.args))
    assert batch.sent == [first] and batch.frames.last_id != batch.args["frame"]
    assert "completed=" in text and ("REPLAN" in text or "STOPPED" in text)
    if change in ("pixels", "hit", "labels"):
        assert "completed=1/2" in text
    if change == "uncertain":
        assert "UNVERIFIED" in text and "completed=0/2" in text
    if change == "esc":
        assert "STOPPED" in text
    if change == "pointer":
        assert b.position() == (1, 2)


def test_batch_rechecks_the_second_drop_after_hover(batch):
    b = batch.b
    move = b.move_to

    def hover(x, y):
        move(x, y)
        if batch.sent:
            b.target = "different control"

    b.move_to = hover
    text = _batch_message(server.act(**batch.args))
    assert "completed=1/2" in text and "REPLAN" in text
    assert batch.sent == batch.ends[:1]


@pytest.mark.parametrize("case", [
    "unsafe", "sheet", "expired", "force", "outside", "overlap", "focus", "nested_force", "key",
])
def test_batch_checks_the_entire_plan_before_moving(batch, case):
    b, args = batch.b, batch.args
    b.move_to = Mock(wraps=b.move_to)
    if case == "unsafe":
        b.point_labels = lambda p: ("Delete",) if p == batch.ends[1] else b.labels
    elif case == "sheet":
        b.check_batch_window.side_effect = TargetUnavailable("attached sheet")
    elif case == "expired":
        batch.frames._clock = lambda: float("inf")
    elif case == "force":
        args["force"] = True
    elif case == "overlap":
        args["steps"][1]["point"] = args["steps"][0]["end_point"]
    elif case == "focus":
        batch.frames.frame_focus = None
    elif case == "nested_force":
        args["steps"][1]["force"] = True
    elif case == "key":
        args["steps"][1] = dict(kind="key", keys=["enter"])
    else:
        args["steps"][1]["end_point"] = [160, 54]
    text = _batch_message(server.act(**args))
    assert "executed: batch" not in text and not batch.sent
    b.move_to.assert_not_called()
    if case == "unsafe":
        assert "BLOCKED" in text


@pytest.mark.skipif(sys.platform != "darwin", reason="Mac MCP schema")
def test_batch_over_mcp_keeps_post_click_delete_guard(batch):
    from mcp.shared.memory import create_connected_server_and_client_session

    batch.args["steps"][1] = dict(kind="click", point=[140, 54], target="second box")

    async def run():
        async with create_connected_server_and_client_session(server.mcp) as client:
            tools = (await client.list_tools()).tools
            schema = next(t.inputSchema for t in tools if t.name == "act")
            assert "steps" in schema["properties"]
            result = await client.call_tool("act", batch.args)
            assert not result.isError
            text, image = result.content
            assert "completed=2/2" in text.text and image.mimeType == "image/png"
            assert batch.sent == batch.ends

    asyncio.run(run())
    batch.b.press = Mock()
    denied = server.act(kind="key", keys=["delete"])
    assert "NOT EXECUTED" in denied and "selection" in denied
    batch.b.press.assert_not_called()


def test_batch_checks_takeover_during_the_indicator_delay(batch):
    def take_over(action, element):
        if batch.sent:
            batch.b.position_now = (99, 90)

    batch.agent._indicate = take_over
    result = _batch_message(server.act(**batch.args))
    assert "STOPPED" in result and "completed=1/2" in result
    assert batch.sent == batch.ends[:1] and batch.b.position() == (99, 90)


def test_batch_allows_a_steady_source_but_does_not_reuse_a_changed_one(batch):
    steps = batch.args["steps"]
    steps[1]["point"] = steps[0]["point"]
    steps.append(dict(kind="drag", point=steps[0]["point"], end_point=[140, 16], target="third"))
    drag = batch.b.drag_current

    def change_source(end, *, verify):
        drag(end, verify=verify)
        if len(batch.sent) == 2:
            batch.b.rendered.putpixel((33, 51), (255, 255, 255))

    batch.b.drag_current = change_source
    result = _batch_message(server.act(**batch.args))
    assert "completed=2/3" in result and "REPLAN" in result
    assert batch.sent == batch.ends


@pytest.mark.parametrize("outcome", ["stable", "label", "hit", "stop"])
def test_hover_settles_each_ax_endpoint_without_rebinding(batch, outcome):
    b, agent = batch.b, batch.agent
    initial, identity, labels = b.drag_current, b.pointer_identity, b.point_labels
    state = dict(hover=False, queried=None, settled=None)

    def read_labels(p):
        state["queried"] = p
        if state["hover"] and outcome == "label":
            return ("changed control",)
        return labels(p)

    def settle(seconds):
        if state["hover"] and seconds == 0.04:
            state["settled"] = state["queried"]
            if outcome == "stop":
                agent.stop_event.set()
        wait(0)

    def current(p):
        if state["hover"] and (state["settled"] != p or outcome == "hit"):
            return {**identity(p), "hit": "another element"}
        return identity(p)

    def drag(end, *, verify):
        state.update(hover=True, settled=None)
        try:
            initial(end, verify=verify)
        finally:
            state["hover"] = False

    wait = agent._wait
    b.point_labels, b.pointer_identity, agent._wait = read_labels, current, settle
    b.drag_current = drag
    message = _batch_message(server.act(**batch.args))
    if outcome == "stable":
        assert "completed=2/2" in message and batch.sent == batch.ends
    else:
        assert ("STOPPED" if outcome == "stop" else "REPLAN") in message
        assert not batch.sent
