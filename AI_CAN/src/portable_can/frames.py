from __future__ import annotations

import re
import time
from collections.abc import Iterable
from typing import Any

from .errors import ToolError

FULL_MASK = 0x1FFFFFFF
FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)
_SEPARATORS = re.compile(r"[\s,:;]+")
_HEX = re.compile(r"[0-9a-fA-F]+")


def parse_integer(value: str | int) -> int:
    if isinstance(value, int):
        return value
    try:
        return int(value.strip(), 0)
    except ValueError as exc:
        raise ToolError("invalid_integer", f"Invalid integer value: {value}", exit_code=2) from exc


def parse_can_id(value: str | int) -> int:
    arbitration_id = parse_integer(value)
    if not 0 <= arbitration_id <= FULL_MASK:
        raise ToolError("invalid_can_id", "CAN ID must be between 0 and 0x1FFFFFFF.", exit_code=2)
    return arbitration_id


def parse_mask(value: str | int) -> int:
    mask = parse_integer(value)
    if not 0 <= mask <= FULL_MASK:
        raise ToolError("invalid_mask", "ID mask must be between 0 and 0x1FFFFFFF.", exit_code=2)
    return mask


def _tokens(value: str) -> list[str]:
    tokens = []
    for token in _SEPARATORS.split(value.strip()):
        if token:
            tokens.append(token[2:] if token[:2].lower() == "0x" else token)
    return tokens


def parse_hex_data(value: str | bytes | bytearray | None) -> bytes:
    if value is None or value == "":
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)

    cleaned = _tokens(value)
    for token in cleaned:
        if not _HEX.fullmatch(token):
            raise ToolError("invalid_data", f"Invalid hexadecimal data token: {token}", exit_code=2)
    compact = "".join(cleaned)
    if len(compact) % 2:
        raise ToolError(
            "invalid_data", "Hexadecimal data must contain complete bytes.", exit_code=2
        )
    return bytes.fromhex(compact)


def parse_data_pattern(value: str) -> tuple[int | None, ...]:
    """Parse hex bytes where ``??`` or ``XX`` matches any byte, e.g. ``"06 50 ?? 00"``."""
    pattern: list[int | None] = []
    for token in _tokens(value):
        if len(token) % 2:
            raise ToolError(
                "invalid_data", f"Data pattern token '{token}' must contain whole bytes.", exit_code=2
            )
        for index in range(0, len(token), 2):
            piece = token[index : index + 2]
            if piece in ("??", "xx", "XX"):
                pattern.append(None)
            elif _HEX.fullmatch(piece):
                pattern.append(int(piece, 16))
            else:
                raise ToolError(
                    "invalid_data",
                    f"Invalid data pattern byte '{piece}'; use hex or ?? as a wildcard.",
                    exit_code=2,
                )
    return tuple(pattern)


def match_data(data: bytes | bytearray, pattern: tuple[int | None, ...]) -> bool:
    """True when ``data`` starts with ``pattern`` (``None`` entries match any byte)."""
    if len(data) < len(pattern):
        return False
    return all(expected is None or expected == actual for expected, actual in zip(pattern, data))


def parse_id_list(values: Iterable[str | int] | str | int | None) -> set[int]:
    if values is None:
        return set()
    if isinstance(values, (str, int)):
        values = [values]
    result: set[int] = set()
    for value in values:
        if isinstance(value, int):
            result.add(parse_can_id(value))
            continue
        for part in value.split(","):
            if part.strip():
                result.add(parse_can_id(part.strip()))
    return result


def build_message(
    arbitration_id: int,
    data: bytes,
    *,
    extended: bool | None = None,
    remote: bool = False,
    fd: bool = False,
    bitrate_switch: bool = False,
    dlc: int | None = None,
):
    """Build a validated outgoing frame (``is_rx`` is False)."""
    import can

    is_extended = arbitration_id > 0x7FF if extended is None else extended
    if not is_extended and arbitration_id > 0x7FF:
        raise ToolError(
            "invalid_standard_id",
            "A standard CAN ID cannot exceed 0x7FF. Use --extended.",
            exit_code=2,
        )
    if remote and data:
        raise ToolError("invalid_remote_frame", "Remote frames cannot contain data.", exit_code=2)
    if remote and fd:
        raise ToolError(
            "invalid_remote_frame",
            "CAN-FD does not support remote frames; add --classic.",
            exit_code=2,
        )
    if not fd and len(data) > 8:
        raise ToolError(
            "invalid_data_length", "Classic CAN payloads cannot exceed 8 bytes.", exit_code=2
        )
    if fd and len(data) > 64:
        raise ToolError(
            "invalid_data_length", "CAN-FD payloads cannot exceed 64 bytes.", exit_code=2
        )
    if fd and len(data) not in FD_LENGTHS:
        padded = next(length for length in FD_LENGTHS if length >= len(data))
        raise ToolError(
            "invalid_data_length",
            f"A CAN-FD payload of {len(data)} bytes is not a valid FD length; pad it to "
            f"{padded} bytes (valid: 0-8, 12, 16, 20, 24, 32, 48, 64).",
            exit_code=2,
        )

    frame_dlc = len(data) if dlc is None else dlc
    if not 0 <= frame_dlc <= (64 if fd else 8):
        raise ToolError("invalid_dlc", "DLC is outside the valid range.", exit_code=2)
    if not remote and frame_dlc != len(data):
        raise ToolError(
            "invalid_dlc", "For data frames, DLC must equal the payload length.", exit_code=2
        )

    try:
        return can.Message(
            arbitration_id=arbitration_id,
            data=data,
            dlc=frame_dlc,
            is_extended_id=is_extended,
            is_remote_frame=remote,
            is_fd=fd,
            bitrate_switch=bitrate_switch,
            is_rx=False,
            check=True,
        )
    except ValueError as exc:
        raise ToolError("invalid_frame", str(exc), exit_code=2) from exc


def outgoing_message(
    can_id: str | int,
    data: str | bytes = "",
    *,
    bus_fd: bool,
    extended: bool | None = None,
    classic: bool = False,
    brs: bool = False,
    remote: bool = False,
    dlc: int | None = None,
):
    """Build a frame for a bus whose FD mode is ``bus_fd``; ``classic`` forces CAN 2.0 on FD."""
    return build_message(
        parse_can_id(can_id),
        parse_hex_data(data),
        extended=extended,
        remote=remote,
        fd=bus_fd and not classic,
        bitrate_switch=brs,
        dlc=dlc,
    )


def format_can_id(arbitration_id: int, extended: bool) -> str:
    return f"0x{arbitration_id:08X}" if extended else f"0x{arbitration_id:03X}"


def data_text(data: bytes | bytearray) -> str:
    return data.hex(" ").upper()


def frame_record(
    message,
    t: float,
    *,
    decoded: dict[str, Any] | None = None,
    decode_error: str | None = None,
) -> dict[str, Any]:
    """Compact frame object: flags appear only when true; ``t`` is seconds since session start."""
    record: dict[str, Any] = {
        "t": round(t, 6),
        "id": format_can_id(message.arbitration_id, message.is_extended_id),
        "dlc": int(message.dlc),
        "data": data_text(message.data),
    }
    if message.is_extended_id:
        record["ext"] = True
    if message.is_fd:
        record["fd"] = True
    if message.bitrate_switch:
        record["brs"] = True
    if message.error_state_indicator:
        record["esi"] = True
    if message.is_remote_frame:
        record["rtr"] = True
    if message.is_error_frame:
        record["err"] = True
    if not message.is_rx:
        record["tx"] = True
    if decoded is not None:
        record.update(decoded)
    if decode_error:
        record["decode_error"] = decode_error
    return record


def message_to_dict(
    message,
    *,
    t: float | None = None,
    decoded: dict[str, Any] | None = None,
    decode_error: str | None = None,
) -> dict[str, Any]:
    """Verbose frame object with every field (``monitor --verbose``)."""
    payload: dict[str, Any] = {"event": "frame"}
    if t is not None:
        payload["t"] = round(t, 6)
    payload.update(
        {
            "timestamp": round(float(message.timestamp), 6),
            "id": int(message.arbitration_id),
            "id_hex": format_can_id(message.arbitration_id, message.is_extended_id),
            "extended": bool(message.is_extended_id),
            "remote": bool(message.is_remote_frame),
            "error": bool(message.is_error_frame),
            "fd": bool(message.is_fd),
            "bitrate_switch": bool(message.bitrate_switch),
            "direction": "rx" if message.is_rx else "tx",
            "channel": message.channel,
            "dlc": int(message.dlc),
            "data_hex": bytes(message.data).hex().upper(),
            "data": data_text(message.data),
        }
    )
    if decoded is not None:
        payload["decoded"] = decoded
    if decode_error:
        payload["decode_error"] = decode_error
    return payload


class FrameClock:
    """Maps frame timestamps onto seconds since ``start`` (host wall clock).

    Frames stamped by this tool (``is_rx`` False) use host time. Received frames keep their
    device-timestamp spacing, aligned to the host clock at the first received frame, so any
    backend timestamp epoch works.
    """

    def __init__(self, start: float | None = None) -> None:
        self.start = time.time() if start is None else start
        self._offset: float | None = None

    def now(self) -> float:
        return time.time() - self.start

    def relative(self, message) -> float:
        if not message.is_rx:
            return message.timestamp - self.start
        if self._offset is None:
            self._offset = message.timestamp - time.time()
        return message.timestamp - self._offset - self.start
