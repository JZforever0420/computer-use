"""Offline pointer snapshots. A failure must not dispatch any mouse events."""

from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from src.pointer_guard import PointerGuard

POINT = (-279, 652)


class Desktop:
    def __init__(self):
        self.xy = POINT
        self.identity = {"owner": 321, "hit": 123, "focus": 987, "bounds": (10, 20, 70, 32)}
        self.ink = Image.new("RGB", (97, 57), "white")
        ImageDraw.Draw(self.ink).rectangle((13, 13, 83, 43), fill="#24578a")
        self.regions = []
        self.callback = None
        self.occluded = False
        self.foreground = True
        self.offset = (0, 0)

    def position(self):
        return self.xy

    def pointer_identity(self, point):
        assert point == POINT
        return self.identity

    def check_points(self, points, drop_window):
        assert points == [POINT] and not drop_window
        if self.occluded:
            raise RuntimeError("occlusion")

    def check_foreground(self):
        if not self.foreground:
            raise RuntimeError("foreground")

    def capture(self, region):
        self.regions.append(region)
        if self.callback:
            self.callback()
        x, y, _, _ = region
        return self.ink, (x + self.offset[0], y + self.offset[1])


@pytest.fixture
def rig():
    b = Desktop()
    g = PointerGuard()
    assert g.point is None
    g.arm(b, list(POINT))
    return b, g


def test_signed_coordinates_local_only_and_repeated_check(rig):
    backend, guard = rig
    assert guard.point == POINT
    guard.check(backend)
    guard.check(backend)
    for rect in backend.regions:
        x, y, w, h = rect
        assert w <= 128 and h <= 80
        assert (x + w // 2, y + h // 2) == POINT
    guard.clear()
    guard.clear()
    assert guard.point is None
    with pytest.raises(RuntimeError, match="No verified"):
        guard.check(backend)


@pytest.mark.parametrize("field", ["owner", "hit", "focus", "bounds"])
def test_identity_changed_at_identical_pointer_coordinates(rig, field):
    b, g = rig
    b.identity[field] = None
    with pytest.raises(RuntimeError, match="changed"):
        g.check(b)
    assert g.point is None
    assert len(b.regions) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("xy", (POINT[0] + 1, POINT[1])),
        ("foreground", False),
        ("occluded", True),
        ("identity", None),
        ("offset", (1, 0)),
        ("offset", (100, 0)),
    ],
)
def test_shift_occlusion_or_lost_control_invalidates_guard(rig, field, value):
    b, g = rig
    setattr(b, field, value)
    with pytest.raises(RuntimeError):
        g.check(b)
    assert g.point is None


@pytest.mark.parametrize("rect", [(13, 13, 83, 43), (44, 22, 54, 33), (16, 21, 31, 34)])
def test_removed_control_or_small_changed_icon_blocks_even_if_identity_is_constant(rig, rect):
    b, g = rig
    ImageDraw.Draw(b.ink).rectangle(rect, fill="white")
    with pytest.raises(RuntimeError, match="appearance"):
        g.check(b)
    assert g.point is None


def test_hover_tint_and_blinking_caret_do_not_change_original_signature(rig):
    b, g = rig
    d = ImageDraw.Draw(b.ink)
    d.rectangle((13, 13, 83, 43), fill="#356899")
    d.line((48, 20, 48, 40), width=2, fill="white")
    g.check(b)
    d.line((48, 20, 48, 40), width=2, fill="#356899")
    g.check(b)
    # Comparing against the original prevents gradual drift escaping the check.
    d.rectangle((13, 13, 83, 43), fill="#82adbb")
    with pytest.raises(RuntimeError):
        g.check(b)


@pytest.mark.parametrize("stage", ["arm", "check"])
@pytest.mark.parametrize("reason", ["move", "focus", "stop", "capture"])
def test_changes_during_capture_abort_without_rearming(rig, stage, reason):
    b, g = rig

    def interfere():
        if reason == "move":
            b.xy = 0, 0
        if reason == "focus":
            b.identity["focus"] += 1
        if reason == "stop":
            g.clear()
        if reason == "capture":
            raise OSError("gone")

    b.callback = interfere
    with pytest.raises(RuntimeError):
        g.arm(b, POINT) if stage == "arm" else g.check(b)
    assert g.point is None


def test_disallow_different_backend_and_invalid_rearm(rig):
    b, g = rig
    with pytest.raises(RuntimeError):
        g.check(Desktop())
    assert not g.point
    g.arm(b, POINT)
    with pytest.raises(RuntimeError):
        g.arm(b, [POINT[0], False])
    assert g.point is None


def test_no_native_token_falls_back_to_window_and_patch():
    b = Desktop()
    f = SimpleNamespace(
        position=b.position,
        frame_identity=lambda: b.identity["owner"],
        check_foreground=b.check_foreground,
        capture=b.capture,
    )
    g = PointerGuard()
    g.arm(f, POINT)
    g.check(f)
    b.identity["owner"] = 0
    with pytest.raises(RuntimeError):
        g.check(f)
    g.arm(f, POINT)
    b.ink = Image.new("RGB", b.ink.size, "white")
    with pytest.raises(RuntimeError):
        g.check(f)


def test_no_capture_position_and_visibility_still_checked():
    b = Desktop()
    f = SimpleNamespace(
        position=b.position, check_points=b.check_points, check_foreground=b.check_foreground
    )
    g = PointerGuard()
    g.arm(f, POINT)
    g.check(f)
    b.occluded = True
    with pytest.raises(RuntimeError):
        g.check(f)
    b.occluded = False
    g.arm(f, POINT)
    b.xy = 0, 0
    with pytest.raises(RuntimeError):
        g.check(f)


def test_cropped_desktop_edge_keeps_center_validation():
    b = Desktop()
    b.offset = (48, 28)
    b.ink = Image.new("RGB", (49, 29), "#15445c")
    g = PointerGuard()
    g.arm(b, POINT)
    g.check(b)
    ImageDraw.Draw(b.ink).rectangle((0, 0, 8, 8), fill="white")
    with pytest.raises(RuntimeError):
        g.check(b)


def test_small_icon_under_pointer_cannot_disappear(rig):
    b, g = rig
    ImageDraw.Draw(b.ink).rectangle((46, 26, 49, 29), fill="white")
    with pytest.raises(RuntimeError, match="appearance"):
        g.check(b)


def test_real_input_then_same_position_invalidates_landing_even_across_a_read(rig):
    backend, guard = rig
    backend.xy = (POINT[0] + 100, POINT[1])
    guard.mark_dirty()
    backend.xy = POINT
    with pytest.raises(RuntimeError, match="Physical input"):
        guard.check(backend)
    assert guard.point is None
    guard.arm(backend, POINT)
    guard.check(backend)


def test_manual_activity_during_image_probe_blocks_press(rig):
    backend, guard = rig
    backend.callback = guard.mark_dirty
    with pytest.raises(RuntimeError, match="Physical input"):
        guard.check(backend)
    assert guard.point is None


def test_disabled_visual_mode_does_not_capture_any_image():
    backend = Desktop()
    guard = PointerGuard(use_visual=False)
    guard.arm(backend, POINT)
    guard.check(backend)
    assert not backend.regions
    backend.identity["focus"] = 12345
    with pytest.raises(RuntimeError, match="changed"):
        guard.check(backend)


def test_cursor_read_establishes_a_guard_and_never_rebases_dirty_position(monkeypatch):
    from unittest.mock import Mock

    from src import mcp_server as server

    b = Desktop()
    g = PointerGuard()
    agent = SimpleNamespace(backend=b, pointer_guard=g, _stop_reason=lambda: None)
    monkeypatch.setattr(server, "_agent", agent)
    monkeypatch.setattr(server, "_get_agent", lambda: agent)
    monkeypatch.setattr(
        server, "_interaction", SimpleNamespace(mouse=SimpleNamespace(held=False), frames=Mock())
    )
    monkeypatch.setattr(server, "_ensure_listener", Mock())
    assert server.observe(mode="cursor") == f"cursor @ {POINT}"
    assert g.point == POINT
    server._pointer_activity()
    assert "unverified target" in server.observe(mode="cursor")
    assert g.point is None
    assert g.rejected
    server._interaction.frames.clear.assert_called_once()
    assert server._ensure_listener.call_count == 2
