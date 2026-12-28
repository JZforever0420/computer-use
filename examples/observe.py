"""Read-only smoke test: dump the current accessibility tree + screenshot.

Usage:  python -m examples.observe [--screenshot]
No model needed; verifies the perception layer on this machine.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.backends import create_backend  # noqa: E402
from src.perception import render_tree  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--screenshot", action="store_true", help="also save a screenshot")
    args = parser.parse_args()

    backend = create_backend()
    elements = backend.snapshot()
    print(f"platform: {sys.platform} | elements: {len(elements)}")
    print(render_tree(elements))
    if args.screenshot:
        path = Path(".computer-use/observe.png")
        backend.screenshot(path)
        print(f"\nscreenshot: {path}")


if __name__ == "__main__":
    main()
