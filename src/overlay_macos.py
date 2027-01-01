"""Non-activating AppKit sprites. Cocoa runs on a child process's main thread."""

from __future__ import annotations

import io
import multiprocessing
import queue
import time

from .overlay import OVERLAY_TITLE, _QueueOverlay
from .overlay_art import Scene


class MacOSOverlay(_QueueOverlay):
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        context = multiprocessing.get_context("spawn")
        self._queue = context.Queue()
        self._thread = context.Process(target=_main, args=(self._queue, self.hotkey), daemon=True)
        self._thread.start()

    def _run(self):
        _main(self._queue, self.hotkey)


def _main(commands, hotkey):
    import AppKit as cocoa
    import objc
    from Foundation import NSData, NSDate, NSRunLoop

    app = cocoa.NSApplication.sharedApplication()
    app.setActivationPolicy_(cocoa.NSApplicationActivationPolicyAccessory)
    app.finishLaunching()
    scene = Scene(hotkey)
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
            windows[layer.name] = window, view, None
        window, view, previous = windows[layer.name]
        if previous is not layer.image:
            buf = io.BytesIO()
            layer.image.save(buf, format="PNG", compress_level=1)
            data = buf.getvalue()
            view.setImage_(
                cocoa.NSImage.alloc().initWithData_(NSData.dataWithBytes_length_(data, len(data)))
            )
            windows[layer.name] = window, view, layer.image
        window.setFrame_display_(rect, True)
        window.setAlphaValue_(layer.opacity / 255)
        if not previous:
            window.orderFrontRegardless()

    try:
        while True:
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
                        if cmd[0] == "cursor":
                            # Follow the real system pointer as it moves. A second
                            # animated cursor would reach the target before it.
                            scene.target = None
                except queue.Empty:
                    pass
                x, y = scene.target or mouse
                screen = next(
                    (s for s in screens if cocoa.NSMouseInRect((x, height - y), s.frame(), False)),
                    screens[0],
                )
                f = screen.frame()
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
                    NSDate.dateWithTimeIntervalSinceNow_(1 / 60 if visible else 0.05)
                )
    finally:
        for window, _, _ in windows.values():
            window.close()
