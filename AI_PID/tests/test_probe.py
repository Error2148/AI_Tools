import struct
from subprocess import CompletedProcess

import numpy as np
import pytest
import serial

from pid_tool import transports
from pid_tool.probe import ProbeError, open_probe


def square(**changes):
    return dict(mode="square", point=3, replace=True, hi=4, lo=-2, period_s=0.012,
                periods=3, channels=["vq", "iq_fb"]) | changes


@pytest.mark.parametrize("link_fixture", ["sim_link", "debug_link"])
def test_info_and_peek(request, link_fixture):
    link = request.getfixturevalue(link_fixture)
    with open_probe(link, {"cur_ki": 100, "ctrl_mode": 2}) as probe:
        assert probe.info["tick_hz"] == 10_000
        assert probe.info["buf_words"] == 4096
        names = ("pos_ref", "pos_fb", "spd_ref", "spd_fb", "iq_ref", "iq_fb", "vq", "enc_cnt")
        assert probe.info["channels"] == [
            {"name": name, "type": 3 if name == "enc_cnt" else 0} for name in names
        ]
        assert {p["name"]: p["type"] for p in probe.info["params"]} == {
            "cur_kp": 0, "cur_ki": 0, "spd_kp": 0, "spd_ki": 0, "pos_kp": 0, "ctrl_mode": 6,
            "iq_cmd": 0, "spd_cmd": 0, "pos_cmd": 0, "enable": 6,
        }
        params = probe.params()
        enabled = params.pop("enable")
        assert enabled in (0, 1)
        if link_fixture == "sim_link":
            assert enabled == 1
        assert params == pytest.approx({
            "cur_kp": 0.5, "cur_ki": 2, "spd_kp": 0.02, "spd_ki": 0.2,
            "pos_kp": 5, "ctrl_mode": 1, "iq_cmd": 0, "spd_cmd": 0, "pos_cmd": 0,
        })


def test_square_sample_matches_its_control_cycle(sim_link):
    with open_probe(sim_link) as probe:
        result = probe.run(square())
    assert result["state"] == "done"
    assert result["channels"] == ["vq", "iq_fb"]
    assert result["data"].shape == (360, 2)
    assert result["data"].dtype == np.float64
    assert result["period_samples"] == 120
    actual = result["data"][:, 0].reshape(3, 120)
    expected = np.r_[np.full(60, 4), np.full(60, -2)]
    np.testing.assert_array_equal(actual, np.tile(expected, (3, 1)))


def test_square_settles_at_midpoint_without_capturing(sim_link):
    with open_probe(sim_link) as probe:
        result = probe.run(square(point=2, replace=False, hi=3, lo=1, settle_s=0.15,
                                  period_s=0.004, periods=1, channels=["iq_ref", "iq_fb"],
                                  params={"ctrl_mode": 0, "iq_cmd": 1}))
    assert result["data"].shape == (40, 2)
    ref, feedback = result["data"].T
    np.testing.assert_array_equal(ref, np.repeat([4, 2], 20))
    assert feedback[0] == pytest.approx(3, abs=0.12)


def test_prbs_has_maximal_period(sim_link):
    with open_probe(sim_link) as probe:
        result = probe.run(dict(mode="prbs", point=3, replace=True, hi=3, lo=-1,
                               period_s=0.0003, prbs_order=5, periods=2,
                               settle_s=0.01, channels=["vq"]))
    assert result["period_samples"] == 93
    periods = result["data"][:, 0].reshape(2, 93)
    np.testing.assert_array_equal(periods[0], periods[1])
    bits = periods[0].reshape(31, 3)
    assert bits[0, 0] == 3
    np.testing.assert_array_equal(bits, np.repeat(bits[:, :1], 3, axis=1))
    assert np.count_nonzero(bits[:, 0] == 3) == 16
    assert np.count_nonzero(bits[:, 0] == -1) == 15


def test_auto_decim_fits_and_aligns_window(sim_link):
    with open_probe(sim_link) as probe:
        result = probe.run(square(period_s=0.1, periods=12, settle_s=0.6011))
    assert result["decim"] == 6
    assert result["exp"]["settle_ticks"] == 6012
    assert result["exp"]["period_ticks"] == 1002
    assert result["period_samples"] == 167
    assert result["data"].shape == (2004, 2)
    tail = result["data"][:, 0].reshape(12, 167)
    np.testing.assert_array_equal(tail, np.tile(tail[0], (12, 1)))
    assert tail[0, 0] == 4
    assert tail[0, -1] == -2


def test_explicit_decim_aligns_settle_and_full_period(sim_link):
    with open_probe(sim_link) as probe:
        result = probe.run(square(decim=7, period_s=0.0026, settle_s=0.0003, periods=2))
    assert result["exp"]["settle_ticks"] == 7
    assert result["period_samples"] == 4
    np.testing.assert_array_equal(result["data"][:, 0], [4, 4, -2, -2, 4, 4, -2, -2])


def test_candidate_params_are_active_then_restored(realtime_link):
    seen = []
    with open_probe(realtime_link, {"ctrl_mode": 2}) as probe:
        def progress(fraction):
            if fraction < 1 and not seen:
                seen.append(probe.params())

        result = probe.run(dict(mode="none", duration_s=0.18, channels=["vq", "iq_ref"],
                                params={"cur_kp": 0.625, "ctrl_mode": 0.6}), progress)
        assert probe.params() == result["params_after"] == result["params_before"] | {"enable": 0}
    assert seen[0]["cur_kp"] == 0.625
    assert seen[0]["ctrl_mode"] == 0.5
    assert result["params_after"]["cur_kp"] == 0.5
    assert result["params_after"]["ctrl_mode"] == 1


def test_done_leaves_drive_disabled_with_nonzero_setpoint(realtime_link):
    experiment = dict(mode="none", duration_s=0.3, decim=10, channels=["spd_fb", "vq", "spd_ref"])
    with open_probe(realtime_link) as probe:
        probe.abort()
        original = probe.params()
        assert original["enable"] == 1
        powered = probe.run(experiment | {"params": {"ctrl_mode": 1, "spd_cmd": 100, "enable": 1}})
        assert powered["state"] == "done"
        assert powered["data"][-10:, 0].mean() > 60
        assert probe.params() == original | {"enable": 0}

        coast = probe.run(experiment | {
            "duration_s": 0.16, "params": {"ctrl_mode": 1, "spd_cmd": 100},
        })
    assert coast["state"] == "done"
    speed, voltage, setpoint = coast["data"].T
    assert (voltage == 0).all()
    assert (setpoint[1:] == 100).all()
    assert speed[:10].mean() - speed[-10:].mean() > 10


class SerialTap:
    def __init__(self, port, prefix=b""):
        self.port = port
        self.received = bytearray()
        self.prefix = prefix

    def __getattr__(self, name):
        return getattr(self.port, name)

    def read(self, size):
        chunk = self.prefix + self.port.read(size)
        self.prefix = b""
        self.received.extend(chunk)
        return chunk


def tap_serial(monkeypatch, prefix=b""):
    original = serial.serial_for_url
    taps = []

    def attach(*args, **kwargs):
        tap = SerialTap(original(*args, **kwargs), prefix)
        taps.append(tap)
        return tap

    monkeypatch.setattr(serial, "serial_for_url", attach)
    return taps


def test_guard_stops_output_and_restores_params(sim_link, monkeypatch):
    taps = tap_serial(monkeypatch)
    with open_probe(sim_link) as probe:
        result = probe.run(square(guard={"ch": "vq", "lo": -1, "hi": 1},
                                  params={"cur_kp": 1.5, "enable": 1}))
        assert result["state"] == "tripped"
        assert result["trip"] == {"t": 0.0, "value": 4.0}
        assert result["data"].shape == (0, 2)
        assert probe.params() == result["params_after"] == result["params_before"] | {"enable": 0}
        assert b"sim stopped\n" in taps[0].received
        rearmed = probe.run(square(periods=1, params={"enable": 1}))
        assert rearmed["data"][0, 0] == 4


def test_rejected_arm_and_abort(realtime_link):
    rejected = []
    with open_probe(realtime_link) as probe:
        def progress(_):
            if rejected:
                return
            with pytest.raises(ProbeError) as error:
                probe.run(square())
            rejected.append(error.value.code)
            probe.abort()

        result = probe.run(dict(mode="none", duration_s=0.25, channels=["vq"],
                                params={"cur_kp": 0.625, "enable": 1}), progress)
        assert probe.params() == result["params_after"] == result["params_before"] | {"enable": 0}
    assert rejected == ["rejected"]
    assert result["state"] == "aborted"
    assert result["params_after"]["cur_kp"] == 0.5
    assert 0 < len(result["data"]) < 2500


def test_wrong_command_sum_is_not_acknowledged(sim_link):
    port = transports.open_transport(sim_link)
    try:
        header = port.read(0, 56)
        cmd, status = struct.unpack_from("<2I", header, 36)
        fields = (3,) + (0,) * ((status - cmd) // 4 - 3)
        port.write_cmd(cmd, struct.pack(f"<{len(fields) + 2}I", 1, 0, *fields))
        assert struct.unpack("<I", port.read(status, 4))[0] == 0
        check = (1 + 3) ^ 0xA5A5A5A5
        port.write_cmd(cmd, struct.pack(f"<{len(fields) + 2}I", 1, check, *fields))
        assert struct.unpack("<I", port.read(status, 4))[0] == 1
    finally:
        port.close()


def test_text_and_bad_serial_crc_do_not_break_capture(sim_link, monkeypatch):
    corrupted = transports._frame(0x81, bytes(56))
    prefix = b"info: booted\r\n" + corrupted[:-1] + bytes([corrupted[-1] ^ 1])
    taps = tap_serial(monkeypatch, prefix)
    with open_probe(sim_link) as probe:
        result = probe.run(square(period_s=0.2, periods=8, decim=12))
    assert result["state"] == "done"
    assert b"sim second\n" in taps[0].received
    assert result["data"][-1, 0] == -2


def test_integer_capture_is_signed_and_scaled(sim_link):
    with open_probe(sim_link, {"enc_cnt": 1000}) as probe:
        result = probe.run(square(hi=-4, lo=-4, period_s=0.06, periods=1,
                                  decim=3, channels=["enc_cnt"]))
    raw_scaled = result["data"][:, 0]
    assert -20 < raw_scaled.min() < -0.1
    assert raw_scaled.max() <= 0
    np.testing.assert_allclose(raw_scaled * 1000, np.rint(raw_scaled * 1000), atol=1e-10)


def test_relay_switches_in_speed_loop(sim_link):
    with open_probe(sim_link) as probe:
        result = probe.run(dict(mode="relay", point=2, replace=True, hi=2, lo=-2,
                                duration_s=0.24, decim=10, params={"ctrl_mode": 1},
                                channels=["iq_ref", "spd_fb", "spd_ref"],
                                relay={"ref": "spd_ref", "fb": "spd_fb", "hyst": 4}))
    assert result["period_samples"] == 0
    out, feedback, ref = result["data"][2:].T
    np.testing.assert_array_equal(np.unique(out), [-2, 2])
    assert np.count_nonzero(np.diff(out)) >= 4
    assert feedback.min() < -4 < 4 < feedback.max()
    assert not ref.any()


def test_slow_measurements_hold_between_loop_updates(sim_link):
    with open_probe(sim_link) as probe:
        result = probe.run(square(channels=["pos_fb", "spd_fb", "iq_ref"], periods=1))
    for signal in result["data"].T:
        changes = np.flatnonzero(np.diff(signal))
        assert len(changes) >= 10
        np.testing.assert_array_equal(np.diff(changes), 10)


def test_tick_rate_measurement(realtime_link):
    with open_probe(realtime_link) as probe:
        assert 8000 < probe.tick_hz_measured(0.12) < 12000


def test_debugger_square_applies_and_restores_candidate_params(debug_link):
    with open_probe(debug_link) as probe:
        result = probe.run(square(point=2, replace=False, decim=7, settle_s=0.2013,
                                  channels=["iq_ref", "iq_fb"],
                                  params={"ctrl_mode": 0, "iq_cmd": 2, "enable": 1}))
    assert result["state"] == "done"
    assert result["exp"]["settle_ticks"] == 2016
    assert result["period_samples"] == 18
    assert result["data"].shape == (54, 2)
    period = np.repeat([6, 0], 9)
    np.testing.assert_array_equal(result["data"][:, 0], np.tile(period, 3))
    assert result["params_after"] == result["params_before"] | {"enable": 0}
    assert result["params_after"]["ctrl_mode"] == 2
    assert result["params_after"]["iq_cmd"] == 0


def test_debugger_guard_trip(debug_link):
    with open_probe(debug_link) as probe:
        result = probe.run(square(guard={"ch": "vq", "lo": -1, "hi": 1}, params={"enable": 1}))
    assert result["state"] == "tripped"
    assert result["trip"] == {"t": 0.0, "value": 4.0}
    assert result["data"].shape == (0, 2)
    assert result["params_after"]["enable"] == 0


def test_debugger_range_error_contains_tool_diagnostic(debug_link):
    with pytest.raises(ProbeError) as error:
        open_probe(debug_link | {"addr": "0x200000fc"})
    assert error.value.code == "link_failed"
    assert "out of range" in error.value.details["stderr"]


def test_reads_defined_symbol_from_elf32(tmp_path):
    path = tmp_path / "firmware.out"
    strings = b"\0g_pid_probe\0"
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    head = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 40, 1, 0, 0, 52, 0, 52, 0, 0, 40, 4, 0)
    off = len(head) + 4 * 40
    sections = b"".join(struct.pack("<10I", *values) for values in (
        (0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        (0, 3, 0, 0, off, len(strings), 0, 0, 1, 0),
        (0, 2, 0, 0, off + len(strings), 48, 1, 1, 4, 16),
        (0, 8, 3, 0x20002000, 0, 16384, 0, 0, 4, 0),
    ))
    undefined = struct.pack("<IIIBBH", 1, 0, 0, 0x11, 0, 0)
    defined = struct.pack("<IIIBBH", 1, 0x20002000, 16384, 0x11, 0, 3)
    path.write_bytes(head + sections + strings + bytes(16) + undefined + defined)
    assert transports._elf_address(path) == 0x20002000


def test_debugger_batches_write_seq_last():
    writes = [(0x20000104, [0xA5A5A5A5, 1]), (0x20000100, [17])]
    assert transports._jlink_script(writes) == [
        "W4 0x20000104 a5a5a5a5", "W4 0x20000108 00000001", "W4 0x20000100 00000011",
    ]
    assert transports._stlink_writes(writes) == [
        "-w32", "0x20000104", "0xa5a5a5a5", "0x00000001", "-w32", "0x20000100", "0x00000011",
    ]
    assert transports._openocd_writes(writes) == (
        "mww 0x20000104 0xa5a5a5a5; mww 0x20000108 0x00000001; mww 0x20000100 0x00000011"
    )


@pytest.mark.parametrize(("tool", "out", "err"), [
    ("JLink.exe", "Writing 00000001 -> 20000038\n", ""),
    ("STM32_Programmer_CLI.exe", "Memory Programming ...\nDownload verified successfully\n", ""),
    ("openocd.exe", "", "dumped 56 bytes in 0.001506s (36.313 KiB/s)\nshutdown command invoked\n"),
])
def test_debugger_binary_dump_rejects_partial_read(tool, out, err):
    proc = CompletedProcess([tool], 0, stdout=out, stderr=err)
    transports._check_tool(proc)
    assert transports._check_dump(b"PIDP", 4, proc) == b"PIDP"
    with pytest.raises(ProbeError) as error:
        transports._check_dump(b"PI", 4, proc)
    assert error.value.code == "link_failed"
    assert error.value.details["actual"] == 2


def test_reports_debugger_stderr_on_adapter_failure():
    err = "Info : clock speed 8000 kHz\nError: unable to find a matching CMSIS-DAP device\n"
    proc = CompletedProcess(["openocd.exe", "-c", "init"], 1, "", err)
    with pytest.raises(ProbeError) as error:
        transports._check_tool(proc)
    assert error.value.code == "link_failed"
    assert error.value.details["stderr"] == err.strip()
