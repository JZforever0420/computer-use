"""Regression tests for delayed pointer input. No live application access."""

from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from src.models import Target
from src.pointer_guard import LandingMismatch, PointerGuard
from src.targeting import point_and_verify

HERE = (-1010, 55)
DEST = (-280, 90)


class Screen:
    def __init__(self):
        self.pos = HERE
        self.focus = 12
        self.owner = 101
        self.dest = HERE
        self.duplicate = False
        self.plain = False
        self.moves = []
        self.clicks = []
        self.lookup = False

    def position(self):
        return self.pos

    def check_foreground(self):
        pass

    def pointer_identity(self, point):
        return {"focus": self.focus, "window": self.owner, "hit": 11 if point == self.dest else 99}

    def move_to(self, x, y):
        self.pos = (x, y)
        self.moves.append(self.pos)

    def click_current(self):
        self.clicks.append(self.pos)

    def capture(self, rect):
        pytest.fail("Must not use a screen DC with possible overlays")

    def capture_landing(self, rect):
        x, y, w, h = rect
        if w > 100:
            self.lookup = True
        im = Image.new("RGB", (w, h), "#f3f6fd")
        d = ImageDraw.Draw(im)
        for cx, cy in [self.dest, (-500, 100)] if self.duplicate else [self.dest]:
            a, b = cx - x, cy - y
            d.rectangle((a - 65, b - 40, a + 65, b + 40), fill="#1845a5")
            if not self.plain:
                d.text((a - 36, b - 10), "NEXT 73", font_size=18, fill="white")
        return im, (x, y)


def test_unchanged_hover_uses_window_capture():
    b = Screen()
    g = PointerGuard()
    g.arm(b, HERE)
    g.check(b)
    assert not b.lookup and g.point == HERE


@pytest.mark.parametrize("duplicate,plain", [(False, False), (True, False), (False, True)])
def test_moved_landing_never_clicks_and_only_hints_a_unique_match(duplicate, plain):
    b = Screen()
    b.plain = plain
    g = PointerGuard()
    g.arm(b, HERE)
    b.dest = DEST
    b.duplicate = duplicate
    with pytest.raises(LandingMismatch) as info:
        g.check(b)
    assert info.value.reason == "hit"
    assert getattr(info.value, "candidate", None) == (None if duplicate or plain else DEST)
    assert not b.moves and not b.clicks and g.point is None


@pytest.mark.parametrize("kind", ["pointer", "window", "focus", "manual"])
def test_never_seek_a_target_across_user_takeover_or_window_change(kind):
    b = Screen()
    g = PointerGuard()
    g.arm(b, HERE)
    if kind == "pointer":
        b.pos = DEST
    if kind == "window":
        b.owner += 1
    if kind == "focus":
        b.focus += 1
    if kind == "manual":
        g.mark_dirty()
    with pytest.raises(LandingMismatch) as info:
        g.check(b)
    assert info.value.reason == kind
    assert not b.lookup and not b.clicks


@pytest.mark.parametrize("bad_focus", [False, True])
def test_second_hit_check_with_overlay_allows_a_moving_control_but_not_a_focus_change(bad_focus):
    b = Screen()

    def reread(element, point):
        b.dest = DEST
        return DEST

    b.control_point = reread

    def wait(s):
        if s == 0.16 and bad_focus:
            b.focus += 1

    def perform():
        return point_and_verify(
            SimpleNamespace(backend=b),
            HERE,
            Target(source="control", center=HERE, element_id="e1", label="test"),
            click=True,
            wait=wait,
            overlay=SimpleNamespace(
                cursor=lambda *a: None, banner=lambda x: None, ripple=lambda *a: None
            ),
        )

    if bad_focus:
        with pytest.raises(RuntimeError, match="focus"):
            perform()
        assert not b.clicks
    else:
        assert "2 attempt" in perform()
        assert b.moves == [HERE, DEST] and b.clicks == [DEST]


@pytest.mark.parametrize(
    "active,matched,change,expected",
    [(9, 9, False, True), (9, 2, False, False), (9, 9, True, False), (9, None, False, False)],
)
def test_window_ref_guard_checks_hwnd_without_refocusing(
    monkeypatch, active, matched, change, expected
):
    import sys

    if sys.platform != "win32":
        pytest.skip("Windows-only window refs")
    from src import app_switch
    from src.backends import windows

    readings = iter((active, active + int(change)))
    monkeypatch.setattr(windows.win32gui, "GetForegroundWindow", lambda: next(readings))

    def find(label):
        if matched is None:
            raise ValueError("Stale window ref")
        return matched

    monkeypatch.setattr(app_switch, "find_window", find)
    assert windows.WindowsBackend.window_matches(None, "w2") is expected


def test_canvas_relocation_keeps_same_focus_when_only_query_point_differs():
    class Canvas(Screen):
        def pointer_identity(self, point):
            return point, (33,) * 12, None, ("editor", self.focus)

    b = Canvas()
    g = PointerGuard()
    g.arm(b, HERE)
    b.dest = DEST
    with pytest.raises(LandingMismatch) as problem:
        g.check(b)
    assert problem.value.reason == "appearance" and problem.value.candidate == DEST
    assert not b.moves and not b.clicks


def test_a_second_hit_change_during_calibration_must_cancel_the_correction():
    b = Screen()
    b.control_point = lambda element, point: DEST

    def reread(element, point):
        b.dest = DEST
        return DEST

    b.control_point = reread

    def wait(delay):
        if delay == 0.16:
            b.dest = HERE

    overlay = SimpleNamespace(cursor=lambda *a: None, banner=lambda x: None, ripple=lambda *a: None)
    with pytest.raises(RuntimeError, match="changed"):
        point_and_verify(
            SimpleNamespace(backend=b),
            HERE,
            Target(source="control", center=HERE, element_id="e1", label="Next"),
            click=True,
            wait=wait,
            overlay=overlay,
        )
    assert b.moves == [HERE] and not b.clicks
