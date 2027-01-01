"""Non-activating AppKit sprites. Cocoa runs on a child process's main thread."""

from __future__ import annotations

import io
import math
import multiprocessing
import queue
import time

from .overlay import OVERLAY_TITLE, _QueueOverlay
from .overlay_art import FADE, Layer, Scene

# The host has no end-of-turn callback. A slow vision turn may take minutes.
# Explicit release, Esc or parent exit still clears the indicator immediately.
ACTIVITY_TIMEOUT = 300.0


class MacOSOverlay(_QueueOverlay):
    def worker_pid(self):
        return self._thread.pid if self._thread and self._thread.is_alive() else None

    def activity(self, label: str, *, busy: bool = False) -> None:
        """Keep showing long actions. Only start the timeout between MCP calls."""
        deadline = math.inf if busy else time.monotonic() + ACTIVITY_TIMEOUT
        self._queue.put(("activity", f"正在使用电脑  ·  {label}", deadline))

    def finish(self) -> None:
        self.dismiss()

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        context = multiprocessing.get_context("spawn")
        self._queue = context.Queue()
        self._thread = context.Process(target=_main, args=(self._queue, self.hotkey), daemon=True)
        self._thread.start()

    def _run(self):
        _main(self._queue, self.hotkey)


class _MacScene(Scene):
    """Soft glow centered on the real pointer for the entire task, with transient click feedback."""

    prominent_edges = True

    def __init__(self, hotkey="Esc"):
        super().__init__(hotkey)
        self._deadline = None
        self._gesture_until = 0.0

    def update(self, cmd, now, mouse):
        if not self.active(now):
            self._deadline = None
        if cmd[0] == "activity":
            # Use the sender's deadline so worker startup or a delayed queue
            # cannot extend the indicator beyond the stop key's lifetime.
            if cmd[2] <= now:
                return
            self._deadline = cmd[2]
            cmd = ("banner", cmd[1])
        elif cmd[0] == "dismiss":
            self._deadline = None
            if not cmd[1]:
                self._gesture_until = 0.0
                self.focus = None
                self.ripples.clear()
        super().update(cmd, now, mouse)
        if self._deadline is not None:
            # An action-specific banner must not cancel the expiry timer.
            self.until = min(self.until, self._deadline)
        if cmd[0] in ("cursor", "ripple"):
            # The real system pointer already moves along a paced trajectory.
            self.target = self.origin = None
            self._gesture_until = now + 1.2

    def layers(self, now, monitor, scale, mouse):
        for layer in super().layers(now, monitor, scale, mouse):
            if layer.name != "halo":
                yield layer
            elif (self._deadline is not None and now < self._deadline) or now < self._gesture_until:
                pulse = 0.86 + 0.14 * math.cos((now - self.started) * math.pi)
                opacity = layer.opacity if now < self._gesture_until else round(layer.opacity * pulse)
                yield Layer("halo", layer.left, layer.top, layer.image, opacity)

    def interval(self, now):
        if not self.active(now):
            return 0.05
        if now < self._gesture_until or now < self.started + 0.26 or now >= self.until - FADE:
            return 1 / 60
        return 1 / 30  # Match the spinner while waiting for the next action.


def _main(commands, hotkey):
    import AppKit as cocoa
    import objc
    from Foundation import NSData, NSDate, NSRunLoop

    app = cocoa.NSApplication.sharedApplication()
    app.setActivationPolicy_(cocoa.NSApplicationActivationPolicyAccessory)
    app.finishLaunching()
    parent = multiprocessing.parent_process()
    scene = _MacScene(hotkey)
    windows = {}

    def paint(layer, height):
        rect = cocoa.NSMakeRect(
            layer.left, height - layer.top - layer.image.height, *layer.image.size
        )
        if layer.name not in windows:
            window = cocoa.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
                rect, cocoa.NSWindowStyleMaskBorderless, cocoa.NSBackingStoreBuffered, False
            )
            window.setTitle_(OVERLAY_TITLE)
            window.setReleasedWhenClosed_(False)
            window.setIgnoresMouseEvents_(True)
            window.setOpaque_(False)
            window.setHasShadow_(False)
            window.setBackgroundColor_(cocoa.NSColor.clearColor())
            window.setLevel_(cocoa.NSStatusWindowLevel)
            window.setCollectionBehavior_(cocoa.NSWindowCollectionBehaviorCanJoinAllSpaces)
            view = cocoa.NSImageView.alloc().initWithFrame_(window.contentView().bounds())
            window.setContentView_(view)
            windows[layer.name] = window, view, None, rect, None
        window, view, previous, old_rect, opacity = windows[layer.name]
        if previous is not layer.image:
            buf = io.BytesIO()
            layer.image.save(buf, format="PNG", compress_level=1)
            data = buf.getvalue()
            view.setImage_(
                cocoa.NSImage.alloc().initWithData_(NSData.dataWithBytes_length_(data, len(data)))
            )
        if rect != old_rect:
            window.setFrame_display_(rect, True)
        if layer.opacity != opacity:
            window.setAlphaValue_(layer.opacity / 255)
        windows[layer.name] = window, view, layer.image, rect, layer.opacity
        if previous is None:
            window.orderFrontRegardless()

    try:
        while parent is None or parent.is_alive():
            with objc.autorelease_pool():
                now = time.monotonic()
                screens = cocoa.NSScreen.screens()
                height = screens[0].frame().size.height
                p = cocoa.NSEvent.mouseLocation()
                mouse = round(p.x), round(height - p.y)
                try:
                    while True:
                        cmd = commands.get_nowait()
                        if cmd[0] == "quit":
                            return
                        scene.update(cmd, now, mouse)
                except queue.Empty:
                    pass
                except (EOFError, OSError):
                    return
                x, y = scene.target or mouse
                screen = next(
                    (s for s in screens if cocoa.NSMouseInRect((x, height - y), s.frame(), False)),
                    screens[0],
                )
                f = screen.frame()
                # A centered status at y=6 is partly behind the camera housing.
                safe = screen.safeAreaInsets().top if hasattr(screen, "safeAreaInsets") else 0
                vf = screen.visibleFrame()
                menu = (f.origin.y + f.size.height) - (vf.origin.y + vf.size.height)
                scene.banner_inset = round(max(0, safe, menu))
                left = round(f.origin.x)
                top = round(height - f.origin.y - f.size.height)
                rect = left, top, left + round(f.size.width), top + round(f.size.height)
                visible = set()
                for layer in scene.layers(now, rect, 1.0, mouse):
                    paint(layer, height)
                    visible.add(layer.name)
                for name in windows.keys() - visible:
                    windows.pop(name)[0].close()
                NSRunLoop.currentRunLoop().runUntilDate_(
                    NSDate.dateWithTimeIntervalSinceNow_(scene.interval(now))
                )
    finally:
        for window, *_ in windows.values():
            window.close()
