from __future__ import annotations

import can

from portable_can.analysis import FrameStats


def test_bus_load_counts_brs_data_phase_at_data_bitrate() -> None:
    frame = can.Message(
        arbitration_id=0x184, is_extended_id=False, is_fd=True, bitrate_switch=True, data=bytes(20)
    )
    stats = FrameStats(1_000_000, 5_000_000)
    for _ in range(10_000):
        stats.add(frame)
    # A 1M/5M bus saturated by an unacknowledged 20-byte BRS frame carries about 10 k copies/s.
    assert 70 < stats.summary(1.0)["bus_load_percent"] <= 100
