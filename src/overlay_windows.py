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
            # Thick frame + corner brackets: readable at a glance.
            canvas.create_rectangle(x - 4, y - 4, x + w + 4, y + h + 4,
                                    outline=_ACCENT, width=4, tags="highlight")
            arm = 18
            for cx, cy, dx, dy in ((x - 4, y - 4, 1, 1), (x + w + 4, y - 4, -1, 1),
                                   (x - 4, y + h + 4, 1, -1), (x + w + 4, y + h + 4, -1, -1)):
                canvas.create_line(cx, cy, cx + dx * arm, cy, fill=_ACCENT, width=6,
                                   tags="highlight")
                canvas.create_line(cx, cy, cx, cy + dy * arm, fill=_ACCENT, width=6,
                                   tags="highlight")
            if label:
                tx, ty = x, max(y - 26, 14)
                tw = max(60, 9 * len(label) + 16)
                canvas.create_rectangle(tx - 8, ty - 16, tx + tw - 8, ty + 4,
                                        fill=_BANNER_BG, outline="", tags="highlight")
                canvas.create_text(tx, ty - 6, text=label, fill="#ffffff",
                                   font=("Segoe UI", 12, "bold"), anchor="sw",
                                   tags="highlight")
            state["items"].append(("highlight", _now() + 2500))

        def draw_ripple(x, y):
            ring = canvas.create_oval(x - 10, y - 10, x + 10, y + 10,
                                      outline=_ACCENT, width=4)
            state["items"].append((ring, _now() + 500, (x, y)))

        def draw_cursor(x, y):
            canvas.delete("cursor")
            # Large arrow + ring: unmistakable that the agent is driving.
            pts = [x, y, x + 8, y + 30, x + 14, y + 22, x + 20, y + 34,
                   x + 24, y + 32, x + 18, y + 20, x + 28, y + 20]
            canvas.create_polygon(pts, fill="#ffffff", outline=_ACCENT,
                                  width=3, tags="cursor")
            canvas.create_oval(x - 22, y - 22, x + 22, y + 22,
                               outline=_ACCENT, width=3, tags="cursor")

        def draw_banner(text):
            canvas.delete("banner")
            # Dark pill centered at the top, with a status dot.
            pad, height = 22, 56
            width = max(360, 15 * len(text) + pad * 2 + 30)
            cx = screen_w // 2
            x0, x1 = cx - width // 2, cx + width // 2
            canvas.create_rectangle(x0, 12, x1, 12 + height, fill=_BANNER_BG,
                                    outline="", tags="banner")
            canvas.create_oval(x0 + 16, 12 + height // 2 - 7,
                               x0 + 30, 12 + height // 2 + 7,
                               fill=_ACCENT, outline="", tags="banner")
            canvas.create_text(cx + 12, 12 + height // 2, text=text, fill="#ffffff",
                               font=("Segoe UI", 16, "bold"), anchor="center",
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
                    elif cmd[0] == "cursor":
                        draw_cursor(cmd[1], cmd[2])
            except queue.Empty:
                pass
            # expire transient items (highlight is tag-based, ripples by id)
            now = _now()
            for item in list(state["items"]):
                if item[1] <= now:
                    if item[0] == "highlight":
                        canvas.delete("highlight")
                    else:
                        canvas.delete(item[0])
                    state["items"].remove(item)
            root.after(50, poll)

        root.after(50, poll)
        root.mainloop()


def _now() -> int:
    import time

    return int(time.monotonic() * 1000)
