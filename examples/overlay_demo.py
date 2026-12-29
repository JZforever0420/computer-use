"""Overlay + hotkey smoke test (read-only, no actions are executed).

Shows a highlight box around a foreground element and a banner, then
waits: press Esc to stop via the global hotkey, or wait 15s.

Usage:  python -m examples.overlay_demo
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.backends import create_backend  # noqa: E402
from src.hotkey import HotkeyStop  # noqa: E402
from src.overlay import create_overlay  # noqa: E402


def main() -> None:
    stop_event = threading.Event()
    overlay = create_overlay()
    overlay.start()
    print("overlay started; press Esc to stop (or wait 15s)")

    hotkey = HotkeyStop(on_stop=stop_event.set)
    hotkey.start()

    backend = create_backend()
    elements = backend.snapshot()
    # Pick a visible element on the primary monitor (the overlay only
    # covers it); skip full-screen roots and other monitors.
    import pyautogui

    sw, sh = pyautogui.size()
    target = next(
        (el for el in elements
         if 0 <= el.bounds[0] < sw and 0 <= el.bounds[1] < sh
         and 0 < el.bounds[2] < sw and 0 < el.bounds[3] < sh),
        elements[0] if elements else None,
    )
    if target:
        overlay.cursor(target.bounds[0] + target.bounds[2] // 2,
                       target.bounds[1] + target.bounds[3] // 2)
        overlay.highlight(target.bounds, target.name or target.role)
        overlay.banner(f"computer-use demo: {len(elements)} elements | Esc to stop")
        print(f"highlighting {target.id} {target.role} {target.name!r} @ {target.bounds}")
    else:
        overlay.banner("computer-use demo: no elements | Esc to stop")

    deadline = time.monotonic() + 15
    while not stop_event.is_set() and time.monotonic() < deadline:
        stop_event.wait(timeout=0.2)
    print("stopped via hotkey" if stop_event.is_set() else "timeout (15s)")
    hotkey.stop()
    overlay.stop()


if __name__ == "__main__":
    main()
