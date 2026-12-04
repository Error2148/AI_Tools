from __future__ import annotations

import ctypes
import json
from collections import deque
from types import SimpleNamespace

import can
import pytest

from portable_can import cli
from portable_can.backends import hhs
from portable_can.errors import ToolError
from portable_can.session import open_session


class FakeFunction:
    def __init__(self, callback):
        self.callback = callback
        self.argtypes = None
        self.restype = None

    def __call__(self, *args):
        return self.callback(*(getattr(arg, "value", arg) for arg in args))


class FakeLibrary:
    def __init__(self) -> None:
        self.device_count = 1
        self.open_result = 0
        self.init_result = 0
        self.status = (0, 0, 0, 0)
        self.timing = None
        self.transmit_results: deque[int] = deque()
        self.calls: list[tuple] = []
        self.transmitted: list[dict] = []
        self.receive_count = 0
        self.lin_sent: list[dict] = []
        self.lin_slaves: list[dict] = []
        self.lin_rx: deque[list[tuple]] = deque()
        self.CAN_ScanDevice = FakeFunction(self._scan)
        self.CAN_GetDevType = FakeFunction(lambda _channel: 1)
        self.CAN_ReadDevInfo = FakeFunction(self._read_info)
        self.CAN_OpenDevice = FakeFunction(self._open)
        self.CANFD_Init = FakeFunction(self._initialize)
        self.CANFD_Transmit = FakeFunction(self._transmit)
        self.CANFD_Receive = FakeFunction(self._receive)
        self.CAN_CloseDevice = FakeFunction(self._close)
        self.CAN_GetStatus = FakeFunction(self._status)
        self.LIN_OpenDevice = FakeFunction(self._lin_open)
        self.LIN_CloseDevice = FakeFunction(self._close)
        self.LIN_Transmit = FakeFunction(self._lin_transmit)
        self.LIN_Receive = FakeFunction(self._lin_receive)
        self.LIN_SetSlaveMsgs = FakeFunction(self._lin_set_slaves)

    @property
    def transmit_counts(self) -> list[int]:
        return [call[2] for call in self.calls if call[0] == "transmit"]

    def _scan(self) -> int:
        self.calls.append(("scan",))
        return self.device_count

    def _read_info(self, channel, pointer) -> int:
        self.calls.append(("read_info", channel))
        info = ctypes.cast(pointer, ctypes.POINTER(hhs.DeviceInfo)).contents
        info.hardware_type = b"FakeUSBToCAN"
        info.serial_number = b"TEST123"
        info.hardware_version = b"V1"
        info.firmware_version = b"V2"
        info.manufacture_date = b"2026-01-01"
        return 0

    def _open(self, channel) -> int:
        self.calls.append(("open", channel))
        return self.open_result

    def _initialize(self, channel, pointer) -> int:
        self.calls.append(("init", channel))
        if self.timing:
            config = ctypes.cast(pointer, ctypes.POINTER(hhs.CanFdConfig)).contents
            for name, value in self.timing.items():
                setattr(config, name, value)
        return self.init_result

    def _status(self, _channel, pointer) -> int:
        status = ctypes.cast(pointer, ctypes.POINTER(hhs.CanStatus)).contents
        (status.bus_status, status.error_status,
         status.tx_error_counter, status.rx_error_counter) = self.status
        return 0

    def _lin_open(self, channel, config) -> int:
        self.calls.append(("lin_open", channel, config.baudrate, config.mode, config.power))
        return self.open_result

    def _lin_transmit(self, channel, pointer, count, _timeout) -> int:
        frame = ctypes.cast(pointer, ctypes.POINTER(hhs.LinMessage)).contents
        self.lin_sent.append(
            {
                "id": frame.lin_id,
                "data": bytes(frame.data[: frame.length]),
                "checksum_type": frame.checksum_type,
                "frame_type": frame.frame_type,
            }
        )
        return count

    def _lin_receive(self, _channel, frames, _capacity, _timeout) -> int:
        batch = self.lin_rx.popleft() if self.lin_rx else []
        for slot, (lin_id, data, checksum_type, frame_type) in zip(frames, batch, strict=False):
            slot.lin_id, slot.length = lin_id, len(data)
            slot.checksum_type, slot.frame_type = checksum_type, frame_type
            slot.data[: len(data)] = data
        return len(batch)

    def _lin_set_slaves(self, _channel, table, count) -> int:
        self.lin_slaves.extend(
            {"id": slot.lin_id, "data": bytes(slot.data[: slot.length]),
             "checksum_type": slot.checksum_type}
            for slot in table[:count]
        )
        return 0

    def _close(self, channel) -> int:
        self.calls.append(("close", channel))
        return 0

    def _transmit(self, channel, pointer, count, timeout) -> int:
        self.calls.append(("transmit", channel, count, timeout))
        frames = ctypes.cast(pointer, ctypes.POINTER(hhs.CanFdMessage))
        for index in range(count):
            frame = frames[index]
            length = can.util.dlc2len(frame.dlc)
            self.transmitted.append(
                {
                    "id": frame.arbitration_id,
                    "data": bytes(frame.data[:length]) if not frame.remote else b"",
                    "dlc": frame.dlc,
                    "extended": bool(frame.extended),
                    "remote": bool(frame.remote),
                    "flags": frame.frame_type,
                }
            )
        return self.transmit_results.popleft() if self.transmit_results else count

    def _receive(self, channel, frames, _capacity, _timeout) -> int:
        self.calls.append(("receive", channel))
        if self.receive_count:
            return 0
        self.receive_count += 1
        frames[0].arbitration_id = 0x456
        frames[0].timestamp_us = 123456
        frames[0].dlc = 3
        frames[0].data[0] = 0xAA
        frames[0].data[1] = 0xBB
        frames[0].data[2] = 0xCC
        return 1


@pytest.fixture
def fake_hhs(monkeypatch, tmp_path) -> FakeLibrary:
    fake = FakeLibrary()
    fake.device_count = 2

    class FakeHhsLibrary(hhs.HhsLibrary):
        def __init__(self, path=None):
            super().__init__(path or tmp_path / "HCanbus.dll", library=fake)

    monkeypatch.setattr(hhs, "HhsLibrary", FakeHhsLibrary)
    monkeypatch.setattr(hhs, "_WINDOWS", True)
    return fake


@pytest.fixture
def cli_send(fake_hhs, monkeypatch, capsys, tmp_path):
    open_bus = can.Bus
    other_interfaces = []

    def guarded_bus(*args, **kwargs):
        if kwargs.get("interface") != "hhs":
            other_interfaces.append(kwargs.get("interface"))
            raise AssertionError("HHS send attempted to switch interfaces")
        return open_bus(*args, **kwargs)

    monkeypatch.setattr(can, "Bus", guarded_bus)

    def send(*options):
        code = cli.main(
            [
                "send", "0x123", "0102", "--json", "--interface", "hhs", "--channel", "1",
                "--config", str(tmp_path / "missing.json"), "--no-fd",
                "--bitrate", "500000", "--data-bitrate", "2000000", *options,
            ]
        )
        captured = capsys.readouterr()
        assert not other_interfaces
        return code, json.loads(captured.out)

    return send


def test_hhs_abi_structure_sizes() -> None:
    assert ctypes.sizeof(hhs.DeviceInfo) == 160
    assert ctypes.sizeof(hhs.CanFdConfig) == 20
    # Vendor API V1.3: NomPre is 16-bit, so Config/Model/Cantype sit at bytes 17/18/19.
    assert (hhs.CanFdConfig.config.offset, hhs.CanFdConfig.model.offset,
            hhs.CanFdConfig.can_type.offset) == (17, 18, 19)
    assert ctypes.sizeof(hhs.CanFdMessage) == 80
    assert ctypes.sizeof(hhs.CanStatus) == 8
    assert ctypes.sizeof(hhs.LinConfig) == 8
    assert ctypes.sizeof(hhs.LinMessage) == 20
    assert ctypes.sizeof(hhs.LinSlaveMessage) == 12


def test_hhs_library_scans_device(monkeypatch) -> None:
    monkeypatch.setattr(hhs, "_WINDOWS", True)
    driver = hhs.HhsLibrary(library=FakeLibrary())
    devices = driver.scan()
    assert devices == [
        {
            "interface": "hhs",
            "channel": 0,
            "type": "canfd",
            "name": "FakeUSBToCAN",
            "serial_number": "TEST123",
            "hardware_version": "V1",
            "firmware_version": "V2",
            "manufacture_date": "2026-01-01",
            "fd_capable": True,
            "device_type": 1,
        }
    ]


def test_hhs_bus_sends_receives_and_closes(fake_hhs) -> None:
    outgoing = can.Message(arbitration_id=0x123, data=[1, 2, 3], is_extended_id=False)
    with hhs.HhsBus(channel=0, bitrate=500000) as bus:
        bus.send(outgoing, timeout=0.1)
        incoming = bus.recv(timeout=0.1)

    assert fake_hhs.calls == [
        ("scan",), ("open", 0), ("init", 0), ("transmit", 0, 1, 100), ("receive", 0),
        ("close", 0),
    ]
    assert fake_hhs.transmitted == [
        {"id": 0x123, "data": b"\x01\x02\x03", "dlc": 3, "extended": False,
         "remote": False, "flags": 0},
    ]
    assert incoming is not None
    assert incoming.arbitration_id == 0x456
    assert incoming.data == bytearray(b"\xaa\xbb\xcc")


def test_hhs_duplicate_index_does_not_close_first_owner(fake_hhs) -> None:
    with hhs.HhsBus(channel=0) as first:
        with pytest.raises(can.CanInitializationError):
            hhs.HhsBus(channel="0")
        assert fake_hhs.calls == [("scan",), ("open", 0), ("init", 0)]
        first.send(can.Message(arbitration_id=0x123, is_extended_id=False))

    assert fake_hhs.calls == [
        ("scan",), ("open", 0), ("init", 0), ("transmit", 0, 1, 4095), ("close", 0),
    ]


def test_hhs_indices_can_coexist_and_reopen_independently(fake_hhs) -> None:
    with hhs.HhsBus(channel=0):
        with hhs.HhsBus(channel=1):
            pass
        with hhs.HhsBus(channel=1):
            pass

    assert fake_hhs.calls == [
        ("scan",), ("open", 0), ("init", 0),
        ("scan",), ("open", 1), ("init", 1), ("close", 1),
        ("scan",), ("open", 1), ("init", 1), ("close", 1),
        ("close", 0),
    ]


@pytest.mark.parametrize(
    "failing_result, expected_calls",
    [
        ("open_result", [("scan",), ("open", 1)]),
        ("init_result", [("scan",), ("open", 1), ("init", 1), ("close", 1)]),
    ],
)
def test_hhs_failed_connection_releases_index(fake_hhs, failing_result, expected_calls) -> None:
    setattr(fake_hhs, failing_result, -7)
    with pytest.raises(can.CanInitializationError):
        hhs.HhsBus(channel=1)
    assert fake_hhs.calls == expected_calls

    setattr(fake_hhs, failing_result, 0)
    with hhs.HhsBus(channel=1):
        pass
    assert fake_hhs.calls == [
        *expected_calls, ("scan",), ("open", 1), ("init", 1), ("close", 1),
    ]


def test_hhs_filter_setup_failure_closes_device_once(fake_hhs, monkeypatch) -> None:
    def fail_filters(_bus, _filters):
        raise RuntimeError("filter setup failed")

    with monkeypatch.context() as patch:
        patch.setattr(can.BusABC, "set_filters", fail_filters)
        with pytest.raises((can.CanInitializationError, RuntimeError), match="filter setup failed"):
            hhs.HhsBus(channel=1)

    opened = [("scan",), ("open", 1), ("init", 1), ("close", 1)]
    assert fake_hhs.calls == opened
    with hhs.HhsBus(channel=1):
        pass
    assert fake_hhs.calls == opened * 2


def test_hhs_send_rejects_zero_without_retry(fake_hhs) -> None:
    fake_hhs.transmit_results.append(0)
    with hhs.HhsBus(channel=1) as bus:
        with pytest.raises(can.CanOperationError):
            bus.send(can.Message(arbitration_id=0x123, is_extended_id=False))

    assert fake_hhs.transmit_counts == [1]


def test_hhs_send_many_keeps_order_and_batches_consecutive_frame_types(fake_hhs) -> None:
    classic = [
        can.Message(arbitration_id=identifier, is_extended_id=False)
        for identifier in range(0x100, 0x141)
    ]
    fd = [
        can.Message(
            arbitration_id=identifier, is_extended_id=True, data=bytes(range(12)),
            is_fd=True, bitrate_switch=True, error_state_indicator=True,
        )
        for identifier in range(0x1ABC0, 0x1ABC3)
    ]
    remote = can.Message(arbitration_id=0x200, is_extended_id=False, is_remote_frame=True, dlc=3)
    with hhs.HhsBus(channel=1, fd=True, receive_own_messages=True) as bus:
        assert bus.send_many([*classic, fd[0], fd[1], remote, fd[2]], timeout=0.25) == 69

    assert fake_hhs.calls == [
        ("scan",), ("open", 1), ("init", 1), ("transmit", 1, 64, 250), ("transmit", 1, 1, 250),
        ("transmit", 1, 2, 250), ("transmit", 1, 1, 250), ("transmit", 1, 1, 250),
        ("close", 1),
    ]
    assert [frame["id"] for frame in fake_hhs.transmitted] == [
        *range(0x100, 0x141), 0x1ABC0, 0x1ABC1, 0x200, 0x1ABC2,
    ]
    assert [frame["flags"] for frame in fake_hhs.transmitted] == [0x40] * 65 + [
        0x5C, 0x5C, 0x40, 0x5C,
    ]
    assert fake_hhs.transmitted[65] == {
        "id": 0x1ABC0, "data": bytes(range(12)), "dlc": 9, "extended": True,
        "remote": False, "flags": 0x5C,
    }
    assert fake_hhs.transmitted[67] == {
        "id": 0x200, "data": b"", "dlc": 3, "extended": False,
        "remote": True, "flags": 0x40,
    }


@pytest.mark.parametrize(
    "native_counts, expected_error, expected_batches",
    [
        ([0], (0, 64, 0), [64]),
        ([17], (17, 64, 17), [64]),
        ([64, 0], (64, 64, 0), [64, 64]),
        ([64, 64, 1], (129, 2, 1), [64, 64, 2]),
    ],
)
def test_hhs_send_many_stops_on_short_native_count(
    fake_hhs, native_counts, expected_error, expected_batches,
) -> None:
    fake_hhs.transmit_results.extend(native_counts)
    message = can.Message(arbitration_id=0x123, is_extended_id=False)
    with hhs.HhsBus(channel=1) as bus:
        with pytest.raises(hhs.HhsTransmitError) as raised:
            bus.send_many([message] * 130)

    error = raised.value
    assert isinstance(error, can.CanOperationError)
    assert (error.confirmed, error.requested, error.native_count) == expected_error
    assert fake_hhs.transmit_counts == expected_batches


@pytest.mark.parametrize(
    "open_result, init_result, code, function, driver_result, expected_calls",
    [
        (-13, 0, "hhs_open_failed", "CAN_OpenDevice", -13, [("scan",), ("open", 1)]),
        (0, -5, "hhs_init_failed", "CANFD_Init", -5,
         [("scan",), ("open", 1), ("init", 1), ("close", 1)]),
    ],
)
def test_cli_reports_hhs_connection_failure_without_retry(
    fake_hhs, cli_send, open_result, init_result, code, function, driver_result, expected_calls,
) -> None:
    fake_hhs.open_result = open_result
    fake_hhs.init_result = init_result
    exit_code, output = cli_send("--repeat", "130")

    assert exit_code == 1
    assert output["error"]["code"] == code
    assert output["details"]["driver_function"] == function
    assert output["details"]["driver_result"] == driver_result
    assert fake_hhs.calls == expected_calls


@pytest.mark.parametrize(
    "options, sent, batches",
    [
        (["--repeat", "130"], 130, [64, 64, 2]),
        (["--repeat", "3", "--interval", "0.001"], 3, [1, 1, 1]),
    ],
)
def test_cli_hhs_repeat_batches_only_unpaced(fake_hhs, cli_send, options, sent, batches) -> None:
    exit_code, output = cli_send(*options)

    assert exit_code == 0
    assert output["details"]["sent"] == sent
    assert fake_hhs.transmit_counts == batches


def test_cli_reports_hhs_partial_progress_without_retry(fake_hhs, cli_send) -> None:
    fake_hhs.transmit_results.extend([64, 7])
    exit_code, output = cli_send("--repeat", "130")

    assert exit_code == 1
    assert output["error"]["code"] == "send_failed"
    assert output["details"]["sent_before_error"] == 71
    assert output["details"]["driver_result"] == 7
    assert fake_hhs.calls == [
        ("scan",), ("open", 1), ("init", 1), ("transmit", 1, 64, 1000),
        ("transmit", 1, 64, 1000), ("close", 1),
    ]


def test_cli_send_reports_applied_timing_and_bus_status(fake_hhs, cli_send) -> None:
    # 80 MHz clock: 500 kbit/s = 80e6 / 10 / (1 + 12 + 3); 2 Mbit/s = 80e6 / 2 / (1 + 14 + 5).
    fake_hhs.timing = {
        "nominal_prescaler": 10, "nominal_tseg1": 12, "nominal_tseg2": 3, "nominal_sjw": 2,
        "data_prescaler": 2, "data_tseg1": 14, "data_tseg2": 5, "data_sjw": 3,
    }
    fake_hhs.status = (0x0A | 0x20, 3, 128, 0)
    exit_code, output = cli_send("--fd")

    assert exit_code == 0
    adapter = output["details"]["adapter"]
    assert adapter["timing"]["nominal"] == {
        "bitrate": 500000, "prescaler": 10, "tseg1": 12, "tseg2": 3, "sjw": 2,
        "sample_point_percent": 81.2,
    }
    assert adapter["timing"]["data"]["sample_point_percent"] == 75.0
    assert adapter["bus_status"] == {
        "state": "error_passive",
        "flags": ["error_passive", "normal", "tx_mailbox_empty"],
        "last_error": "ack",
        "tx_errors": 128,
        "rx_errors": 0,
    }


@pytest.mark.parametrize(
    "bus, expected",
    [
        ((1_000_000, 5_000_000, True),
         {"bitrate": 1_000_000, "data_bitrate": 5_000_000, "fd": True}),
        ((250_000, None, False), {"bitrate": 250_000, "data_bitrate": None, "fd": False}),
    ],
)
def test_cli_detect_finds_wired_channel_and_bitrates_while_listening(
    fake_hhs, capsys, tmp_path, bus, expected
) -> None:
    nominal, data, brs = bus
    applied = {}

    def initialize(channel, pointer):
        config = ctypes.cast(pointer, ctypes.POINTER(hhs.CanFdConfig)).contents
        applied[channel] = (config.nominal_baudrate, config.data_baudrate, config.model)
        return 0

    def receive(channel, frames, _capacity, _timeout):
        heard_nominal, heard_data, model = applied[channel]
        assert model == 2  # every attempt is hardware listen-only
        if channel != 1 or heard_nominal != nominal or (brs and heard_data != data):
            return 0
        frames[0].arbitration_id = 0x183
        frames[0].dlc = 9 if brs else 2
        frames[0].frame_type = 0b1100 if brs else 0
        return 1

    fake_hhs.CANFD_Init = FakeFunction(initialize)
    fake_hhs.CANFD_Receive = FakeFunction(receive)
    code = cli.main(
        ["detect", "--json", "--window", "0.005", "--config", str(tmp_path / "missing.json")]
    )
    output = json.loads(capsys.readouterr().out)

    assert code == 0
    assert output["details"]["suggested"] == {"channel": 1, **expected}
    assert output["details"]["channels"][0]["found"] is False


def test_linux_library_addresses_device_and_channel(monkeypatch) -> None:
    monkeypatch.setattr(hhs, "_WINDOWS", False)
    calls = []
    channel_types = {(0, 0): 1, (0, 1): 2}

    def record(name):
        return FakeFunction(lambda *args: calls.append((name, *args)) or 0)

    library = SimpleNamespace(
        CAN_ScanDevice=FakeFunction(lambda: 1),
        CAN_GetCHType=FakeFunction(
            lambda device, channel: channel_types.get((device, channel), -1)
        ),
        CAN_ReadDevInfo=FakeFunction(lambda _device, _info: 0),
        CAN_OpenDevice=record("open"),
        CAN_CloseDevice=record("close"),
        CANFD_Init=FakeFunction(lambda device, channel, _config: calls.append(
            ("init", device, channel)) or 0),
        **{
            name: FakeFunction(lambda *_args: 0)
            for name in (
                "CANFD_Transmit", "CANFD_Receive", "CAN_GetStatus", "LIN_OpenDevice",
                "LIN_CloseDevice", "LIN_Transmit", "LIN_Receive", "LIN_SetSlaveMsgs",
            )
        },
    )
    original = hhs.HhsLibrary
    monkeypatch.setattr(
        hhs, "HhsLibrary", lambda path=None: original("libcanbus.so", library=library)
    )

    devices = hhs.HhsLibrary().scan()
    assert [(device["channel"], device["type"]) for device in devices] == [
        ("0:0", "canfd"), ("0:1", "lin"),
    ]
    with hhs.HhsBus(channel="0:1"):
        pass
    assert calls == [("open", 0, 1), ("init", 0, 1), ("close", 0, 1)]
    with pytest.raises(can.CanInitializationError, match="DEVICE:CHANNEL"):
        hhs.HhsBus(channel="1")


def _lin_cli(capsys, tmp_path, *args):
    code = cli.main(
        ["lin", *args, "--json", "--channel", "2", "--config", str(tmp_path / "missing.json")]
    )
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return code, lines


def test_cli_lin_request_skips_header_and_echo_to_return_slave_response(
    fake_hhs, capsys, tmp_path
) -> None:
    fake_hhs.lin_rx.append([(0x21, b"", 3, 0), (0x21, b"", 3, 1), (0x22, b"\x09", 2, 0)])
    fake_hhs.lin_rx.append([(0x21, b"\x01\x02", 2, 0)])
    code, lines = _lin_cli(capsys, tmp_path, "request", "0x21", "--checksum", "classic")

    assert code == 0
    assert fake_hhs.calls[:2] == [("scan",), ("lin_open", 2, 19200, 1, 0)]
    assert fake_hhs.lin_sent == [{"id": 0x21, "data": b"", "checksum_type": 1, "frame_type": 0}]
    response = lines[-1]["details"]["response"]
    assert (response["id"], response["data"], response["checksum_type"]) == (
        "0x21", "01 02", "enhanced",
    )


def test_cli_lin_slave_loads_response_table_then_streams_frames(
    fake_hhs, capsys, tmp_path
) -> None:
    fake_hhs.lin_rx.append([(0x10, b"\xaa\xbb", 2, 0)])
    code, lines = _lin_cli(
        capsys, tmp_path, "slave", "--response", "0x10=AABB", "--response", "0x11=01",
        "--count", "1", "--duration", "1",
    )

    assert code == 0
    assert fake_hhs.calls[:2] == [("scan",), ("lin_open", 2, 19200, 2, 0)]
    assert fake_hhs.lin_slaves == [
        {"id": 0x10, "data": b"\xaa\xbb", "checksum_type": 2},
        {"id": 0x11, "data": b"\x01", "checksum_type": 2},
    ]
    assert [line["event"] for line in lines] == ["frame", "summary"]
    assert lines[0]["id"] == "0x10" and lines[0]["data"] == "AA BB"


def test_sdk_virtual_send_many_delivers_in_order_and_blocks_listen_only(tmp_path) -> None:
    connection = {
        "interface": "virtual",
        "channel": str(tmp_path),
        "config": tmp_path / "missing.json",
        "bitrate": 500000,
        "data_bitrate": 2000000,
        "fd": False,
    }
    messages = [
        can.Message(arbitration_id=0x123, data=b"\x01", is_extended_id=False),
        can.Message(arbitration_id=0x456, data=b"\x02\x03", is_extended_id=False),
    ]
    with (
        open_session(**connection) as listener,
        open_session(**connection, listen_only=False) as sender,
    ):
        with pytest.raises(ToolError) as raised:
            listener.send_many(iter(messages))
        assert raised.value.code == "listen_only"
        assert sender.recv(timeout=0) is None

        assert sender.send_many(iter(messages), timeout=0) == 2
        frames = [listener.recv(timeout=0), listener.recv(timeout=0)]
        assert [(frame.arbitration_id, bytes(frame.data)) if frame else None for frame in frames] == [
            (0x123, b"\x01"),
            (0x456, b"\x02\x03"),
        ]
        assert listener.recv(timeout=0) is None
