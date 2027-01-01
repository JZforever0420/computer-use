#!/bin/bash
# Run with bash install-macos.sh from a persistent checkout.
set -euo pipefail
if [[ "$(uname -s)" != Darwin ]]; then
    echo "This installer is for macOS." >&2
    exit 1
fi
cd "$(dirname "$0")"
root="$(pwd -P)"
if [[ -z "${DEVELOPER_DIR:-}" && -x /Library/Developer/CommandLineTools/usr/bin/clang ]]; then
    export DEVELOPER_DIR=/Library/Developer/CommandLineTools
fi
uv="$(command -v uv || true)"
if [[ -z "$uv" ]]; then
    tools="$root/.computer-use/uv-0.14.0"
    if [[ ! -x "$tools/bin/uv" ]]; then
        python3 -m pip install --disable-pip-version-check --only-binary=:all: \
            --target "$tools" 'uv==0.14.0'
    fi
    uv="$tools/bin/uv"
fi
export UV_PROJECT_ENVIRONMENT="$root/.venv"
"$uv" sync --locked --inexact --python "${UV_PYTHON:-3.13}"
"$root/.venv/bin/python" -I -X utf8 scripts/setup_claude.py "$@"
