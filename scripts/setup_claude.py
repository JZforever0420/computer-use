"""Verify the installed MCP over stdio, then merge it into Claude's 3p profile."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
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
_VISUAL_WINDOWS_SKILL = "18c32b40428722bf7d134d182648dce44a0dc84360c5bc7808b2032a38ea113b"  # f9cdb20
_FRAME_WINDOWS_SKILL = "a3d75bd9689aa30fb30b376add3009cc1d66efb752f89cd7a57ffb434784d4be"  # 1a4218e
_PREVIOUS_WINDOWS_SKILL = "64094033afe1983f98b6ac576a5481869aac3973d368a526bcf691e7368b00c3"
# Exact unmodified Mac skill shipped before switch_app (release 6201192).
_PREVIOUS_MAC_SKILL = "3bacbc1aee3022012f3294819cb4198e1631e4b8fea4af16075b78b22f378967"
_SWITCH_MAC_SKILL = "5b5a8986709fa94558453233acb9d70f2c4aa677e1c39d9131f7e642c58db8f2"  # 312d2d3
_RECOVERY_MAC_SKILL = "4782eba74df9a238d4326a6b3f0dd1d12a213b7c1f282bdc83f59dddfe3d5a7e"  # 108a679
_MODEL_MAC_SKILL = "633f58c64ed9e277bd30bfa07151dbe13ea4f28653aac85f9ac88e2a5d3d172d"  # 9cbb022
_CROSS_MAC_SKILL = "b6578eab56a3d57700daaa16bedeb39f8a68eed18ac90dec976757e5368db2de"  # c5f3502
_VISUAL_MAC_SKILL = "1f110362c5fd751be23410d70299791fe0229f495919f508d14df4fbcd8f6a39"  # 00d845b
_FOCUS_MAC_SKILL = "be0a61d76b67bfb27fbe31cc64bb38fa320961e0c046a39b815a82d1533dbc7d"  # ad01f91
ENTRY = {
    "command": sys.executable,
    "args": ["-I", "-X", "utf8", str(Path(__file__).with_name("claude_mcp.py").resolve())],
}


async def check_stdio(entry):
    params = StdioServerParameters(**entry, cwd=tempfile.gettempdir())
    async with (
        asyncio.timeout(90 if sys.platform == "darwin" else 45),
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        from src.skill import INSTRUCTIONS

        hello = await session.initialize()
        if not INSTRUCTIONS or hello.instructions != INSTRUCTIONS:
            raise RuntimeError("MCP did not advertise the installed Skill")
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
        expected = {"observe", "act"}
        if sys.platform == "darwin":
            expected.update({"request_access", "vision", "switch_app"})
        if sys.platform == "win32":
            expected.update(
                {
                    "browse",
                    "excel",
                    "slides",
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
        if sys.platform == "darwin":
            launch = tools["switch_app"].inputSchema["properties"].get("launch", {})
            if launch.get("type") != "boolean" or launch.get("default") is not False:
                raise RuntimeError("Missing explicit macOS launch option")
            status = await session.call_tool("request_access", {})
            keys = {"accessibility", "screen_recording", "input_monitoring"}
            if status.isError or not keys <= (status.structuredContent or {}).keys():
                raise RuntimeError("MCP permission preflight failed")
            print("Installer host permissions (Claude may differ):", status.structuredContent)
            # Claude may have access even when the installer does not. Never
            # require granting a terminal access just to register the server.
            if status.structuredContent["accessibility"]:
                await check_tree(session)
        else:
            await check_tree(session)
        result = await session.call_tool("act", {"kind": "wait", "seconds": 0.1})
        if result.isError or not result.content[0].text.startswith("executed: wait"):
            raise RuntimeError("MCP wait failed. Check the stop file and the input permissions.")
    print("Verified Skill, stdio handshake, tool list and act(wait).")


async def check_tree(session):
    result = await session.call_tool("observe", {"mode": "tree", "limit": 1})
    if result.isError or not result.content[0].text.startswith("tree "):
        raise RuntimeError("MCP observe failed")
    print("Verified read-only control tree.")


def default_config() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ["LOCALAPPDATA"])
    else:
        raise RuntimeError("Use --config to specify the Claude profile path.")
    return base / "Claude-3p" / "claude_desktop_config.json"


def skill_target() -> Path:
    return Path.home() / ".claude" / "skills" / "computer-use" / "SKILL.md"


def install_skill(path: Path, source: Path, *, check_only: bool = False):
    """Install a personal skill only when requested. Never replace an unrelated file."""
    body = source.read_bytes()
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError(f"Refusing to replace a linked skill: {path}")
    if path.exists():
        old = path.read_bytes()
        if old == body:
            return
        upgrade_windows = (
            sys.platform == "win32"
            and source.name == "SKILL.md"
            and hashlib.sha256(old.replace(b"\r\n", b"\n")).hexdigest() in {
                _PREVIOUS_WINDOWS_SKILL, _FRAME_WINDOWS_SKILL, _VISUAL_WINDOWS_SKILL,
            }
        )
        if not upgrade_windows and (
            sys.platform != "darwin" or source.name != "macos.md"
            or hashlib.sha256(old).hexdigest() not in {
                _PREVIOUS_MAC_SKILL, _SWITCH_MAC_SKILL, _RECOVERY_MAC_SKILL, _MODEL_MAC_SKILL,
                _CROSS_MAC_SKILL, _VISUAL_MAC_SKILL, _FOCUS_MAC_SKILL,
            }
        ):
            raise ValueError(f"A different computer-use Skill exists at {path}. No changes made.")
        if not check_only:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as fh:
                tmp = Path(fh.name)
                fh.write(body)
            try:
                if path.is_symlink() or path.read_bytes() != old:
                    raise RuntimeError("Skill changed during upgrade. No changes made.")
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
            print("Updated project Windows Skill:" if upgrade_windows else "Updated project Mac Skill:", path)
        return
    if not check_only:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as fh:
            fh.write(body)
        print("Installed personal Skill:", path)


def register(path: Path, entry: dict, *, previous: dict | None = None) -> Path | None:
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
    if (
        SERVER_NAME in servers and servers[SERVER_NAME] != entry
        and (previous is None or servers[SERVER_NAME] != previous)
    ):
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
    parser.add_argument("--mac-app", action="store_true",
                        help="Run in a dedicated macOS app with its own privacy permissions.")
    parser.add_argument("--install-skill", action="store_true",
                        help="Also install computer-use for local Claude Code sessions.")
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
    entry = ENTRY
    if args.mac_app:
        from scripts.build_macos_app import build

        entry = build()
    asyncio.run(check_stdio(entry))
    if not args.no_register:
        from src.skill import SKILL_PATH

        path = args.config or default_config()
        if sys.platform == "darwin" and args.config is None and not path.is_file():
            raise FileNotFoundError(f"Open Claude in third-party mode first, then quit: {path}")
        if args.install_skill:
            install_skill(skill_target(), SKILL_PATH, check_only=True)
        register(path, entry, previous=ENTRY if args.mac_app else None)
        if args.install_skill:
            install_skill(skill_target(), SKILL_PATH)


if __name__ == "__main__":
    main()
