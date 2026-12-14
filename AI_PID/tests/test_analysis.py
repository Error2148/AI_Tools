import numpy as np
import pytest
from numpy.polynomial import polynomial as poly
from scipy import signal

from pid_tool.analyze import analyze_relay, analyze_square, predict_fit, step_metrics
from pid_tool.identify import consistent, describe, fit_models, fit_percent, frf_points
from pid_tool.model import (
    Loop,
    closed_loop,
    from_firmware,
    margins,
    pid_fr,
    pid_tf,
    plant_fr,
    plant_tf,
    spectral_radius,
    to_firmware,
)
from pid_tool.tune import design, evaluate, relay_rule

# name: continuous numerator, denominator, loop period, whole samples of delay, controller,
# gains the loop works with
PLANTS = {
    "lag with delay": ([2.0], [0.02, 1], 1e-3, 3, "pi", {"kp": 0.3, "ki": 10.0}),
    "integrator with lag": ([50.0], [0.008, 1, 0], 1e-3, 1, "pi", {"kp": 0.2, "ki": 1.0}),
    "double integrator": ([400.0], [1, 0, 0], 1e-3, 2, "pd", {"kp": 1.5, "kd": 0.1}),
    "unstable pendulum": ([-90.0], [1, 0, -36.0], 5e-3, 1, "pd", {"kp": -3.0, "kd": -0.25}),
    "resonant servo": ([1.875e6], [1, 40.0, 62500.0, 0], 1e-3, 1, "pi", {"kp": 0.5, "ki": 2.0}),
    "delay dominant": ([4.0], [1, 0], 0.02, 3, "pi", {"kp": 0.3, "ki": 0.2}),
}  # fmt: skip


def prbs(periods=5):
    reg, bits = [1] * 7, []
    for _ in range(127):
        bits.append(reg[-1])
        reg = [reg[6] ^ reg[5], *reg[:-1]]
    return np.tile(np.repeat(np.array(bits) * 2.0 - 1, 2), periods)


def sampled(num, den, ts, delay):
    """The true plant as the loop sees it: zero-order hold, then whole-sample delay."""
    b, a, _ = signal.cont2discrete((num, den), ts)
    return np.r_[np.zeros(delay), b[0]], a


def true_fr(b, a, w, ts):
    q = np.exp(-1j * w * ts)
    return np.polyval(b[::-1], q) / np.polyval(a[::-1], q)


def experiment(name, noise=0.003):
    """Closed-loop PRBS run on the true plant with feedback noise inside the loop."""
    num, den, ts, delay, ctrl, g = PLANTS[name]
    b, a = sampled(num, den, ts, delay)
    rng, r = np.random.default_rng(5), prbs()
    y, seen, u = np.zeros(len(r)), np.zeros(len(r)), np.zeros(len(r))
    integ = prev = 0.0
    for k in range(len(r)):
        y[k] = sum(b[i] * u[k - i] for i in range(1, min(len(b), k + 1)))
        y[k] -= sum(a[i] * y[k - i] for i in range(1, min(len(a), k + 1)))
        seen[k] = y[k] + noise * rng.normal()
        e = r[k] - seen[k]
        integ += g.get("ki", 0.0) * ts * e
        u[k] = g["kp"] * e + integ + g.get("kd", 0.0) * (e - prev) / ts
        prev = e
    meta = {"dt": ts, "ts": ts, "period_samples": 254, "mode": "prbs", "bits": 127}
    return meta, u, seen, (b, a), ts, ctrl, g


@pytest.fixture(scope="module", params=list(PLANTS))
def identified(request):
    meta, u, y, true, ts, ctrl, g = experiment(request.param)
    pts = frf_points(meta, u, y)
    return request.param, fit_models(pts, ts)[0], pts, meta, u, y, true, ts, ctrl, g


def test_model_reproduces_the_true_response_of_any_plant(identified):
    name, model, pts, meta, u, y, (b, a), ts, _, _ = identified
    w = 2 * np.pi * pts["f"]
    error = np.abs(np.log(plant_fr(model, w) / true_fr(b, a, w, ts)))
    assert np.median(error) < 0.06, name
    assert fit_percent(model, meta, u, y)[0] > 90
    told = describe(model)
    if name == "unstable pendulum":
        assert told["unstable_poles_rad_s"] == pytest.approx([6.0], rel=0.05)
    else:
        assert told["unstable_poles_rad_s"] == []
    if name == "resonant servo":
        assert told["resonances"][0]["hz"] == pytest.approx(250 / (2 * np.pi), rel=0.05)
        assert told["resonances"][0]["damping"] == pytest.approx(0.08, abs=0.03)
    if name == "double integrator":
        assert told["integrators"] == 2


def test_an_unstable_plant_has_a_margin_against_losing_gain():
    # pendulum -90 / (s^2 - 36) with PD: at zero frequency the loop gain is kp * 2.5
    _, _, _, (b, a), ts, _, working = experiment("unstable pendulum")
    w = np.geomspace(1e-5, 0.999, 800) * np.pi / ts
    found = margins(pid_fr(working, ts, w) * true_fr(b, a, w, ts), w)
    assert found["gain_down_db"] == pytest.approx(20 * np.log10(3.0 * 2.5), abs=0.1)


@pytest.mark.parametrize("name", ["lag with delay", "double integrator", "unstable pendulum"])
def test_a_slow_drift_ten_times_the_response_does_not_spoil_the_model(name):
    meta, u, y, (b, a), ts, _, _ = experiment(name)
    t = np.arange(len(y)) / len(y)
    drifting = y + 10 * y.std() * np.sin(2 * np.pi * (0.8 * t + 0.1))
    pts = frf_points(meta, u, drifting)
    w = 2 * np.pi * pts["f"]
    error = np.abs(np.log(plant_fr(fit_models(pts, ts)[0], w) / true_fr(b, a, w, ts)))
    assert len(w) >= 30 and np.median(error) < 0.05


def test_a_model_must_agree_with_the_loop_having_run_stably(identified):
    name, model, _, _, _, _, _, _, _, working = identified
    assert consistent(model, working)
    assert consistent(model, None) == (
        name != "unstable pendulum"
    )  # an open-loop run needs a stable plant
    assert not consistent(model, {k: -v for k, v in working.items()})  # positive feedback


def test_designed_gains_meet_the_limit_on_the_true_plant(identified):
    name, model, pts, _, _, _, (b, a), ts, ctrl, working = identified
    if name == "resonant servo":
        return  # covered by test_limits_that_cannot_be_met_are_named
    gains, missed = design(model, ctrl, pts, working)
    assert max(missed.values()) <= 1.002, (name, missed)
    assert np.sign(gains["kp"]) == np.sign(working["kp"])
    # the same loop closed around the true plant
    w = np.geomspace(1e-5, 0.999, 800) * np.pi / ts
    loop = pid_fr(gains, ts, w) * true_fr(b, a, w, ts)
    assert margins(loop, w)["ms"] < 1.4 + 0.1, name
    (pn, pd), (dn, dd) = pid_tf(gains, ts)
    feedback = poly.polyadd(np.convolve(pn, dd), np.convolve(dn, pd))
    char = poly.polyadd(np.convolve(a, np.convolve(pd, dd)), np.convolve(b, feedback))
    assert spectral_radius(char) < 1, name
    # and it is clearly better than what the loop ran with
    assert evaluate(model, gains)["iae_load"] < 0.7 * evaluate(model, working)["iae_load"]


def test_an_overshoot_limit_is_respected(identified):
    name, model, pts, _, _, _, _, _, ctrl, working = identified
    if name == "resonant servo":
        return
    gains, missed = design(model, ctrl, pts, working, m_max=1.7, overshoot=10.0)
    assert max(missed.values()) <= 1.002, (name, missed)
    assert evaluate(model, gains)["overshoot_pct"] <= 10.5


def test_a_setpoint_step_is_kept_inside_the_output_range():
    meta, u, y, _, ts, ctrl, working = experiment("integrator with lag")
    pts = frf_points(meta, u, y)
    model = fit_models(pts, ts)[0]
    free = evaluate(model, design(model, ctrl, pts, working)[0])
    room = 0.5 * free["u_peak_per_unit_step"]  # the output has half the range that needs
    gains, missed = design(model, ctrl, pts, working, u_peak=room)
    assert max(missed.values()) <= 1.002, missed
    kept = evaluate(model, gains)
    assert kept["u_peak_per_unit_step"] <= 1.002 * room
    assert kept["iae_load"] > free["iae_load"]  # paid for with disturbance rejection
    # a range that not even the steady state of a self-settling plant fits in is a named miss
    meta, u, y, _, ts, ctrl, working = experiment("lag with delay")
    pts = frf_points(meta, u, y)
    model = fit_models(pts, ts)[0]
    _, missed = design(model, ctrl, pts, working, u_peak=0.5 / plant_fr(model, [1e-6])[0].real)
    assert missed["output_peak"] > 1.9


def test_gains_the_firmware_cannot_hold_are_not_passed_off_as_meeting_the_limits():
    meta, u, y, _, ts, ctrl, working = experiment("integrator with lag")
    pts = frf_points(meta, u, y)
    model = fit_models(pts, ts)[0]
    room = evaluate(model, design(model, ctrl, pts, working)[0])["u_peak_per_unit_step"]
    # the only value near the optimum that the kp variable can hold lies 30 % above it
    gains, missed = design(
        model, ctrl, pts, working, u_peak=room, hold=lambda g: [{**g, "kp": 1.3 * g["kp"]}]
    )
    assert evaluate(model, gains)["u_peak_per_unit_step"] > 1.2 * room
    assert missed["output_peak"] > 1.2 and missed["gain_resolution"] > 1.2


def test_limits_that_cannot_be_met_are_named():
    meta, u, y, _, ts, ctrl, working = experiment("resonant servo")
    pts = frf_points(meta, u, y)
    _, missed = design(fit_models(pts, ts)[0], ctrl, pts, working, m_max=1.2)
    # robust control of the resonance needs a crossover below what the run measured
    assert missed["sensitivity"] > 1.002 and missed["crossover_below_band"] > 1.002


def test_a_structure_that_cannot_stabilise_the_plant_yields_no_design():
    double_integrator = {"ts": 1e-3, "delay": 1, "integrators": 2, "num": [400.0], "den": [1.0]}
    assert design(double_integrator, "p") is None
    assert design(double_integrator, "pd") is not None


def test_transfer_function_and_frequency_response_agree():
    m = {"ts": 2e-3, "delay": 3, "integrators": 1, "num": [0.004, 3.0], "den": [1.0, 40.0, 9e4]}
    b, a = plant_tf(m)
    w = np.array([3.0, 80.0, 700.0, 1400.0])
    assert np.allclose(true_fr(b, a, w, m["ts"]), plant_fr(m, w))
    assert b[:3] == pytest.approx(0) and b[3] != 0  # three whole samples before any effect


def test_time_simulation_matches_the_linear_step_response():
    m = {"ts": 1e-3, "delay": 2, "integrators": 1, "num": [50.0], "den": [0.008, 1.0]}
    g = {"kp": 0.4, "ki": 3.0, "kd": 0.002}
    cl = closed_loop(m, g)
    linear = signal.lfilter(cl["ref_to_fb"], cl["char"], np.ones(400))
    y, u = Loop(m, g).run(np.ones(400))
    assert np.allclose(y, linear, atol=1e-9)
    assert np.abs(Loop(m, g, limit=(-0.2, 0.2)).run(np.ones(400))[1]).max() == pytest.approx(0.2)
    assert np.abs(u).max() > 0.2


def test_margins_of_a_known_loop():
    # sampled integrator, one sample of delay:
    # phase = -90 deg - 1.5 w Ts, gain = k Ts / (2 sin(w Ts / 2))
    ts = 1e-3
    m, g = {"ts": ts, "delay": 2, "integrators": 1, "num": [0.05, 100.0], "den": [1.0]}, {"kp": 1.0}
    b, a = sampled([100.0], [1, 0], ts, 1)
    w = np.geomspace(1e-5, 0.999, 4000) * np.pi / ts
    assert np.allclose(plant_fr(m, w), true_fr(b, a, w, ts), rtol=1e-6)
    mg = margins(pid_fr(g, ts, w) * plant_fr(m, w), w)
    assert mg["wc_hz"] == pytest.approx(100 / (2 * np.pi), rel=0.01)
    assert mg["pm_deg"] == pytest.approx(90 - np.degrees(100 * 1.5 * ts), abs=0.5)
    assert mg["gain_up_db"] == pytest.approx(20.0, abs=0.2)
    assert mg["gain_down_db"] is None


def test_step_metrics_of_an_underdamped_second_order_response():
    zeta, wn, dt = 0.4, 50.0, 1e-4
    t = np.arange(0, 0.6, dt)
    wd = wn * np.sqrt(1 - zeta**2)
    y = 1 - np.exp(-zeta * wn * t) * (np.cos(wd * t) + zeta * wn / wd * np.sin(wd * t))
    m = step_metrics(dt, 5 + 2 * y, 5.0, 7.0)
    expected = 100 * np.exp(-np.pi * zeta / np.sqrt(1 - zeta**2))
    assert m["overshoot_pct"] == pytest.approx(expected, abs=0.3)
    assert m["settle_s"] == pytest.approx(4 / (zeta * wn), rel=0.25)
    assert m["settled"] and m["swings"] == 2 and abs(m["error"]) < 1e-3


def test_step_metrics_flag_a_response_that_has_not_settled():
    t = np.arange(0, 0.1, 1e-3)
    assert step_metrics(1e-3, 1 - np.exp(-t / 0.2), 0.0, 1.0)["settled"] is False


def test_an_integrating_loop_resting_short_of_its_setpoint_has_not_settled():
    t = np.arange(0, 0.5, 1e-3)
    y = 0.9 * (1 - np.exp(-t / 0.01))  # flat but 10 % short: the slow tail of a weak integrator
    assert step_metrics(1e-3, y, 0.0, 1.0)["settled"] is True
    assert step_metrics(1e-3, y, 0.0, 1.0, on_target=True)["settled"] is False


SQUARE = {"roles": {"ref": "r", "fb": "y", "out": "u"}, "dt": 1e-3, "ts": 1e-3, "open": False}


def test_a_step_smaller_than_the_scatter_between_periods_is_not_measured():
    r = np.tile(np.r_[np.ones(100), np.zeros(100)], 4)
    climbing = np.linspace(0, 20, len(r))  # still on its way to the operating point
    meta = {**SQUARE, "at": "ref", "period_samples": 200}
    steps = analyze_square(meta, {"r": r, "y": 0.5 * r + climbing, "u": r})
    assert steps["up"] == steps["down"] == {"responded": False}


def test_a_square_on_the_output_shows_how_a_disturbance_is_ridden_out():
    m = {"ts": 1e-3, "delay": 1, "integrators": 0, "num": [2.0], "den": [0.02, 1.0]}
    g = {"kp": 1.0, "ki": 50.0}
    cl = closed_loop(m, g)
    load = np.tile(np.r_[np.ones(500), -np.ones(500)], 4)
    y = signal.lfilter(cl["load_to_fb"], cl["char"], load)
    meta = {**SQUARE, "at": "out", "period_samples": 1000}
    d = {"r": np.zeros(len(y)), "y": y, "u": load - signal.lfilter(*pid_tf(g, 1e-3)[0], y)}
    up = analyze_square(meta, d)["up"]
    assert up["recovered"] and up["peak"] > 0.3 and abs(up["offset"]) < 0.01 * up["peak"]
    assert 0.02 < up["recover_s"] < 0.3
    assert predict_fit(meta, d, m, g)[0] > 99


def test_relay_analysis_finds_the_ultimate_point():
    # relay around an integrator with delay: the plant phase is -180 deg where w * delay = 90 deg
    dt, delay, k, d = 1e-4, 0.01, 30.0, 2.0
    n, y, u, level = 6000, np.zeros(6000), np.zeros(6000), d
    for i in range(1, n):
        level = d if -y[i - 1] > 0 else -d
        u[i] = level
        y[i] = y[i - 1] + k * dt * u[max(i - int(delay / dt), 0)]
    meta = {
        "dt": dt,
        "roles": {"out": "u", "fb": "y"},
        "exp": {"relay": {"hyst": 0.0}, "hi": d, "lo": -d},
    }
    r = analyze_relay(meta, {"u": u, "y": y})
    assert r["converged"]
    assert r["tu_s"] == pytest.approx(4 * delay, rel=0.03)
    # the describing function is exact for a sine; the triangle here reads about 20 % low
    assert r["ku"] == pytest.approx(np.pi / (2 * delay) / k, rel=0.25)
    g = relay_rule(r["ku"], r["tu_s"], "pi")
    assert g["kp"] == pytest.approx(r["ku"] / 3.2)
    assert g["kp"] / g["ki"] == pytest.approx(2.2 * r["tu_s"])


@pytest.mark.parametrize(
    "pid",
    [
        {"kp": "p", "ki": "i", "kd": "d"},
        {"kp": "p", "ki": "i", "kd": "d", "reverse": True},
        {"kp": "p", "ki": "i", "kd": "d", "form": "series", "ki_has_ts": True, "kd_has_ts": True},
    ],
)
def test_firmware_conversion_round_trips(pid):
    ts, g = 1e-3, {"kp": 3.0, "ki": 120.0, "kd": 0.02}
    fw = to_firmware(g, pid, ts, unit=4.0)
    assert from_firmware(fw, pid, ts, unit=4.0) == pytest.approx(g)
    if pid.get("form") == "series":
        assert fw == pytest.approx({"p": 12.0, "i": 40.0 * ts, "d": 0.02 / 3.0 / ts})
    elif pid.get("reverse"):
        assert fw == pytest.approx({"p": -12.0, "i": -480.0, "d": -0.08})
    else:
        assert fw == pytest.approx({"p": 12.0, "i": 480.0, "d": 0.08})
