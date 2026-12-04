from __future__ import annotations

import json
from argparse import Namespace

from portable_can.config import effective_connection, load_config, save_config


def test_config_round_trip_uses_requested_relative_location(tmp_path) -> None:
    path = tmp_path / "config" / "can.json"
    config, resolved = load_config(str(path))
    config["connection"]["channel"] = 1
    save_config(config, resolved)

    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["connection"]["channel"] == 1
    assert "C:\\" not in path.read_text(encoding="utf-8")


def test_cli_connection_overrides_config(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("CAN_INTERFACE", raising=False)
    monkeypatch.delenv("CAN_CHANNEL", raising=False)
    config, _ = load_config(str(tmp_path / "missing.json"))
    args = Namespace(
        interface="virtual",
        channel="test-channel",
        bitrate=250000,
        data_bitrate=None,
        fd=None,
        dll=None,
    )
    connection = effective_connection(config, args)
    assert connection["interface"] == "virtual"
    assert connection["channel"] == "test-channel"
    assert connection["bitrate"] == 250000
