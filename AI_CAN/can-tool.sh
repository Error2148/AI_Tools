#!/usr/bin/env bash
# Linux launcher: runs the tool from a private virtual environment beside this script.
# The first run needs Python 3.10+ with venv and network access for pip.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CAN_TOOL_HOME="$root"
venv="$root/.venv-linux"
python="$venv/bin/python"

if ! "$python" -c "import portable_can" 2>/dev/null; then
    command -v python3 >/dev/null ||
        { echo "python3 is required; on Debian/Ubuntu: sudo apt install python3 python3-venv" >&2; exit 1; }
    python3 -c 'import sys; assert sys.version_info >= (3, 10), sys.version' ||
        { echo "Python 3.10 or newer is required." >&2; exit 1; }
    if [ ! -x "$python" ] || ! "$python" -m pip --version >/dev/null 2>&1; then
        rm -rf "$venv"
        python3 -m venv "$venv" || {
            rm -rf "$venv"
            echo "Creating the Python environment failed; on Debian/Ubuntu: sudo apt install python3-venv" >&2
            exit 1
        }
    fi
    "$python" -m pip install --disable-pip-version-check --quiet -e "$root" >&2
fi

exec "$python" -m portable_can "$@"
