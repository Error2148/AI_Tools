#!/usr/bin/env bash
# Linux launcher: runs the tool from a private virtual environment beside this script.
# The first run needs Python 3.10+ with venv and network access for pip.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CAN_TOOL_HOME="$root"
venv="$root/.venv-linux"
python="$venv/bin/python"

if ! "$python" -c "import portable_can" 2>/dev/null; then
    python3 -c 'import sys; assert sys.version_info >= (3, 10), sys.version' ||
        { echo "Python 3.10 or newer is required." >&2; exit 1; }
    [ -x "$python" ] || python3 -m venv "$venv"
    "$python" -m pip install --disable-pip-version-check --quiet -e "$root" >&2
fi

exec "$python" -m portable_can "$@"
