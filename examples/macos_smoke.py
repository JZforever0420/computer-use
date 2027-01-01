"""Opt-in live macOS test. All inputs target a new, disposable AppKit window."""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = "你好 Mac 🙂"
REPLACEMENT = "汉字，Mac 🙂。完成"
INTERRUPT = "Focus check"
KEY_SAMPLE = "试，Mac 🥑!"


def fixture(title, state, measure):
    import AppKit as ui

    app = ui.NSApplication.sharedApplication()
    app.setActivationPolicy_(ui.NSApplicationActivationPolicyRegular)
    # A bare AppKit application has no Edit menu or Select All shortcut.
    menu = ui.NSMenu.alloc().init()
    menu.addItemWithTitle_action_keyEquivalent_("Test", None, "")
    item = menu.addItemWithTitle_action_keyEquivalent_("Edit", None, "")
    edit = ui.NSMenu.alloc().initWithTitle_("Edit")
    edit.addItemWithTitle_action_keyEquivalent_("Select All", "selectAll:", "a")
    item.setSubmenu_(edit)
    app.setMainMenu_(menu)
    window = ui.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((0, 0), (620, 360)), ui.NSWindowStyleMaskTitled | ui.NSWindowStyleMaskClosable,
        ui.NSBackingStoreBuffered, False,
    )
    window.setTitle_(title)
    window.center()
    area = window.contentView()

    def add(view, x, y, width, height):
        view.setFrame_(((x, y), (width, height)))
        area.addSubview_(view)
        return view

    heading = add(ui.NSTextField.labelWithString_("ORANGE RIVER"), 40, 264, 530, 62)
    heading.setFont_(ui.NSFont.boldSystemFontOfSize_(36))

    fields = []
    for y, name in ((204, "First entry"), (146, "Second entry")):
        field = add(ui.NSTextField.alloc().init(), 40, y, 536, 38)
        field.setPlaceholderString_(name)
        field.setAccessibilityLabel_(name)
        field.setFont_(ui.NSFont.systemFontOfSize_(20))
        fields.append(field)
    status = add(ui.NSTextField.labelWithString_("Ready"), 300, 60, 260, 44)
    status.setFont_(ui.NSFont.systemFontOfSize_(22))

    # A custom field with no AX selection setter exercises the real fallback.
    # Record only the expected synthetic sequence, never arbitrary keystrokes.
    keys = []

    class KeyboardField(ui.NSView):
        def acceptsFirstResponder(self):
            return True

        def isAccessibilityFocused(self):
            return window.firstResponder() == self

        def accessibilityValue(self):
            return self.value

        def keyDown_(self, event):
            if event.keyCode() == 48:
                window.makeFirstResponder_(fields[0])
                return
            value = self.value + str(event.characters() or "")
            if value != self.value and KEY_SAMPLE.startswith(value):
                self.value = value
                keys.append([round(1000 * time.monotonic()), len(value)])
                status.setStringValue_(value)
            else:
                self.unexpected = True

    if measure:
        keyboard = add(KeyboardField.alloc().init(), 300, 10, 260, 36)
        keyboard.value = ""
        keyboard.unexpected = False
        keyboard.setAccessibilityElement_(True)
        keyboard.setAccessibilityRole_("AXTextField")
        keyboard.setAccessibilityLabel_("Keyboard entry")

    class Receiver(ui.NSObject):
        def press_(self, sender):
            self.count += 1
            status.setStringValue_(f"Count {self.count}")
            if measure and self.count == 3:
                window.makeFirstResponder_(fields[1])

        def report_(self, timer):
            # Check the app's own values independently of the MCP result.
            front = bool(window.isKeyWindow() and app.isActive())
            first = str(fields[0].stringValue())
            second = str(fields[1].stringValue())
            editor = fields[1].currentEditor()
            selected = editor.selectedRange().length if editor is not None else 0
            now = round(1000 * time.monotonic())
            if measure and front and self.count == 3 and not self.interrupted and second.startswith("F"):
                # A controlled focus change *within* the fixture after the first edit.
                self.interrupted = bool(window.makeFirstResponder_(fields[0]))
            if measure and front and second and REPLACEMENT.startswith(second):
                if not self.edits or self.edits[-1][1] != len(second):
                    self.edits.append([now, len(second)])
            # Only retain relative coordinates inside this disposable window.
            if measure and front and second == REPLACEMENT and self.count == 0:
                point = window.mouseLocationOutsideOfEventStream()
                pos = [round(point.x), round(360 - point.y)]
                if 0 <= pos[0] < 620 and 0 <= pos[1] < 360:
                    if not self.points or self.points[-1][1:] != pos:
                        self.points.append([now, *pos])
            data = {
                "first": first == SAMPLE,
                "keyboard": measure and not keyboard.unexpected and keyboard.value == KEY_SAMPLE,
                "keys": list(keys),
                "second": second == REPLACEMENT,
                "selected_all": bool(second and selected == len(second.encode("utf-16-le")) // 2),
                "lengths": [len(first), len(second)],
                "focus": next((i for i, field in enumerate(fields)
                               if field.currentEditor() is not None), -1),
                "count": self.count,
                "initial": second == "Replace me",
                "front": front,
                "interrupted": self.interrupted,
                "prefix_only": bool(second and INTERRUPT.startswith(second) and second != INTERRUPT),
                "edits": list(self.edits),
                "points": list(self.points),
            }
            if data != self.last:
                temp = state.with_suffix(".tmp")
                temp.write_text(json.dumps(data))
                temp.replace(state)
                self.last = data

    receiver = Receiver.alloc().init()
    receiver.count, receiver.last = 0, None
    receiver.edits, receiver.points = [], []
    receiver.interrupted = False
    button = ui.NSButton.buttonWithTitle_target_action_("Count once", receiver, "press:")
    add(button, 32, 56, 220, 54)
    window.setAutorecalculatesKeyViewLoop_(False)
    fields[0].setNextKeyView_(fields[1])
    fields[1].setNextKeyView_(fields[0])
    window.setInitialFirstResponder_(keyboard if measure else fields[0])
    window.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    ui.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        1 / 120 if measure else 0.06, receiver, "report:", None, True
    )
    app.run()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def measurements(data, start):
    """Read only local fixture samples. Do not use the backend's intended schedule."""
    edits, points = data["edits"], data["points"][start:]
    keys = data["keys"]
    require([length for _, length in keys] == list(range(1, len(KEY_SAMPLE) + 1)),
            "Expected one key event per sample character")
    require(keys[-1][0] - keys[0][0] >= 280, "Keyboard input appeared too quickly")
    require(len(edits) >= 6 and edits[-1][1] == len(REPLACEMENT), "No progressive text")
    require(all(a[1] < b[1] for a, b in zip(edits, edits[1:])), "Non-prefix text change")
    require(edits[-1][0] - edits[0][0] >= 350, "Text appeared too quickly")
    require(len(points) >= 6, "Pointer jumped to the button without a visible trajectory")
    # The first sample includes the time spent verifying the previous landing.
    require(points[-1][0] - points[1][0] >= 120, "Pointer moved too quickly")
    require(abs(points[0][1] - 308) <= 2 and abs(points[0][2] - 195) <= 2,
            "Pointer started outside the second field center")
    require(abs(points[-1][1] - 142) <= 2 and abs(points[-1][2] - 277) <= 2,
            "Pointer missed button center")

    def relative(rows):
        return [[t - rows[0][0], *values] for t, *values in rows]

    return {
        "typing_ms_length": relative(edits),
        "pointer_ms_x_y": relative(points),
        "keyboard_ms_length": relative(keys),
    }


async def run(entry, *, measure=False):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from PIL import Image

    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory, "state.json")
        title = "Computer Use Test " + secrets.token_hex(6)
        child = subprocess.Popen(
            [sys.executable, "-m", "examples.macos_smoke", "--fixture", title, str(state),
             *(["--measure"] if measure else [])],
            cwd=ROOT,
        )
        try:
            async def expect(**checks):
                for _ in range(80):
                    if child.poll() is not None:
                        raise RuntimeError("Test window closed")
                    if state.exists():
                        values = json.loads(state.read_text())
                        if all(values[k] == v for k, v in checks.items()):
                            return
                    await asyncio.sleep(0.05)
                detail = ""
                if state.exists():
                    detail = (f" lengths={values['lengths']} keys={len(values['keys'])}"
                              f" selected_all={values['selected_all']}"
                              f" focus={values['focus']} front={values['front']}")
                raise RuntimeError(f"AppKit verification failed for {checks}{detail}")

            await expect(front=True)
            params = StdioServerParameters(**entry, cwd=directory)
            async with (
                asyncio.timeout(90),
                stdio_client(params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                tools = {t.name for t in (await session.list_tools()).tools}
                require(tools == {"act", "observe", "vision", "request_access", "switch_app"},
                        "Unexpected tools")
                status = (await session.call_tool("request_access", {})).structuredContent
                require(status and all(status.values()), f"Permissions missing for test host: {status}")

                async def call(tool, **arguments):
                    await expect(front=True)
                    result = await session.call_tool(tool, {"window": title, **arguments})
                    text = result.content[0].text
                    if result.isError or (tool == "act" and not text.startswith("executed:")):
                        raise RuntimeError(f"{tool} failed: {text[:250]}")
                    return text, result.content

                tree, _ = await call("observe", mode="tree", positions=True)
                for label in ("First entry", "Second entry", "Count once"):
                    require(label in tree, f"AX label missing: {label}")
                print("PASS foreground AX controls and field labels")
                info, blocks = await call("vision", max_side=480)
                with Image.open(io.BytesIO(base64.b64decode(blocks[1].data))) as img:
                    require(img.format == "PNG" and max(img.size) == 480, "Invalid window image")
                    img.verify()
                token = info.split()[0].split("=")[1]
                await call("vision", frame=token, region=[10, 20, 320, 90])
                print("PASS window PNG and frame zoom")
                ocr, _ = await call("observe", mode="ocr", query="ORANGE")
                require("ORANGE" in ocr.upper().replace(" ", ""), "Heading missing in OCR")
                print("PASS on-screen OCR")
                if measure:
                    feedback, _ = await call("act", kind="type", target="Keyboard entry", text=KEY_SAMPLE)
                    print("Keyboard feedback:", feedback)
                    await expect(keyboard=True)
                    require("Quartz" in feedback, "Keyboard fixture did not exercise Quartz")
                    await call("act", kind="key", keys=["tab"])
                    await expect(front=True, focus=0)
                    print("PASS Quartz input with Chinese, punctuation and emoji")
                await call("act", kind="set_value", target="First entry", text=SAMPLE)
                await expect(first=True, focus=0)
                print("PASS AX set_value including Chinese and emoji")
                await call("act", kind="key", keys=["tab"])
                await expect(front=True, focus=1)
                await call("act", kind="type", target="Second entry", text="Replace me")
                await expect(initial=True)
                await call("act", kind="key", keys=["cmd", "a"])
                await expect(initial=True, selected_all=True)
                result, _ = await call("act", kind="type", target="Second entry", text=REPLACEMENT)
                await expect(first=True, second=True)
                print("PASS Tab, focused type and Command+A replacement")
                if measure:
                    print("Input feedback:", result)
                    require("(AX," in result, "Second field did not use AX insertion")
                    # Establish a known start independent of the user's pointer.
                    await call("act", kind="move", target="Second entry")
                    start = len(json.loads(state.read_text())["points"]) - 1
                    require(start >= 0, "Missing pointer start")
                await call("act", kind="click", target="Count once")
                await expect(count=1)
                print("PASS AX button press")
                if measure:
                    measured = measurements(json.loads(state.read_text()), start)
                    print("PASS paced input and pointer motion")
                    print("SAMPLES", json.dumps(measured))
                await call("act", kind="move", target="Count once")
                await call("act", kind="click", target="Count once", gesture="double")
                await expect(count=3, first=True, second=True)
                print("PASS hover and two physical clicks with app-side count")
                blocked = await session.call_tool("act", {
                    "window": title + " wrong", "kind": "click", "target": "Count once",
                })
                require("NOT EXECUTED" in blocked.content[0].text, "Window mismatch was not blocked")
                await asyncio.sleep(0.2)
                await expect(count=3)
                print("PASS wrong-window guard prevented any extra click")
                if measure:
                    await call("observe", mode="tree", query="Second entry")
                    await call("act", kind="key", keys=["cmd", "a"])
                    await expect(front=True, count=3, first=True, second=True, selected_all=True)
                    partial = await session.call_tool("act", {
                        "kind": "type", "window": title, "target": "Second entry", "text": INTERRUPT,
                    })
                    reply = partial.content[0].text
                    require(not partial.isError and reply.startswith("UNVERIFIED:")
                            and "Do not replay" in reply, "Partial edit incorrectly classified")
                    await expect(interrupted=True, prefix_only=True, first=True, count=3)
                    print("PASS focus change stopped typing without writing into the other field")
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Perform input in the new test window")
    parser.add_argument("--mac-app", action="store_true", help="Use the dedicated macOS app")
    parser.add_argument("--measure", action="store_true", help="Check pacing with AppKit samples")
    parser.add_argument("--registered", action="store_true",
                        help="Require this checkout's exact app in the Claude-3p profile")
    parser.add_argument("--fixture", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("macOS only")
    if args.fixture:
        fixture(args.fixture[0], Path(args.fixture[1]), args.measure)
    elif args.live:
        from scripts.setup_claude import ENTRY

        entry = ENTRY
        if args.mac_app or args.registered:
            from scripts.build_macos_app import EXECUTABLE, build

            if args.registered:
                from scripts.setup_claude import default_config

                profile = json.loads(default_config().read_text(encoding="utf-8-sig"))
                registered = profile["mcpServers"]["computer"]
                require(EXECUTABLE.is_file() and registered == {
                    "command": str(EXECUTABLE), "args": []
                }, "This checkout is not the registered Claude application")
            entry = build()
            if args.registered:
                require(registered == entry, "Unexpected command")
                print("PASS exact registered Claude-3p computer command")
        asyncio.run(run(entry, measure=args.measure))
    else:
        parser.error("Use --live to opt into real keyboard and mouse input")
