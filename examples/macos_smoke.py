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
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = "你好 Mac 🙂"
REPLACEMENT = "汉字 Ω 27"


def fixture(title, state):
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
    fields[0].setNextKeyView_(fields[1])
    status = add(ui.NSTextField.labelWithString_("Ready"), 300, 60, 260, 44)
    status.setFont_(ui.NSFont.systemFontOfSize_(22))

    class Receiver(ui.NSObject):
        def press_(self, sender):
            self.count += 1
            status.setStringValue_(f"Count {self.count}")

        def report_(self, timer):
            # Check the app's own values independently of the MCP result.
            data = {
                "first": fields[0].stringValue() == SAMPLE,
                "second": fields[1].stringValue() == REPLACEMENT,
                "count": self.count,
                "initial": fields[1].stringValue() == "Replace me",
                "front": bool(window.isKeyWindow() and app.isActive()),
            }
            if data != self.last:
                temp = state.with_suffix(".tmp")
                temp.write_text(json.dumps(data))
                temp.replace(state)
                self.last = data

    receiver = Receiver.alloc().init()
    receiver.count, receiver.last = 0, None
    button = ui.NSButton.buttonWithTitle_target_action_("Count once", receiver, "press:")
    add(button, 32, 56, 220, 54)
    window.setInitialFirstResponder_(fields[0])
    window.makeKeyAndOrderFront_(None)
    app.activateIgnoringOtherApps_(True)
    ui.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
        0.06, receiver, "report:", None, True
    )
    app.run()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


async def run(entry):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from PIL import Image

    with tempfile.TemporaryDirectory() as directory:
        state = Path(directory, "state.json")
        title = "Computer Use Test " + secrets.token_hex(6)
        child = subprocess.Popen(
            [sys.executable, "-m", "examples.macos_smoke", "--fixture", title, str(state)],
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
                raise RuntimeError(f"AppKit verification failed for {checks}")

            await expect(front=True)
            params = StdioServerParameters(**entry, cwd=directory)
            async with (
                asyncio.timeout(90),
                stdio_client(params) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                tools = {t.name for t in (await session.list_tools()).tools}
                require(tools == {"act", "observe", "vision", "request_access"}, "Unexpected tools")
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
                await call("act", kind="set_value", target="First entry", text=SAMPLE)
                await expect(first=True)
                print("PASS AX set_value including Chinese and emoji")
                await call("act", kind="key", keys=["tab"])
                await call("act", kind="type", target="Second entry", text="Replace me")
                await expect(initial=True)
                await call("act", kind="key", keys=["cmd", "a"])
                await call("act", kind="type", target="Second entry", text=REPLACEMENT)
                await expect(first=True, second=True)
                print("PASS Tab, focused type and Command+A replacement")
                await call("act", kind="click", target="Count once")
                await expect(count=1)
                print("PASS AX button press")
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
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Perform input in the new test window")
    parser.add_argument("--mac-app", action="store_true", help="Use the dedicated macOS app")
    parser.add_argument("--fixture", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("macOS only")
    if args.fixture:
        fixture(args.fixture[0], Path(args.fixture[1]))
    elif args.live:
        from scripts.setup_claude import ENTRY

        if args.mac_app:
            from scripts.build_macos_app import build

            asyncio.run(run(build()))
        else:
            asyncio.run(run(ENTRY))
    else:
        parser.error("Use --live to opt into real keyboard and mouse input")
