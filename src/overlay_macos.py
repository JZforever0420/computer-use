"""macOS overlay: borderless NSWindow, mouse-transparent, all spaces.

Not yet verified on hardware. Draws the same highlight / ripple / banner
indicators as the Windows overlay via a simple NSView subclass.
"""

from __future__ import annotations

import threading
import time

from .overlay import OVERLAY_TITLE, _QueueOverlay


class MacOSOverlay(_QueueOverlay):
    def _run(self) -> None:
        from AppKit import (  # macOS-only; import lazily
            NSApplication,
            NSApplicationActivationPolicyAccessory,
            NSBackingStoreBuffered,
            NSColor,
            NSFont,
            NSMakeRect,
            NSStatusWindowLevel,
            NSWindow,
            NSWindowCollectionBehaviorCanJoinAllSpaces,
            NSWindowStyleMaskBorderless,
        )
        from Foundation import NSRunLoop, NSDate

        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

        window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 2560, 1440), NSWindowStyleMaskBorderless,
            NSBackingStoreBuffered, False,
        )
        window.setTitle_(OVERLAY_TITLE)
        window.setLevel_(NSStatusWindowLevel)
        window.setIgnoresMouseEvents_(True)
        window.setCollectionBehavior_(NSWindowCollectionBehaviorCanJoinAllSpaces)
        window.setOpaque_(False)
        window.setBackgroundColor_(NSColor.clearColor())
        window.orderFrontRegardless()

        view = _DrawView.alloc().initWithFrame_(window.contentView().frame())
        window.setContentView_(view)
        window.makeKeyAndOrderFront_(None)

        while True:
            try:
                cmd = self._queue.get(timeout=0.05)
            except Exception:
                NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))
                continue
            if cmd[0] == "quit":
                window.orderOut_(None)
                break
            if cmd[0] == "highlight":
                view.draw_highlight(cmd[1], cmd[2])
            elif cmd[0] == "ripple":
                view.draw_ripple(cmd[1], cmd[2])
            elif cmd[0] == "banner":
                view.draw_banner(cmd[1])
            elif cmd[0] == "cursor":
                view.draw_cursor(cmd[1], cmd[2])
            view.setNeedsDisplay_(True)
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.05))


class _DrawView:
    """Minimal NSView drawing highlight boxes, ripples and a banner."""

    def alloc(self):
        from AppKit import NSView
        return NSView.alloc()

    def initWithFrame_(self, frame):
        from AppKit import NSView
        self = NSView.initWithFrame_(self, frame)
        self._items = []  # (kind, payload, expire)
        self._cursor = None
        return self

    def draw_highlight(self, bounds, label=""):
        self._items.append(("highlight", (bounds, label), time.monotonic() + 1.2))

    def draw_ripple(self, x, y):
        self._items.append(("ripple", (x, y), time.monotonic() + 0.5))

    def draw_banner(self, text):
        self._items.append(("banner", text, time.monotonic() + 3.0))

    def draw_cursor(self, x, y):
        self._cursor = (x, y)  # persistent; drawn on every drawRect_

    def drawRect_(self, rect):
        from AppKit import NSColor, NSFont
        now = time.monotonic()
        self._items = [i for i in self._items if i[2] > now]
        for kind, payload, _ in self._items:
            if kind == "highlight":
                (x, y, w, h), label = payload
                NSColor.yellowColor().set()
                # NS coordinates are bottom-up; flip y against view height.
                fy = self.frame().size.height - y - h
                NSBezierPath.strokeRect_(((x - 3, fy - 3), (w + 6, h + 6)))
            elif kind == "ripple":
                x, y = payload
                fy = self.frame().size.height - y
                NSColor.greenColor().set()
                NSBezierPath.strokeRect_(((x - 8, fy - 8), (16, 16)))
            elif kind == "banner":
                NSColor.whiteColor().set()
                NSFont.systemFontOfSize_(14).set()
                NSBezierPath.fillRect_(((0, self.frame().size.height - 52),
                                        (self.frame().size.width, 52)))
                NSColor.blackColor().set()
                NSBezierPath.fillRect_(((0, self.frame().size.height - 52),
                                        (self.frame().size.width, 52)))
        if getattr(self, "_cursor", None):
            x, y = self._cursor
            fy = self.frame().size.height - y
            NSColor.systemGreenColor().set()
            NSBezierPath.strokeRect_(((x - 16, fy - 16), (32, 32)))
