"""Global hotkey listener: one key stops the agent immediately.

Default: Esc (same convention as other agent tools). Runs in a daemon
thread via pynput's low-level keyboard hook; on trigger it calls the
callback (the agent sets its stop event, so the loop halts at the next
step boundary). The listener only exists while the agent process runs.
"""

from __future__ import annotations

import threading
from collections.abc import Callable


def parse_combo(spec: str) -> tuple[str, ...]:
    """Parse a hotkey spec like "esc" or "ctrl+shift+2" into a combo tuple."""
    return tuple(part.strip().lower() for part in spec.split("+") if part.strip())


class HotkeyStop:
    def __init__(self, *, combo: tuple[str, ...] = ("esc",),
                 on_stop: Callable[[], None]) -> None:
        self._combo = {c.lower() for c in combo}
        self._on_stop = on_stop
        self._pressed: set[str] = set()
        self._listener = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        from pynput import keyboard

        def on_press(key):
            name = self._key_name(key)
            if name:
                self._pressed.add(name)
                if self._combo <= self._pressed:
                    self._on_stop()

        def on_release(key):
            name = self._key_name(key)
            if name:
                self._pressed.discard(name)

        self._listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        self._thread = threading.Thread(target=self._listener.start, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._listener:
            self._listener.stop()

    @staticmethod
    def _key_name(key) -> str | None:
        from pynput import keyboard

        if key in (keyboard.Key.ctrl_l, keyboard.Key.ctrl_r):
            return "ctrl"
        if key in (keyboard.Key.shift_l, keyboard.Key.shift_r):
            return "shift"
        if key in (keyboard.Key.alt_l, keyboard.Key.alt_r):
            return "alt"
        if key == keyboard.Key.esc:
            return "esc"
        if hasattr(key, "char") and key.char:
            return key.char.lower()
        return None
