"""Windows overlay: borderless, always-on-top tkinter layer over the
whole virtual screen (all monitors).

Uses -transparentcolor for pseudo-transparency. The GUI loop polls a
command queue; highlight boxes breathe for ~2.5s, ripples expand and
fade over ~0.5s, and the indicator cursor tracks the REAL system
cursor (polled via GetCursorPos) with a fading movement trail, so the
true mouse position is always visible. ``cursor(x, y)`` commands draw a
pulsing target ring at the intended destination, making intent vs.
reality obvious.
"""

from __future__ import annotations

import ctypes
import queue
import tkinter as tk

from .overlay import OVERLAY_TITLE, _QueueOverlay

_KEY = "#010101"  # near-black transparency key (invisible when working)
_ACCENT = "#10a37f"  # OpenAI brand green, used for highlight / ripple
_CURSOR = "#FFD400"  # vivid yellow: the real-cursor marker
_BANNER_BG = "#1f1f1f"  # ChatGPT-style dark pill


def _virtual_screen() -> tuple[int, int, int, int]:
    """(left, top, width, height) of the virtual screen in physical px.

    Importing pyautogui first sets process DPI awareness, so
    GetSystemMetrics returns physical (not virtualized) values.
    """
    import pyautogui  # noqa: F401

    u = ctypes.windll.user32
    return (u.GetSystemMetrics(76), u.GetSystemMetrics(77),
            u.GetSystemMetrics(78), u.GetSystemMetrics(79))


class WindowsOverlay(_QueueOverlay):
    def _run(self) -> None:
        import win32api

        vl, vt, screen_w, screen_h = _virtual_screen()
        root = tk.Tk()
        root.title(OVERLAY_TITLE)
        root.overrideredirect(True)
        root.configure(bg=_KEY)
        root.geometry(f"{screen_w}x{screen_h}+{vl}+{vt}")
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

        anim: dict = {"highlight": None, "ripples": [], "target": None,
                      "banner": None, "trail": []}

        def draw_highlight(bounds, label, bright: bool):
            x, y, w, h = bounds
            color = "#34d399" if bright else _ACCENT
            canvas.create_rectangle(x - 4, y - 4, x + w + 4, y + h + 4,
                                    outline=color, width=4, tags="anim")
            arm = 18
            for cx, cy, dx, dy in ((x - 4, y - 4, 1, 1), (x + w + 4, y - 4, -1, 1),
                                   (x - 4, y + h + 4, 1, -1), (x + w + 4, y + h + 4, -1, -1)):
                canvas.create_line(cx, cy, cx + dx * arm, cy, fill=color, width=6,
                                   tags="anim")
                canvas.create_line(cx, cy, cx, cy + dy * arm, fill=color, width=6,
                                   tags="anim")
            if label:
                tx, ty = x, max(y - 26, 14)
                tw = max(60, 9 * len(label) + 16)
                canvas.create_rectangle(tx - 8, ty - 16, tx + tw - 8, ty + 4,
                                        fill=_BANNER_BG, outline="", tags="anim")
                canvas.create_text(tx, ty - 6, text=label, fill="#ffffff",
                                   font=("Segoe UI", 12, "bold"), anchor="sw",
                                   tags="anim")

        def draw_real_cursor(x, y, now: int):
            # Fading movement trail: older points shrink and dim.
            anim["trail"].append((x, y, now))
            anim["trail"] = [p for p in anim["trail"] if now - p[2] < 450]
            for i, (px, py, pt) in enumerate(anim["trail"][:-1]):
                age = now - pt
                r = max(2, 9 - age // 60)
                color = _CURSOR if i % 2 == 0 else "#FF8C00"
                canvas.create_oval(px - r, py - r, px + r, py + r,
                                   fill=color, outline="", tags="anim")
            # Bright arrow + ring + crosshair ticks at the true position.
            pts = [x, y, x + 12, y + 45, x + 21, y + 33, x + 30, y + 50,
                   x + 36, y + 47, x + 26, y + 30, x + 42, y + 30]
            canvas.create_polygon(pts, fill=_CURSOR, outline="#000000",
                                  width=3, tags="anim")
            canvas.create_oval(x - 32, y - 32, x + 32, y + 32,
                               outline=_CURSOR, width=3, tags="anim")
            for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
                canvas.create_line(x + dx * 38, y + dy * 38,
                                   x + dx * 48, y + dy * 48,
                                   fill=_CURSOR, width=3, tags="anim")

        def draw_target(x, y, now: int):
            r = 26 + 6 * ((now // 200) % 2)
            canvas.create_oval(x - r, y - r, x + r, y + r,
                               outline="#FF6B00", width=4, tags="anim")
            canvas.create_line(x - r - 10, y, x - r + 4, y,
                               fill="#FF6B00", width=4, tags="anim")
            canvas.create_line(x + r - 4, y, x + r + 10, y,
                               fill="#FF6B00", width=4, tags="anim")
            canvas.create_line(x, y - r - 10, x, y - r + 4,
                               fill="#FF6B00", width=4, tags="anim")
            canvas.create_line(x, y + r - 4, x, y + r + 10,
                               fill="#FF6B00", width=4, tags="anim")

        def _pill(x0, y0, x1, y1, fill, tags="anim"):
            """Rounded capsule: rect + two end ellipses."""
            r = (y1 - y0) // 2
            canvas.create_rectangle(x0 + r, y0, x1 - r, y1, fill=fill,
                                    outline="", tags=tags)
            canvas.create_oval(x0, y0, x0 + 2 * r, y1, fill=fill,
                               outline="", tags=tags)
            canvas.create_oval(x1 - 2 * r, y0, x1, y1, fill=fill,
                               outline="", tags=tags)

        def draw_banner(text, top: int):
            # Rounded, softly glowing pill. Tk's -transparentcolor only
            # supports a single opaque key color, so true per-pixel alpha
            # is unavailable; a lighter halo layer fakes the glassy edge.
            pad, height = 26, 72
            width = max(420, 20 * len(text) + pad * 2 + 34)
            cx = screen_w // 2
            x0, x1 = cx - width // 2, cx + width // 2
            _pill(x0 - 6, top - 6, x1 + 6, top + height + 6, "#3a3a3a")
            _pill(x0, top, x1, top + height, "#262626")
            canvas.create_oval(x0 + 20, top + height // 2 - 9,
                               x0 + 38, top + height // 2 + 9,
                               fill=_ACCENT, outline="", tags="anim")
            canvas.create_text(cx + 14, top + height // 2, text=text, fill="#ffffff",
                               font=("Segoe UI", 22, "bold"), anchor="center",
                               tags="anim")

        def render(now: int) -> None:
            canvas.delete("anim")
            if anim["highlight"] and now <= anim["highlight"][2]:
                draw_highlight(anim["highlight"][0], anim["highlight"][1],
                               bright=(now // 300) % 2 == 0)
            else:
                anim["highlight"] = None
            anim["ripples"] = [r for r in anim["ripples"] if now - r[2] < 500]
            for x, y, start in anim["ripples"]:
                radius = 8 + 36 * (now - start) / 500
                canvas.create_oval(x - radius, y - radius, x + radius, y + radius,
                                   outline=_ACCENT, width=3, tags="anim")
            if anim["target"]:
                draw_target(anim["target"][0] - vl, anim["target"][1] - vt, now)
            try:
                mx, my = win32api.GetCursorPos()
            except Exception:
                mx = my = None
            if mx is not None:
                draw_real_cursor(mx - vl, my - vt, now)
            if anim["banner"]:
                text, start = anim["banner"]
                progress = min(1.0, (now - start) / 200)
                draw_banner(text, int(-72 + 84 * progress))

        def poll():
            try:
                while True:
                    cmd = self._queue.get_nowait()
                    if cmd[0] == "quit":
                        root.destroy()
                        return
                    if cmd[0] == "highlight":
                        anim["highlight"] = (cmd[1], cmd[2], _now() + 2500)
                    elif cmd[0] == "ripple":
                        anim["ripples"].append((cmd[1], cmd[2], _now()))
                    elif cmd[0] == "banner":
                        anim["banner"] = (cmd[1], _now())
                    elif cmd[0] == "cursor":
                        anim["target"] = (cmd[1], cmd[2])
            except queue.Empty:
                pass
            render(_now())
            root.after(50, poll)

        root.after(50, poll)
        root.mainloop()


def _now() -> int:
    import time

    return int(time.monotonic() * 1000)
