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


@pytest.mark.parametrize("case", ["click", "no_frame", "disabled", "policy"])
def test_next_frame_only_for_enabled_authorized_frame_drags_or_scrolls(session, case, monkeypatch):
    b, _, _, args = session
    b.scroll = b.drag_current = Mock()
    if case != "click":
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
