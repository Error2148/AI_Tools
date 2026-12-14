#!/usr/bin/env bash
# Launcher for Linux, macOS, and Git Bash. uv installs Python and OpenCV on the first run.
set -euo pipefail
exec uv run --quiet --script "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cam_tool.py" "$@"
