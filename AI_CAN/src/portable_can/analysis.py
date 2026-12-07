from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from .frames import data_text, format_can_id


def estimated_frame_bits(message, bitrate: int, data_bitrate: int | None) -> float:
    """Frame length in nominal bit times, with a 20 percent stuffing allowance.

    A BRS frame sends ESI through CRC at the data bitrate, so those bits take
    bitrate / data_bitrate nominal bit times each.
    """
    identifier_bits = 29 if message.is_extended_id else 11
    if not message.is_fd:
        return (1 + identifier_bits + 6 + (message.dlc * 8) + 15 + 2 + 7 + 3) * 1.2
    crc_bits = 21 if message.dlc > 16 else 17
    # SOF, ID, RRS/IDE/FDF/res/BRS, then CRC delimiter, ACK, ACK delimiter, EOF, IFS.
    nominal_bits = 1 + identifier_bits + 5 + 3 + 7 + 3
    # ESI, DLC, data, stuff count, CRC, and the fixed stuff bits over stuff count + CRC.
    data_bits = 1 + 4 + (message.dlc * 8) + 4 + crc_bits + (4 + crc_bits + 3) // 4
    if message.bitrate_switch and data_bitrate:
        data_bits = data_bits * bitrate / data_bitrate
    return (nominal_bits + data_bits) * 1.2


@dataclass
class FrameStats:
    bitrate: int
    data_bitrate: int | None = None
    counts: dict[tuple[int, bool], int] = field(default_factory=lambda: defaultdict(int))
    byte_counts: dict[tuple[int, bool], int] = field(default_factory=lambda: defaultdict(int))
    changes: dict[tuple[int, bool], int] = field(default_factory=lambda: defaultdict(int))
    last_data: dict[tuple[int, bool], bytes] = field(default_factory=dict)
    total_frames: int = 0
    total_bits: float = 0.0
    error_frames: int = 0

    def add(self, message) -> None:
        key = (message.arbitration_id, bool(message.is_extended_id))
        data = bytes(message.data)
        self.total_frames += 1
        self.total_bits += estimated_frame_bits(message, self.bitrate, self.data_bitrate)
        if message.is_error_frame:
            self.error_frames += 1
        self.counts[key] += 1
        self.byte_counts[key] += len(data)
        if key in self.last_data and self.last_data[key] != data:
            self.changes[key] += 1
        self.last_data[key] = data

    def summary(
        self,
        duration: float,
        *,
        top: int = 20,
        watched: set[int] | None = None,
    ) -> dict[str, Any]:
        duration = max(duration, 0.000001)
        ordered = sorted(self.counts, key=lambda key: self.counts[key], reverse=True)

        def entry(key: tuple[int, bool]) -> dict[str, Any]:
            arbitration_id, extended = key
            return {
                "id": arbitration_id,
                "id_hex": format_can_id(arbitration_id, extended),
                "extended": extended,
                "count": self.counts[key],
                "rate_hz": round(self.counts[key] / duration, 3),
                "total_bytes": self.byte_counts[key],
                "data_changes": self.changes[key],
                "last_data": data_text(self.last_data[key]),
            }

        load = self.total_bits / (duration * self.bitrate) * 100 if self.bitrate else 0.0
        details: dict[str, Any] = {
            "duration_sec": round(duration, 3),
            "total_frames": self.total_frames,
            "error_frames": self.error_frames,
            "unique_ids": len(self.counts),
            "bus_load_percent": round(load, 3),
            "bus_load_note": (
                "Estimate using nominal bitrate, data bitrate for BRS data phases, "
                "and a 20 percent stuffing allowance."
            ),
            "ids": [entry(key) for key in ordered[:top]],
        }
        if watched:
            watched_entries = []
            for arbitration_id in sorted(watched):
                keys = [key for key in self.counts if key[0] == arbitration_id]
                if keys:
                    watched_entries.extend(entry(key) for key in keys)
                else:
                    watched_entries.append(
                        {
                            "id": arbitration_id,
                            "id_hex": f"0x{arbitration_id:X}",
                            "count": 0,
                            "rate_hz": 0.0,
                            "data_changes": 0,
                            "last_data": "",
                        }
                    )
            details["watched"] = watched_entries
        return details
