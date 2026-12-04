from __future__ import annotations

import pytest

from portable_can.errors import ToolError
from portable_can.frames import build_message, parse_can_id, parse_hex_data, parse_id_list


def test_parse_hex_data_accepts_common_ai_formats() -> None:
    expected = b"\x01\xa2\xff"
    assert parse_hex_data("01 A2 FF") == expected
    assert parse_hex_data("0x01,0xA2,0xFF") == expected
    assert parse_hex_data("01A2FF") == expected


def test_parse_ids_and_lists() -> None:
    assert parse_can_id("0x123") == 0x123
    assert parse_id_list(["0x123,0x456", "0x7FF"]) == {0x123, 0x456, 0x7FF}


def test_classic_payload_limit_is_enforced() -> None:
    with pytest.raises(ToolError, match="cannot exceed 8 bytes"):
        build_message(0x123, bytes(range(9)))


def test_extended_id_is_inferred() -> None:
    message = build_message(0x18DA00F1, b"\x02\x10\x01")
    assert message.is_extended_id


def test_remote_frame_rejects_data() -> None:
    with pytest.raises(ToolError, match="cannot contain data"):
        build_message(0x123, b"\x01", remote=True)


def test_fd_payload_length_matches_wire_length() -> None:
    with pytest.raises(ToolError, match="pad it to 12 bytes"):
        build_message(0x123, bytes(9), fd=True)
    frame = build_message(0x123, bytes(12), fd=True)
    assert frame.is_fd and frame.dlc == len(frame.data) == 12
