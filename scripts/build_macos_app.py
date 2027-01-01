"""Build a single-purpose local app so privacy grants need not cover all of Python."""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

NAME = "Computer Use for Claude"
ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / ".computer-use" / f"{NAME}.app"
EXECUTABLE = APP / "Contents" / "MacOS" / NAME


def build() -> dict:
    if sys.platform != "darwin":
        raise RuntimeError("App bundles require macOS")
    python = ROOT / ".venv/bin/python"
    script = ROOT / "scripts/claude_mcp.py"
    library = Path(sysconfig.get_config_var("LIBDIR")) / sysconfig.get_config_var("LDLIBRARY")
    if not (python.is_file() and library.is_file() and Path(sys.prefix) == ROOT / ".venv"):
        raise RuntimeError("Run from this project's uv virtual environment with a shared Python.")
    APP.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if APP.is_symlink():
        raise ValueError("Refusing a linked app bundle")
    if not APP.exists():
        with tempfile.TemporaryDirectory(dir=APP.parent) as tmp:
            bundle = Path(tmp) / APP.name
            binary = bundle / EXECUTABLE.relative_to(APP)
            binary.parent.mkdir(parents=True)
            info = {
                "CFBundleIdentifier": "io.github.pacific36.computer-use",
                "CFBundleExecutable": NAME,
                "CFBundleName": NAME,
                "CFBundlePackageType": "APPL",
                "CFBundleVersion": "1",
                "CFBundleShortVersionString": "1.0",
                "LSUIElement": True,
                "NSAccessibilityUsageDescription": "Read and operate controls for desktop tasks.",
                "NSScreenCaptureUsageDescription": "Read foreground window images for desktop tasks.",
                "NSInputMonitoringUsageDescription": "Detect the stop shortcut during desktop tasks.",
            }
            (bundle / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
            subprocess.run([
                "/usr/bin/clang", "-O2", "-I", sysconfig.get_path("include"),
                "-DVENV_PYTHON=" + json.dumps(str(python), ensure_ascii=False),
                "-DMCP_SCRIPT=" + json.dumps(str(script), ensure_ascii=False),
                str(ROOT / "scripts/macos_main.c"), str(library),
                "-Wl,-rpath," + str(library.parent), "-o", str(binary),
            ], check=True)
            subprocess.run(["/usr/bin/codesign", "--sign", "-", str(bundle)], check=True)
            bundle.rename(APP)
    # Keep an existing app's signature on reinstall. Refuse to use altered contents.
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", str(APP)], check=True)
    print("macOS privacy settings target:", APP)
    return {"command": os.fspath(EXECUTABLE), "args": []}


if __name__ == "__main__":
    build()
