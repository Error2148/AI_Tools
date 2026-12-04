from __future__ import annotations

import os
import sys
from pathlib import Path


def tool_root() -> Path:
    """Directory holding SKILL.md, config/ and logs/.

    Both ``dist/can-tool/can-tool.exe`` and ``src/portable_can/*.py`` sit two levels below it,
    so calling the exe directly finds the same config as the launchers.
    """
    configured = os.environ.get("CAN_TOOL_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    frozen = getattr(sys, "frozen", False)
    start = Path(sys.executable if frozen else __file__).resolve().parent
    for candidate in (start, start.parent, start.parent.parent):
        if (candidate / "SKILL.md").is_file():
            return candidate
    return start if frozen else Path.cwd()


def package_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "portable_can"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent


def default_config_path() -> Path:
    configured = os.environ.get("CAN_TOOL_CONFIG")
    if configured:
        return Path(configured).expanduser().resolve()
    return tool_root() / "config" / "can.json"


def resolve_tool_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (tool_root() / path).resolve()


def resolve_user_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    return path.resolve() if path.is_absolute() else (Path.cwd() / path).resolve()
