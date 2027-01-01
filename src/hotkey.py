"""Global hotkey listener: one key stops the agent immediately.

Default: Esc (same convention as other agent tools). Runs in a daemon
thread via pynput's low-level keyboard hook; on trigger it calls the
callback (the agent sets its stop event, so the loop halts at the next
step boundary). The listener only exists while the agent process runs.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

_INJECTED_KEY = 0x10 | 0x02  # LLKHF_INJECTED and LLKHF_LOWER_IL_INJECTED
_INJECTED_MOUSE = 0x01 | 0x02  # LLMHF_INJECTED and LLMHF_LOWER_IL_INJECTED
_KEY_MESSAGES = (0x100, 0x101, 0x104, 0x105)  # key and system key down/up
_TAKEOVER_MOUSE = (0x201, 0x204, 0x207, 0x20A, 0x20E)


def parse_combo(spec: str) -> tuple[str, ...]:
    """Parse a hotkey spec like "esc" or "ctrl+shift+2" into a combo tuple."""
    return tuple(part.strip().lower() for part in spec.split("+") if part.strip())


def _mac_listener(base):
    class MacListener(base):
        def _run(self):
            # pynput 1.8.2 opens a Carbon keyboard layout on the listener
            # thread even though its key decoder only reads Quartz events.
            # Avoid the main-thread-only layout lookup in the MCP process.
            self._loop = None
            try:
                from pynput._util.darwin import ListenerMixin
                from Quartz import CGPreflightListenEventAccess

                if CGPreflightListenEventAccess():
                    ListenerMixin._run(self)
            finally:
                # Also wake wait() on a denied preflight or startup failure.
                self._mark_ready()

    return MacListener


class HotkeyStop:
    def __init__(self, *, combo: tuple[str, ...] = ("esc",), on_stop: Callable[[], None]) -> None:
        self._combo = {c.lower() for c in combo}
        self._on_stop = on_stop
        self._pressed: set[str] = set()
        self._listener = None
        self._mouse = None
        self._takeover = None
        self._pointer_input = None

    @property
    def running(self) -> bool:
        # On macOS pynput marks a missing event tap as ready, exits, and
        # leaves its running flag true. Only a live loop can receive Esc.
        listener = self._listener
        return bool(listener and listener.running and getattr(listener, "_loop", True) is not None)

    def start(self) -> None:
        from pynput import keyboard

        def on_press(key, injected=False):
            if injected and sys.platform == "darwin":
                return
            if self._takeover:
                self._takeover()
            name = self._key_name(key)
            if name in self._combo:
                self._pressed.add(name)
                if self._combo <= self._pressed:
                    self._on_stop()

        def on_release(key, injected=False):
            if injected and sys.platform == "darwin":
                return
            name = self._key_name(key)
            if name:
                self._pressed.discard(name)

        def physical_key(msg, data):
            if data.flags & _INJECTED_KEY:
                return False
            notify = self._pointer_input
            if notify is not None and msg in _KEY_MESSAGES:
                notify()
            return True

        options = {}
        listener = keyboard.Listener
        if sys.platform == "win32":
            options["win32_event_filter"] = physical_key
        elif sys.platform == "darwin":
            listener = _mac_listener(listener)
        self._listener = listener(on_press=on_press, on_release=on_release, **options)
        self._listener.start()
        self._listener.wait()
        if sys.platform == "darwin" and not self.running:
            self.stop()
            raise RuntimeError(
                "Stop hotkey unavailable. Check Input Monitoring and Accessibility for "
                "the host in System Settings > Privacy & Security, then restart it."
            )

    def watch_takeover(
        self, on_input: Callable[[], None], on_pointer_input: Callable[[], None] | None = None
    ) -> None:
        """Signal gesture cancellation and, separately, activity after a hover.

        The Windows hook passes no event contents to either callback. Handlers
        should only set a flag, so the low-level input hook returns promptly.
        """
        self._takeover = on_input
        if sys.platform != "win32":
            return
        self._pointer_input = on_pointer_input
        if self._mouse is not None:
            return
        from pynput import mouse

        def physical(msg, data):
            if data.flags & _INJECTED_MOUSE:
                return False
            # WM_MOUSEMOVE through WM_MOUSEHWHEEL, including X buttons.
            notify = self._pointer_input
            if notify is not None and 0x200 <= msg <= 0x20E:
                notify()
            cancel = self._takeover
            if cancel is not None and msg in _TAKEOVER_MOUSE:
                cancel()
            # Skip pynput's high-level conversion without suppressing OS input.
            return False

        self._mouse = mouse.Listener(win32_event_filter=physical)
        self._mouse.start()
        self._mouse.wait()

    def stop(self) -> None:
        self._takeover = None
        self._pointer_input = None
        if self._mouse:
            self._mouse.stop()
            self._mouse = None
        if self._listener:
            self._listener.stop()
            self._listener = None
        self._pressed.clear()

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
