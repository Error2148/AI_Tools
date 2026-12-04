from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

from .errors import ToolError
from .paths import default_config_path

DEFAULT_CONFIG: dict[str, Any] = {
    "connection": {
        "interface": "hhs",
        "channel": None,
        "bitrate": 500_000,
        "data_bitrate": 2_000_000,
        "fd": False,
        "receive_own_messages": False,
        "termination": False,
    },
    "lin": {"channel": None, "bitrate": 19_200},
    "paths": {"log_dir": "logs"},
    "defaults": {
        "monitor_duration": 5.0,
        "stats_duration": 5.0,
        "request_timeout": 1.0,
    },
}


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def config_path(value: str | None = None) -> Path:
    return Path(value).expanduser().resolve() if value else default_config_path()


def load_config(value: str | None = None) -> tuple[dict[str, Any], Path]:
    path = config_path(value)
    if not path.exists():
        return copy.deepcopy(DEFAULT_CONFIG), path
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ToolError("config_invalid", f"Unable to read config: {exc}", exit_code=2) from exc
    if not isinstance(loaded, dict):
        raise ToolError("config_invalid", "The config root must be a JSON object.", exit_code=2)
    return _merge(DEFAULT_CONFIG, loaded), path


def save_config(config: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _env_bool(name: str) -> bool | None:
    value = os.environ.get(name)
    if value is None:
        return None
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ToolError("environment_invalid", f"{name} must be true or false.", exit_code=2)


def _env_int(name: str) -> int | None:
    value = os.environ.get(name)
    if value is None or value == "":
        return None
    try:
        return int(value, 0)
    except ValueError as exc:
        raise ToolError("environment_invalid", f"{name} must be an integer.", exit_code=2) from exc


def effective_connection(config: dict[str, Any], args: Any) -> dict[str, Any]:
    stored = config.get("connection", {})

    def choose(cli_name: str, env_name: str, config_name: str, default: Any = None) -> Any:
        cli_value = getattr(args, cli_name, None)
        if cli_value is not None:
            return cli_value
        env_value = os.environ.get(env_name)
        if env_value not in {None, ""}:
            return env_value
        return stored.get(config_name, default)

    bitrate = getattr(args, "bitrate", None)
    if bitrate is None:
        bitrate = _env_int("CAN_BITRATE")
    if bitrate is None:
        bitrate = stored.get("bitrate")

    data_bitrate = getattr(args, "data_bitrate", None)
    if data_bitrate is None:
        data_bitrate = _env_int("CAN_DATA_BITRATE")
    if data_bitrate is None:
        data_bitrate = stored.get("data_bitrate")

    fd = getattr(args, "fd", None)
    if fd is None:
        fd = _env_bool("CAN_FD")
    if fd is None:
        fd = bool(stored.get("fd", False))

    termination = getattr(args, "termination", None)
    if termination is None:
        termination = bool(stored.get("termination", False))

    channel = choose("channel", "CAN_CHANNEL", "channel")
    if isinstance(channel, str) and channel.lower() == "auto":
        channel = None

    return {
        "interface": str(choose("interface", "CAN_INTERFACE", "interface", "hhs")),
        "channel": channel,
        "bitrate": bitrate,
        "data_bitrate": data_bitrate,
        "fd": bool(fd),
        "termination": termination,
        "receive_own_messages": bool(stored.get("receive_own_messages", False)),
        "dll_path": getattr(args, "dll", None) or os.environ.get("HHS_CAN_DLL"),
    }


def effective_lin_connection(config: dict[str, Any], args: Any) -> dict[str, Any]:
    """LIN always uses the HHS library; CLI values override the ``lin`` config section."""
    stored = config.get("lin", {})
    channel = getattr(args, "channel", None)
    if channel is None:
        channel = stored.get("channel")
    bitrate = getattr(args, "bitrate", None)
    if bitrate is None:
        bitrate = stored.get("bitrate", 19_200)
    return {
        "interface": "hhs",
        "channel": channel,
        "bitrate": bitrate,
        "dll_path": getattr(args, "dll", None) or os.environ.get("HHS_CAN_DLL"),
    }
