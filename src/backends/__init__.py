"""Backend factory: pick the platform backend by sys.platform."""

from __future__ import annotations

import sys


def create_backend():
    if sys.platform == "win32":
        from .windows import WindowsBackend

        return WindowsBackend()
    if sys.platform == "darwin":
        from .macos import MacOSBackend

        return MacOSBackend()
    raise RuntimeError(f"unsupported platform: {sys.platform}")
