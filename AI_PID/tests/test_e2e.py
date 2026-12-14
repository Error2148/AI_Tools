"""The whole chain against the simulated motor firmware: CLI -> serial protocol -> C module."""

import argparse
import copy
import json

import pytest

from pid_tool import cli

LOOPS = {
    "current": {
        "rate_hz": 10000, "ref": "iq_ref", "fb": "iq_fb", "out": "vq",
        "ref_point": 2, "out_point": 3,
        "pid": {"kp": "cur_kp", "ki": "cur_ki"}, "out_limit": [-12, 12],
        "guard": {"ch": "iq_fb", "lo": -8, "hi": 8}, "setup": {"enable": 1, "ctrl_mode": 0},
    },
    "speed": {
        "rate_hz": 1000, "ref": "spd_ref", "fb": "spd_fb", "out": "iq_ref",
        "ref_point": 1, "out_point": 2,
        "pid": {"kp": "spd_kp", "ki": "spd_ki"}, "out_limit": [-10, 10],
        "guard": {"ch": "spd_fb", "lo": -250, "hi": 250},
        "setup": {"enable": 1, "ctrl_mode": 1, "spd_cmd": 100},
    },
    "position": {
        "rate_hz": 1000, "ref": "pos_ref", "fb": "pos_fb", "out": "spd_ref",
        "ref_point": 0, "out_point": 1,
        "pid": {"kp": "pos_kp"}, "out_limit": [-300, 300],
        "guard": {"ch": "pos_fb", "lo": -20, "hi": 20}, "setup": {"enable": 1, "ctrl_mode": 2},
    },
}  # fmt: skip


def _cli(tmp_path, capsys, link):
    (tmp_path / "project.json").write_text(
        json.dumps({"link": link, "loops": LOOPS}), encoding="utf-8"
    )

    def run(*args, ok=True):
        code = cli.main(["--dir", str(tmp_path), *args])
        out = json.loads(capsys.readouterr().out)
        assert (code == 0 and out["status"] == "ok") is ok, out
        return out["details"] if ok else out["error"]["code"]

    return run


@pytest.fixture
def pid(tmp_path, capsys, sim_link):
    return _cli(tmp_path, capsys, sim_link)


def worst(run, key):
    return max(run["analysis"][step][key] for step in ("up", "down"))


def test_info_finds_no_problem_with_a_consistent_project(tmp_path, capsys, realtime_link):
    info = _cli(tmp_path, capsys, realtime_link)("info")
    assert info["problems"] == []
    assert info["params"]["pos_kp"] == 5.0


def test_cascade_is_tuned_inner_to_outer(pid, tmp_path):
    # current loop: closed-loop PRBS on the setpoint
    base = pid("run", "current", "--exc", "square", "--hi", "1", "--lo", "0", "--period", "0.02")
    pid("run", "current", "--exc", "prbs", "--hi", "0.5", "--lo", "-0.5")
    model = pid("identify", "current")["model"]
    assert model["valid"] and model["integrators"] == 0
    assert model["gain"] == pytest.approx(2.0, rel=0.1)  # 1 / R of the simulated winding
    assert model["lags_s"][0] == pytest.approx(1.95e-3, rel=0.15)  # L / R
    tuned = pid("tune", "current")
    after = pid(
        "run", "current", "--exc", "square", "--hi", "1", "--lo", "0", "--period", "0.02", "--tuned"
    )
    assert after["analysis"]["predicted_fit_pct"] > 85
    assert worst(after, "rise_s") < worst(base, "rise_s") / 10
    assert abs(worst(after, "overshoot_pct") - worst(after, "predicted_overshoot_pct")) < 10
    # a later run at the old gains does not change what commit takes: the tuned, verified gains
    pid("run", "current", "--exc", "square", "--hi", "1", "--lo", "0", "--period", "0.02")
    done = pid("commit", "current")
    assert done["firmware"] == pytest.approx(tuned["firmware"])
    assert done["runs_with_these_gains"] == [{"run": after["run"], "exc": "square"}]
    assert done["hints"] == []

    # speed loop: PRBS added to the controller output, validated on a square of the PRBS period
    base = pid("run", "speed", "--exc", "square", "--hi", "50", "--lo", "-50", "--period", "2")
    assert base["gains"] == pytest.approx({"kp": 0.02, "ki": 0.2, "kd": 0.0})
    prbs = pid("run", "speed", "--exc", "prbs", "--hi", "1", "--lo", "-1", "--at", "out")
    check = pid(
        "run",
        "speed",
        "--exc",
        "square",
        "--hi",
        "50",
        "--lo",
        "-50",
        "--period",
        str(prbs["analysis"]["period_s"]),
    )
    model = pid("identify", "speed")["model"]
    assert model["valid"] and model["val_run"] == check["run"]
    assert model["unstable_poles"] == 0
    # Kt / J of the simulated motor; its friction makes the integrator a very slow lag
    rate = model["gain"] / (1 if model["integrators"] else model["lags_s"][0])
    assert rate == pytest.approx(500, rel=0.1)
    tuned = pid("tune", "speed")
    assert tuned["predicted"]["ms"] <= 1.41
    half = f"{0.3 * tuned['predicted']['largest_step_without_saturation']:.3g}"
    after = pid(
        "run",
        "speed",
        "--exc",
        "square",
        "--hi",
        half,
        "--lo",
        "-" + half,
        "--period",
        "0.2",
        "--tuned",
    )
    assert after["analysis"]["saturated_pct"] == 0 and after["analysis"]["predicted_fit_pct"] > 80
    assert worst(after, "settle_s") < worst(base, "settle_s") / 10
    # a square on the controller output is a load step: the integral brings the speed back
    load = pid(
        "run", "speed", "--exc", "square", "--hi", "1", "--lo", "-1", "--at", "out",
        "--period", "0.2", "--tuned",
    )["analysis"]  # fmt: skip
    assert load["up"]["recovered"] and load["down"]["recovered"]
    assert load["up"]["peak"] > 1 and load["down"]["peak"] < -1
    assert abs(load["up"]["offset"]) < 0.2 * load["up"]["peak"]
    assert load["predicted_fit_pct"] is not None
    pid("commit", "speed")
    amp = f"{0.4 * tuned['predicted']['largest_step_without_saturation']:.3g}"

    # position loop: an excitation the tuned speed loop cannot follow is reported
    base = pid("run", "position", "--exc", "square", "--hi", "1", "--lo", "0", "--period", "3")
    big = pid("run", "position", "--exc", "prbs", "--hi", "20", "--lo", "-20", "--at", "out")
    assert any("inner loop speed" in hint for hint in big["hints"])
    small = pid("run", "position", "--exc", "prbs", "--hi", amp, "--lo", "-" + amp, "--at", "out")
    assert small["hints"] == []
    pid("run", "position", "--exc", "square", "--hi", "1", "--lo", "0", "--period", "0.254")
    model = pid("identify", "position")["model"]
    assert model["valid"] and model["fit_runs"] == [small["run"]]
    tuned = pid("tune", "position")
    assert tuned["gains"]["ki"] == 0 and tuned["gains"]["kp"] > 10 * 5.0
    after = pid(
        "run",
        "position",
        "--exc",
        "square",
        "--hi",
        "0.05",
        "--lo",
        "0",
        "--period",
        "0.3",
        "--tuned",
    )
    assert after["analysis"]["predicted_fit_pct"] > 80
    assert worst(after, "settle_s") < worst(base, "settle_s") / 10
    pid("commit", "position")
    # a position step twice as large as the tuned speed loop inside can follow: slower gains
    far = 2 * tuned["predicted"]["largest_step_without_saturation"]
    gentle = pid("tune", "position", "--step", f"{far:.4g}")
    assert gentle["predicted"]["largest_step_without_saturation"] >= 0.997 * far
    assert "output_peak" in gentle["limited_by"] and "inner loop speed" in gentle["hints"][0]
    assert gentle["alternatives"][-1]["option"] == "without --step"

    pid("report")
    report = (tmp_path / "report.html").read_text(encoding="utf-8")
    assert f"pos_kp = {tuned['firmware']['pos_kp']:.5g}" in report
    assert len(pid("history")["runs"]) == 14

    # an integer gain variable whose nearest value would break --step: the next one down is taken
    project = json.loads((tmp_path / "project.json").read_text(encoding="utf-8"))
    project["scales"] = {"pos_kp": 3.7 / gentle["firmware"]["pos_kp"]}
    (tmp_path / "project.json").write_text(json.dumps(project), encoding="utf-8")
    cli._save(tmp_path, {"int_params": {"pos_kp": 32767}})
    whole = pid("tune", "position", "--step", f"{far:.4g}")
    assert whole["firmware"]["pos_kp"] == pytest.approx(3)
    assert whole["predicted"]["largest_step_without_saturation"] >= 0.997 * far
    assert "round" in whole["hints"][-1]


def test_gains_are_refused_until_a_model_is_validated(pid):
    assert pid("tune", "speed", ok=False) == "no_model"
    weak = pid("run", "speed", "--exc", "prbs", "--hi", "0.02", "--lo", "-0.02", "--at", "out")
    assert weak["analysis"]["reliable_points"] < 15 and "amplitude" in weak["hints"][0]
    assert pid("identify", "speed", ok=False) == "no_data"
    pid(
        "run", "speed", "--exc", "prbs", "--hi", "1", "--lo", "-1", "--at", "out", "--settle", "1.5"
    )
    found = pid("identify", "speed")
    assert found["model"]["valid"] is False and "no independent square run" in found["hints"][0]
    assert pid("tune", "speed", ok=False) == "model_not_valid"
    assert pid("commit", "speed", ok=False) == "no_data"
    unverified = pid("commit", "speed", "--gains", "kp=0.05,ki=1")
    assert unverified["runs_with_these_gains"] == [] and "verify" in unverified["hints"][0]
    assert (
        pid("run", "speed", "--exc", "prbs", "--hi", "1", "--lo", "-1", "--order", "9", ok=False)
        == "window_too_long"
    )


def test_relay_path_gives_working_gains_without_a_model(pid):
    relay = pid(
        "run",
        "speed",
        "--exc",
        "relay",
        "--hi",
        "2",
        "--lo",
        "-2",
        "--hyst",
        "5",
        "--duration",
        "0.6",
    )
    assert relay["analysis"]["converged"] and relay["analysis"]["samples_per_cycle"] > 12
    assert pid("tune", "speed", "--relay", str(relay["run"]), "--step", "5", ok=False) == "bad_args"
    tuned = pid("tune", "speed", "--relay", str(relay["run"]))
    assert 0.02 < tuned["gains"]["kp"] < 2
    after = pid(
        "run", "speed", "--exc", "square", "--hi", "4", "--lo", "-4", "--period", "0.4", "--tuned"
    )
    assert after["state"] == "done" and all(after["analysis"][s]["settled"] for s in ("up", "down"))
    assert worst(after, "settle_s") < 0.2


def test_a_guard_trip_ends_the_window_and_is_reported(pid):
    run = pid("run", "speed", "--exc", "square", "--hi", "200", "--lo", "0", "--period", "0.5")
    assert run["state"] == "tripped" and run["analysis"]["trip"]["value"] > 250
    assert pid("identify", "speed", "--fit", str(run["run"]), ok=False) == "bad_args"
    again = pid("run", "speed", "--exc", "none", "--duration", "0.1")
    assert again["state"] == "done" and again["gains"]["kp"] == pytest.approx(0.02)


def test_a_result_stored_while_another_command_runs_is_kept(tmp_path):
    (tmp_path / "project.json").write_text(json.dumps({"loops": LOOPS}), encoding="utf-8")
    args = argparse.Namespace(dir=str(tmp_path))
    session, _, state = cli._project(
        args
    )  # a run reads the state, then spends its time on the board
    cli._save(session, {"tuned": {"speed": {"kp": 1.0, "ki": 2.0, "kd": 0.0}}})  # tune, meanwhile
    cli._save(session, {"int_params": {**state["int_params"], "spd_kp": 32767}})  # the run ends
    state = cli._project(args)[2]
    assert state["tuned"]["speed"]["ki"] == 2.0 and state["int_params"] == {"spd_kp": 32767}


def test_a_cascade_is_recognised_by_its_shared_injection_point():
    loops = copy.deepcopy(LOOPS)
    loops["speed"]["out"] = "spd_out"  # a latched copy of what the current loop reads as iq_ref
    state = {"evaluated": {"current": {"step_limit": 0.5}}}
    assert cli._inner_limit({"loops": loops}, state, loops["speed"]) == 0.5
    assert cli._inner_limit({"loops": loops}, state, loops["current"]) is None
