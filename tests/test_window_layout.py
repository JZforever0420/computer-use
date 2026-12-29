"""Pure geometry and state transitions for two windows. Never query a real HWND."""

from dataclasses import replace

import pytest

from src.window_layout import WindowLayout, _Window


def sample(hwnd=1, *, state=1, monitor=1, work=(-1800, 40, 0, 1080), dpi=144):
    x = work[0] + hwnd * 40
    # The saved workspace placement has a different origin to the screen.
    return _Window(
        hwnd,
        (hwnd, hwnd + 1024, "Application"),
        monitor,
        work,
        dpi,
        (x - 9, 80, x + 639, 709),
        (x, 80, x + 630, 700),
        (0, state, (-1, -1), (-1, -1), (x - 9, 40, x + 639, 669)),
        state == 1,
    )


class Native:
    def __init__(self, left=None, right=None):
        self.windows = {1: left or sample(1), 2: right or sample(2)}
        self.moved = []
        self.normalized = []
        self.restored = []
        self.blocked = set()
        self.min_width = {1: 0, 2: 0}
        self.replacement = None

    def inspect(self, hwnd):
        return self.windows[hwnd]

    def normalize(self, w):
        self.normalized.append(w.hwnd)
        self.windows[w.hwnd] = replace(w, normal=True)

    def move(self, w, rect):
        self.moved.append(w.hwnd)
        if w.hwnd == self.replacement:
            self.windows[w.hwnd] = replace(w, identity=(37, 88, "Replacement"))
            return
        device = self.windows[2]
        left, top, right, bottom = rect
        margin = round(device.dpi / 16)
        right = max(right, left + 2 * margin + self.min_width[w.hwnd])
        self.windows[w.hwnd] = replace(
            w,
            monitor=device.monitor,
            dpi=device.dpi,
            work=device.work,
            placement=(0, 1, (-1, -1), (-1, -1), rect),
            outer=(left, top, right, bottom),
            frame=(left + margin, top, right - margin, bottom - margin),
        )

    def settle(self):
        pass

    def restore(self, w):
        if w.hwnd in self.blocked:
            raise OSError("temporary")
        self.restored.append(w.hwnd)
        self.windows[w.hwnd] = w


def test_work_area_clipping_negative_origin_dpi_and_reversal():
    io = Native()
    original = dict(io.windows)
    layout = WindowLayout(io)
    result = layout.arrange(1, 2)
    assert result.startswith("Arranged") and "144 DPI" in result
    assert layout.handles == (1, 2)
    assert io.windows[1].frame == (-1800, 40, -909, 1080)
    assert io.windows[2].frame == (-891, 40, 0, 1080)
    assert io.windows[1].outer == (-1809, 40, -900, 1089)
    assert layout.restore().startswith("Restored 2")
    assert io.windows == original and layout.handles == ()
    assert layout.restore().startswith("Restored 0")


def test_odd_work_width_and_nonzero_secondary_monitor_origin():
    work = (3840, -100, 5761, 950)
    io = Native(sample(1, dpi=96, work=work), sample(2, dpi=96, work=work))
    layout = WindowLayout(io)
    layout.arrange(1, 2)
    assert io.windows[1].frame == (3840, -100, 4794, 950)
    assert io.windows[2].frame == (4806, -100, 5761, 950)


def test_cross_monitor_move_remeasures_nonclient_margins_and_preserves_initial_placement():
    io = Native(sample(1, monitor=2, dpi=96, work=(0, 0, 1900, 1080)))
    io.windows[1] = replace(io.windows[1], outer=(34, 80, 676, 706))
    original = dict(io.windows)
    layout = WindowLayout(io)
    layout.arrange(1, 2)
    assert io.moved.count(1) == 2
    assert io.windows[1].frame[0] == -1800
    assert io.windows[1].monitor == 1 and io.windows[1].dpi == 144
    layout.restore()
    assert io.windows == original


def test_arranging_again_preserves_minimized_and_maximized_window_placement():
    io = Native(sample(1, state=2), sample(2, state=3))
    initial = dict(io.windows)
    layout = WindowLayout(io)
    layout.arrange(1, 2)
    layout.arrange(1, 2)
    assert io.normalized == [1, 2]
    with pytest.raises(RuntimeError, match="pending"):
        layout.arrange(2, 1)
    layout.restore()
    assert io.windows == initial


@pytest.mark.parametrize("pair", [(0, 1), (1, 0), (5, 5)])
def test_invalid_pair_has_no_native_side_effects(pair):
    io = Native()
    layout = WindowLayout(io)
    with pytest.raises(ValueError):
        layout.arrange(*pair)
    assert not io.moved and not layout.handles


@pytest.mark.parametrize("side", [1, 2])
def test_enforced_minimum_width_is_taken_from_neighbor(side):
    io = Native()
    io.min_width[side] = 1050
    layout = WindowLayout(io)
    layout.arrange(1, 2)
    l, r = io.windows[1].frame, io.windows[2].frame
    assert r[0] - l[2] == 18 and l[0] == -1800 and r[2] == 0
    assert io.windows[side].frame[2] - io.windows[side].frame[0] == 1050


def test_pair_too_wide_is_rolled_back_once():
    io = Native()
    io.min_width = {1: 950, 2: 1040}
    initial = dict(io.windows)
    layout = WindowLayout(io)
    with pytest.raises(RuntimeError, match="cannot fit"):
        layout.arrange(1, 2)
    assert io.windows == initial and not layout.handles
    assert io.restored == [1, 2]


def test_reused_handle_is_not_restored_and_other_window_is_recovered():
    io = Native()
    first = io.windows[1]
    io.replacement = 2
    layout = WindowLayout(io)
    with pytest.raises(RuntimeError, match="identity changed"):
        layout.arrange(1, 2)
    assert io.restored == [1] and io.windows[1] == first
    assert io.windows[2].identity[-1] == "Replacement"
    assert not layout.handles


def test_failed_restore_can_be_retried_independently():
    io = Native()
    layout = WindowLayout(io)
    layout.arrange(1, 2)
    io.blocked = {1}
    with pytest.raises(RuntimeError, match="temporary"):
        layout.restore()
    assert layout.handles == (1,) and io.restored == [2]
    io.blocked.clear()
    assert layout.restore().startswith("Restored 1")
    assert not layout.handles and io.restored == [2, 1]
