from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import can
import pytest

from portable_can import cli
from portable_can.backends import hhs
from portable_can.cli import main


def test_self_test_command(capsys) -> None:
    exit_code = main(["self-test", "--json"])
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["status"] == "ok"
    assert output["action"] == "self-test"


def test_send_dry_run_does_not_require_hardware(capsys, tmp_path) -> None:
    exit_code = main(
        [
            "send",
            "0x123",
            "01 02",
            "--interface",
            "virtual",
            "--channel",
            "dry-run",
            "--config",
            str(tmp_path / "can.json"),
            "--dry-run",
            "--json",
        ]
    )
    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["details"]["dry_run"] is True
    assert output["details"]["frame"]["data_hex"] == "0102"


def test_config_set_and_show(capsys, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(hhs, "_WINDOWS", True)
    path = tmp_path / "can.json"
    assert main(["config", "set", "--config", str(path), "--channel", "0", "--json"]) == 0
    capsys.readouterr()
    assert main(["config", "show", "--config", str(path), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["details"]["config"]["connection"]["channel"] == 0


def test_send_validates_classic_on_fd_before_adapter_selection(capsys, tmp_path) -> None:
    config = str(tmp_path / "missing.json")
    args = ["--json", "send", "0x123", "0102", "--config", config, "--fd", "--dry-run"]
    assert main([*args, "--classic"]) == 0
    frame = json.loads(capsys.readouterr().out)["details"]["frame"]
    assert frame["direction"] == "tx"
    assert frame["fd"] is False
    assert main([*args, "--brs"]) == 0
    frame = json.loads(capsys.readouterr().out)["details"]["frame"]
    assert frame["fd"] and frame["bitrate_switch"]
    assert not (tmp_path / "missing.json").exists()


@pytest.mark.parametrize(
    "args", [["send", "0x123", "01", "02"], ["send", "0x123", "--bitrate", "invalid"]]
)
def test_usage_error_is_one_json_record(capsys, args) -> None:
    assert main([*args, "--json"]) == 2
    captured = capsys.readouterr()
    assert not captured.err
    assert json.loads(captured.out)["error"]["code"] == "usage_error"


def _queued_monitor_args(monkeypatch, payloads):
    channel = uuid4().hex
    open_bus = cli.open_bus

    def queued_bus(*args, **kwargs):
        bus = open_bus(*args, **kwargs)
        with can.Bus(interface="virtual", channel=channel) as producer:
            for payload in payloads:
                producer.send(can.Message(arbitration_id=0x123, data=[payload], is_extended_id=False))
        return bus

    monkeypatch.setattr(cli, "open_bus", queued_bus)
    return ["monitor", "--interface", "virtual", "--channel", channel, "--duration", "0.5",
            "--count", str(len(payloads)), "--json"]


def test_monitor_cap_and_changes_preserve_total(monkeypatch, capsys) -> None:
    args = _queued_monitor_args(monkeypatch, [1, 1, 2, 2, 3])
    assert main([*args, "--changes-only", "--max-frames", "2"]) == 0
    captured = capsys.readouterr()
    first, second, summary = map(json.loads, captured.out.splitlines())
    assert not captured.err
    assert first["id"] == "0x123" and first["data"] == "01" and first["event"] == "frame"
    assert second["data"] == "02"
    assert summary["event"] == "summary"
    assert summary["details"]["frames"] == 5
    assert summary["details"]["unchanged"] == 2
    assert summary["details"]["truncated"] is True


def test_monitor_file_keeps_every_frame_and_preserves_existing_file(
    monkeypatch, capsys, tmp_path
) -> None:
    args = _queued_monitor_args(monkeypatch, [1, 1, 2])
    path = tmp_path / "capture.jsonl"
    args += ["--output", str(path), "--changes-only", "--max-frames", "1"]
    assert main(args) == 0
    summary = json.loads(capsys.readouterr().out)
    capture = path.read_bytes()
    assert not capture.startswith((b"\xff\xfe", b"\xef\xbb\xbf"))
    rows = list(map(json.loads, capture.decode("utf-8").splitlines()))
    assert [row["data"] for row in rows] == ["01", "01", "02"]
    assert summary["details"]["frames"] == 3 and not summary["details"]["truncated"]
    assert main(args) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "output_exists"
    assert path.read_bytes() == capture


def test_run_validates_all_steps_before_opening_virtual_bus(capsys, tmp_path) -> None:
    channel = uuid4().hex
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        '{"steps":[{"op":"send","id":"0x123","data":"AA"},{"op":"nonsense"}]}',
        encoding="utf-8",
    )
    with can.Bus(interface="virtual", channel=channel) as peer:
        assert main(["run", str(scenario), "--interface", "virtual", "--channel", channel,
                     "--no-fd", "--json"]) == 2
        assert peer.recv(0) is None
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "scenario_invalid"


def test_run_virtual_request_and_periodic_capture(tmp_path, capsys) -> None:
    channel = uuid4().hex
    scenario = tmp_path / "sequence.json"
    scenario.write_text(
        json.dumps({"steps": [
            {"op": "send", "id": "0x123", "data": "01"},
            {"op": "expect", "id": "0x456", "prefix": "AA ??", "timeout": 0.5},
            {"op": "periodic", "id": "0x124", "data": "03", "interval": 0.02, "seconds": 0.12},
            {"op": "capture", "seconds": 0.14, "ids": [0x456], "max_frames": 1},
        ]}),
        encoding="utf-8",
    )
    with can.Bus(interface="virtual", channel=channel) as peer, ThreadPoolExecutor(1) as worker:
        def respond():
            request = peer.recv(0.6)
            assert request is not None and request.arbitration_id == 0x123
            peer.send(can.Message(arbitration_id=0x456, data=[0xAA, 0xBB], is_extended_id=False))
            for _ in range(2):
                tick = peer.recv(0.5)
                assert tick is not None and tick.arbitration_id == 0x124
                peer.send(can.Message(arbitration_id=0x456, data=[0xCC], is_extended_id=False))

        future = worker.submit(respond)
        code = main(["run", str(scenario), "--interface", "virtual", "--channel", channel,
                     "--no-fd", "--json"])
        future.result()
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report
    steps = report["details"]["steps"]
    assert steps[1]["frame"]["data"] == "AA BB"
    assert steps[2]["sent"] >= 2
    assert steps[3]["total"] == 2 and steps[3]["truncated"] is True
    assert steps[3]["frames"][0]["data"] == "CC"


def test_run_reads_powershell_utf16_and_reports_timeout(capsys, tmp_path) -> None:
    scenario = tmp_path / "powershell.json"
    scenario.write_text(
        '{"steps":[{"op":"expect","id":"0x456","timeout":0.02}]}',
        encoding="utf-16",
    )
    args = ["run", str(scenario), "--interface", "virtual", "--channel", uuid4().hex, "--json"]
    assert main([*args, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["details"]["transmits"] is False
    assert main(args) == 1
    error = json.loads(capsys.readouterr().out)
    assert error["error"]["code"] == "response_timeout"
    assert error["details"]["step_index"] == 0
