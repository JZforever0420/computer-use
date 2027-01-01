"""Stable working directory and direct tools for the Claude Desktop client."""

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])
    os.environ["COMPUTER_USE_DIRECT_ONLY"] = "1"
    from src.mcp_server import main

    if sys.platform == "darwin":
        # TCC grants are host-specific. Keep a local diagnostic in the MCP
        # stderr log without inspecting any windows or requesting permissions.
        from src.backends.macos import MacOSBackend
        from src.macos_tools import permissions

        print("macOS permission preflight:", permissions(MacOSBackend()), file=sys.stderr)
    main()
