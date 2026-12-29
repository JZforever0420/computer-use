"""Stable working directory and direct tools for the Claude Desktop client."""

import os
from pathlib import Path

if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])
    os.environ["COMPUTER_USE_DIRECT_ONLY"] = "1"
    from src.mcp_server import main

    main()
