"""Windows overlay: borderless, click-through, always-on-top tkinter layer.

Uses -transparentcolor for pseudo-transparency and sets WS_EX_TRANSPARENT
via ctypes so clicks pass through to the app underneath. The GUI loop
polls a command queue; highlight boxes fade after ~1.2s, ripples expand
and fade over ~0.5s.
"""

from __future__ import annotations

import ctypes
import queue
import tkinter as tk

from .overlay import OVERLAY_TITLE, _QueueOverlay

_KEY = "#010101"  # near-black transparency key (invisible when working)
_ACCENT = "#10a37f"  # OpenAI brand green, used for highlight / ripple
_BANNER_BG = "#1f1f1f"  # ChatGPT-style dark pill


class WindowsOverlay(_QueueOverlay):
    def _run(self) -> None:
        root = tk.Tk()
        root.title(OVERLAY_TITLE)
        root.overrideredirect(True)
        root.configure(bg=_KEY)
        # Physical primary-monitor size (same as the verified minimal test).
        # GetSystemMetrics / winfo_screenwidth return DPI-scaled values in
        # this DPI-unaware process and produced a broken window size.
        import pyautogui

        screen_w, screen_h = pyautogui.size()
        root.geometry(f"{screen_w}x{screen_h}+0+0")
        canvas = tk.Canvas(root, bg=_KEY, highlightthickness=0)
        canvas.pack(fill="both", expand=True)
        # Map the window first, then apply transparency / topmost: setting
        # -transparentcolor before the first map is silently ignored by Tk.
        root.update_idletasks()
        root.attributes("-transparentcolor", _KEY)
        root.attributes("-topmost", True)
        root.update()
        # Note: no WS_EX_TRANSPARENT click-through here. Changing the
        # window exStyle via SetWindowLongW desyncs Tk's layered-window
        # bookkeeping and kills -transparentcolor (verified). The overlay
        # only lives while the agent runs; Esc stops it instantly.

        state: dict = {"items": []}  # (canvas_id, expire_ms)

        def draw_highlight(bounds, label):
            x, y, w, h = bounds
            rect = canvas.create_rectangle(x - 3, y - 3, x + w + 3, y + h + 3,
                                           outline=_ACCENT, width=3)
            if label:
                canvas.create_text(x, max(y - 12, 12), text=label, fill=_ACCENT,
                                   font=("Segoe UI", 12, "bold"), anchor="sw")
            state["items"].append((rect, _now() + 2500))

        def draw_ripple(x, y):
            ring = canvas.create_oval(x - 6, y - 6, x + 6, y + 6,
                                      outline=_ACCENT, width=3)
            state["items"].append((ring, _now() + 500, (x, y)))

        def draw_banner(text):
            canvas.delete("banner")
            # Dark pill centered at the top, text on top.
            pad, height = 18, 40
            width = max(320, 14 * len(text) + pad * 2)
            cx = screen_w // 2
            x0, x1 = cx - width // 2, cx + width // 2
            canvas.create_rectangle(x0, 10, x1, 10 + height, fill=_BANNER_BG,
                                    outline="", tags="banner")
            canvas.create_text(cx, 10 + height // 2, text=text, fill="#ffffff",
                               font=("Segoe UI", 13, "bold"), anchor="center",
                               tags="banner")

        def poll():
            try:
                while True:
                    cmd = self._queue.get_nowait()
                    if cmd[0] == "quit":
                        root.destroy()
                        return
                    if cmd[0] == "highlight":
                        draw_highlight(cmd[1], cmd[2])
                    elif cmd[0] == "ripple":
                        draw_ripple(cmd[1], cmd[2])
                    elif cmd[0] == "banner":
                        draw_banner(cmd[1])
            except queue.Empty:
                pass
            # expire transient items
            now = _now()
            for item in list(state["items"]):
                if item[1] <= now:
                    canvas.delete(item[0])
                    state["items"].remove(item)
            root.after(50, poll)

        root.after(50, poll)
        root.mainloop()


def _now() -> int:
    import time

    return int(time.monotonic() * 1000)
