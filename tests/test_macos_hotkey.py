"""macOS stop key checks. Never install an event tap or send a key."""

import sys
from unittest.mock import Mock

import pytest

from src.hotkey import HotkeyStop

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS pynput backend")


@pytest.fixture
def keyboard(monkeypatch):
    import Quartz
    from pynput import keyboard
    from pynput.keyboard import _darwin

    monkeypatch.setattr(_darwin, "keycode_context", Mock(side_effect=AssertionError))
    monkeypatch.setattr(Quartz, "CGPreflightListenEventAccess", lambda: True)
    monkeypatch.setattr(keyboard.Listener, "_create_event_tap", Mock(return_value=None))
    return keyboard


@pytest.mark.parametrize("permission", [False, True])
def test_no_monitor_permission_or_missing_tap_stops_startup(keyboard, monkeypatch, permission):
    import Quartz
    from pynput.keyboard import _darwin

    monkeypatch.setattr(Quartz, "CGPreflightListenEventAccess", lambda: permission)
    watch = HotkeyStop(on_stop=Mock())
    with pytest.raises(RuntimeError, match="Input Monitoring"):
        watch.start()
    assert not watch.running
    assert keyboard.Listener._create_event_tap.call_count == int(permission)
    _darwin.keycode_context.assert_not_called()


def test_software_esc_does_not_stop_or_release_physical_hotkey(keyboard, monkeypatch):
    from pynput._util.darwin import ListenerMixin

    def fake_loop(self):
        self._loop = object()
        self._mark_ready()

    monkeypatch.setattr(ListenerMixin, "_run", fake_loop)
    stop = Mock()
    watch = HotkeyStop(on_stop=stop)
    watch.start()
    listener = watch._listener
    assert watch.running
    listener.on_press(keyboard.Key.esc, True)
    stop.assert_not_called()
    listener.on_press(keyboard.Key.esc, False)
    stop.assert_called_once_with()
    listener.on_release(keyboard.Key.esc, True)
    assert watch._pressed == {"esc"}
    listener.on_release(keyboard.Key.esc, False)
    assert not watch._pressed
    listener._loop = None
    assert not watch.running
    watch.stop()
