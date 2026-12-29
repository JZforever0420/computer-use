"""Verify the installed MCP over stdio, then merge it into Claude's 3p profile."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER_NAME = "computer"
ENTRY = {
    "command": sys.executable,
    "args": ["-I", "-X", "utf8", str(Path(__file__).with_name("claude_mcp.py").resolve())],
}


async def check_stdio(entry):
    params = StdioServerParameters(**entry, cwd=tempfile.gettempdir())
    async with (
        asyncio.timeout(45),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        from src.skill import INSTRUCTIONS

        hello = await session.initialize()
        if not INSTRUCTIONS or hello.instructions != INSTRUCTIONS:
            raise RuntimeError("MCP did not advertise the installed Skill")
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        expected = {"observe", "act"}
        if sys.platform == "win32":
            expected.update(
                {
                    "browse",
                    "excel",
                    "switch_app",
                    "submit_once",
                    "vision",
                    "gesture",
                    "windows",
                    "drag_file",
                    "save_as",
                }
            )
        if set(tools) != expected:
            raise RuntimeError(f"Unexpected MCP tool list: {list(tools)}")
        fields = tools["act"].inputSchema["properties"]
        if not {"kind", "target", "check"} <= fields.keys():
            raise RuntimeError("Unexpected action schema")
        result = await session.call_tool("observe", {"mode": "tree", "limit": 1})
        if result.isError:
            raise RuntimeError("MCP observe failed")
        result = await session.call_tool("act", {"kind": "wait", "seconds": 0.1})
        if result.isError or not result.content[0].text.startswith("executed: wait"):
            raise RuntimeError("MCP wait failed. Check the stop file and the input permissions.")
    print("Verified Skill, stdio handshake, observe and act(wait).")


def register(path: Path, entry: dict) -> Path | None:
    original = path.read_bytes() if path.is_file() else None
    config = json.loads(original.decode("utf-8-sig")) if original is not None else {}
    servers = config.setdefault("mcpServers", {})
    # Only migrate an exact registration for this checkout, never remove
    # another implementation that happens to use the old name.
    migrate = [
        name
        for name in ("local_desktop", "computer-use", "computer use")
        if servers.get(name) == entry
    ]
    if servers.get(SERVER_NAME) == entry and not migrate:
        print("Already registered.")
        return None
    for name in migrate:
        del servers[name]
    if SERVER_NAME in servers and servers[SERVER_NAME] != entry:
        raise ValueError(f"An unrelated {SERVER_NAME} entry already exists. No changes made.")
    servers[SERVER_NAME] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if original is not None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = path.with_name(f"{path.name}.{stamp}.bak")
        shutil.copy2(path, backup)
        if backup.read_bytes() != original:
            raise RuntimeError("Backup verification failed or config changed. Retry installation.")
        print("Backup:", backup)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        tmp.write((json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    try:
        if (path.read_bytes() if path.exists() else None) != original:
            raise RuntimeError("Claude settings changed during setup. Retry installation.")
        temp.replace(path)
        if json.loads(path.read_bytes()) != config:
            raise RuntimeError("Unable to verify saved settings")
    finally:
        temp.unlink(missing_ok=True)
    print("Registered:", path)
    return backup


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-register", action="store_true")
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    # The fallback model is part of the wheel. Fail before touching Claude
    # if the installed native libraries or weights are incomplete.
    from PIL import Image, ImageDraw

    from src.visual import OcrLocator

    sample = Image.new("RGB", (320, 80), "white")
    ImageDraw.Draw(sample).text((16, 16), "Computer Use", fill="black", font_size=28)
    rapid = OcrLocator(engine="rapidocr")
    if not rapid.read(sample):
        raise RuntimeError("Installed RapidOCR model failed the local test")
    print("Verified bundled RapidOCR. Default:", type(OcrLocator()._get_engine()).__name__)
    asyncio.run(check_stdio(ENTRY))
    if not args.no_register:
        path = (
            args.config
            or Path(os.environ["LOCALAPPDATA"]) / "Claude-3p" / "claude_desktop_config.json"
        )
        register(path, ENTRY)


if __name__ == "__main__":
    main()
