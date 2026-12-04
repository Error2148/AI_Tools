from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import Any

from .errors import ToolError
from .paths import resolve_user_path


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bytes):
        return value.hex().upper()
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    return str(value)


def load_database(value: str | Path):
    import cantools

    path = resolve_user_path(value)
    if not path.exists():
        raise ToolError("dbc_not_found", f"Database file does not exist: {path}", exit_code=2)
    try:
        return cantools.database.load_file(str(path)), path
    except Exception as exc:
        raise ToolError("dbc_load_failed", f"Unable to load database: {exc}", exit_code=2) from exc


def decode_message(database, message) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(decoded, error)``; frames without a DBC definition yield ``(None, None)``."""
    try:
        definition = database.get_message_by_frame_id(message.arbitration_id)
    except KeyError:
        return None, None
    try:
        values = definition.decode(bytes(message.data), decode_choices=True)
    except Exception as exc:
        return None, f"{definition.name}: {exc}"
    return {
        "message": definition.name,
        "signals": _json_value(values),
    }, None


def decode_raw(database, arbitration_id: int, data: bytes) -> dict[str, Any]:
    try:
        definition = database.get_message_by_frame_id(arbitration_id)
    except KeyError as exc:
        raise ToolError(
            "dbc_message_not_found",
            f"No DBC definition for frame 0x{arbitration_id:X}.",
        ) from exc
    try:
        values = definition.decode(data, decode_choices=True)
    except Exception as exc:
        raise ToolError("dbc_decode_failed", f"Unable to decode {definition.name}: {exc}") from exc
    return {"message": definition.name, "signals": _json_value(values)}


def list_messages(database, signal_filter: str | None = None) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    needle = signal_filter.lower() if signal_filter else None
    for message in database.messages:
        signals = []
        for signal in message.signals:
            if needle and needle not in signal.name.lower():
                continue
            signals.append(
                {
                    "name": signal.name,
                    "start_bit": signal.start,
                    "length": signal.length,
                    "byte_order": signal.byte_order,
                    "is_signed": signal.is_signed,
                    "unit": signal.unit or "",
                    "minimum": _json_value(signal.minimum),
                    "maximum": _json_value(signal.maximum),
                    "choices": _json_value(signal.choices or {}),
                }
            )
        if needle and not signals:
            continue
        messages.append(
            {
                "name": message.name,
                "id": message.frame_id,
                "id_hex": f"0x{message.frame_id:X}",
                "extended": bool(message.is_extended_frame),
                "length": message.length,
                "signals": signals,
            }
        )
    return messages


def decode_log(
    database,
    log_path: str | Path,
    *,
    signal_filter: str | None = None,
    limit: int = 1000,
) -> dict[str, Any]:
    import can

    path = resolve_user_path(log_path)
    if not path.exists():
        raise ToolError("log_not_found", f"Log file does not exist: {path}", exit_code=2)

    frames: list[dict[str, Any]] = []
    skipped = 0
    needle = signal_filter.lower() if signal_filter else None
    try:
        reader = can.LogReader(str(path))
        for message in reader:
            decoded, error = decode_message(database, message)
            if error or decoded is None:
                skipped += 1
                continue
            if needle:
                filtered = {
                    key: value for key, value in decoded["signals"].items() if needle in key.lower()
                }
                if not filtered:
                    continue
                decoded["signals"] = filtered
            frames.append(
                {
                    "timestamp": round(float(message.timestamp), 6),
                    "id": message.arbitration_id,
                    "id_hex": f"0x{message.arbitration_id:X}",
                    **decoded,
                }
            )
            if len(frames) >= limit:
                break
    except Exception as exc:
        raise ToolError("log_decode_failed", f"Unable to decode log: {exc}") from exc

    return {
        "file": str(path),
        "decoded_count": len(frames),
        "skipped_count": skipped,
        "limit": limit,
        "frames": frames,
    }
