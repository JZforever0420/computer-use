"""Exercise raw hook filters and callback routing without installing any system hooks."""

import sys
from types import SimpleNamespace

import pytest

from src import hotkey


class Event:
    """The filters may inspect only flags, never pointer coordinates or typed keys."""

    def __init__(self, flags=0):
        self.flags = flags

    def __getattr__(self, name):
        pytest.fail(f"event content accessed: {name}")


class FakeListener:
    def __init__(self, **kwargs):
        self.callbacks = kwargs
        self.running = False

    def start(self):
        self.running = True

    def wait(self):
        assert self.running

    def stop(self):
        self.running = False

    def event(self, msg, flags=0, key=None):
        gate = self.callbacks.get("win32_event_filter")
        if gate and not gate(msg, Event(flags)):
            return
        if msg in (0x100, 0x104):
            self.callbacks["on_press"](key)
        if msg in (0x101, 0x105):
            self.callbacks["on_release"](key)


@pytest.fixture
def hooks(monkeypatch):
    names = ["ctrl_l", "ctrl_r", "shift_l", "shift_r", "alt_l", "alt_r", "esc"]
    keys = SimpleNamespace(**{x: object() for x in names})
    monkeypatch.setitem(
        sys.modules,
        "pynput",
        SimpleNamespace(
            keyboard=SimpleNamespace(Listener=FakeListener, Key=keys),
            mouse=SimpleNamespace(Listener=FakeListener),
        ),
    )
    monkeypatch.setattr(hotkey, "sys", SimpleNamespace(platform="win32"))
    events = []
    watch = hotkey.HotkeyStop(on_stop=lambda: events.append("stop"))
    watch.start()
    return SimpleNamespace(
        watch=watch,
        keys=keys,
        events=events,
        kb=watch._listener,
        cancel=lambda: events.append("cancel"),
        dirty=lambda: events.append("dirty"),
    )


def test_motion_out_and_back_only_invalidates_landing(hooks):
    h = hooks
    h.watch.watch_takeover(h.cancel, on_pointer_input=h.dirty)
    h.watch._mouse.event(0x200)
    h.watch._mouse.event(0x200)
    assert h.events == ["dirty", "dirty"]


@pytest.mark.parametrize("msg", range(0x200, 0x20F))
def test_button_up_and_move_not_forwarded_to_old_handler(hooks, msg):
    h = hooks
    h.watch.watch_takeover(h.cancel, h.dirty)
    h.watch._mouse.event(msg)
    assert h.events.count("dirty") == 1
    assert h.events.count("cancel") == int(msg in (0x201, 0x204, 0x207, 0x20A, 0x20E))


@pytest.mark.parametrize("flags", [1, 2, 3])
def test_injected_mouse_input_is_ignored(hooks, flags):
    h = hooks
    h.watch.watch_takeover(h.cancel, h.dirty)
    for msg in range(0x200, 0x20F):
        h.watch._mouse.event(msg, flags)
    assert not h.events


@pytest.mark.parametrize("flags", [0x02, 0x10, 0x12, 0x90, 0x32])
def test_injected_keys_do_not_cancel_or_touch_stop_hotkey(hooks, flags):
    h = hooks
    h.watch.watch_takeover(h.cancel, h.dirty)
    for msg in (0x100, 0x104, 0x101, 0x105):
        h.kb.event(msg, flags, h.keys.esc)
    assert not h.events and not h.watch._pressed


@pytest.mark.parametrize(("down", "up"), [(0x100, 0x101), (0x104, 0x105)])
def test_physical_keydown_and_keyup_preserve_stop_combo(hooks, down, up):
    h = hooks
    h.watch.watch_takeover(h.cancel, h.dirty)
    h.kb.event(down, 0x01, h.keys.esc)
    assert h.events == ["dirty", "cancel", "stop"]
    h.kb.event(up, 0x80, h.keys.esc)
    assert h.events == ["dirty", "cancel", "stop", "dirty"]
    assert not h.watch._pressed


def test_unrelated_character_is_never_retained(hooks):
    h = hooks
    h.watch.watch_takeover(h.cancel, h.dirty)
    h.kb.event(0x100, key=SimpleNamespace(char="x"))
    assert not h.watch._pressed
    assert h.events == ["dirty", "cancel"]


def test_optional_callback_and_hook_lifetime(hooks):
    h = hooks
    h.watch.watch_takeover(h.cancel)
    mouse = h.watch._mouse
    mouse.event(0x200)
    mouse.event(0x20E)
    h.kb.event(0x100, key=h.keys.esc)
    assert h.events == ["cancel", "cancel", "stop"]
    h.watch.watch_takeover(h.cancel, h.dirty)
    assert mouse is h.watch._mouse
    h.events.clear()
    mouse.event(0x1FF)
    h.kb.event(0x102)
    assert not h.events
    mouse.event(0x200)
    assert h.events == ["dirty"]
    h.watch.stop()
    assert not h.kb.running and not mouse.running
    assert not h.watch._pressed
    mouse.event(0x201)
    assert h.events == ["dirty"]


def test_non_windows_never_registers_physical_signal(hooks, monkeypatch):
    monkeypatch.setattr(hotkey, "sys", SimpleNamespace(platform="darwin"))
    watch = hotkey.HotkeyStop(on_stop=lambda: hooks.events.append("stop"))
    watch.watch_takeover(hooks.cancel, hooks.dirty)
    watch.start()
    assert watch._mouse is None
    assert "win32_event_filter" not in watch._listener.callbacks
    watch._listener.event(0x100, key=hooks.keys.esc)
    assert hooks.events == ["cancel", "stop"]
