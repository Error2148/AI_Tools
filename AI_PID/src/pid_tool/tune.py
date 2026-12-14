"""PID design on an identified plant: best disturbance rejection inside robustness limits."""

from __future__ import annotations

import numpy as np
from scipy.optimize import minimize
from scipy.signal import lfilter

from .analyze import step_metrics
from .model import closed_loop, margins, pid_fr, plant_fr, spectral_radius

GAINS = {"p": ("kp",), "pi": ("kp", "ki"), "pd": ("kp", "kd"), "pid": ("kp", "ki", "kd")}


def relay_rule(ku: float, tu: float, ctrl: str) -> dict:
    """Tyreus-Luyben (PI, PID) and Ziegler-Nichols (P, PD) settings from the ultimate point."""
    kp, ti, td = {
        "p": (0.5 * ku, None, 0.0),
        "pd": (0.8 * ku, None, tu / 8),
        "pi": (ku / 3.2, 2.2 * tu, 0.0),
        "pid": (ku / 2.2, 2.2 * tu, tu / 6.3),
    }[ctrl]
    return {"kp": kp, "ki": kp / ti if ti else 0.0, "kd": kp * td}


def _measured_ms(g: dict, ts: float, pts: dict) -> float:
    """Sensitivity peak on the raw measured points; the median of five neighbours decides,
    since unmodelled dynamics move several points and noise moves one."""
    order = np.argsort(pts["f"])
    s = 1 / np.abs(1 + pid_fr(g, ts, 2 * np.pi * pts["f"][order]) * pts["g"][order])
    if len(s) >= 5:
        s = np.median(np.lib.stride_tricks.sliding_window_view(s, 5), axis=1)
    return float(s.max())


def _horizon(rho: float) -> int:
    """Samples for a response to die out, from the slowest closed-loop pole."""
    return int(np.clip(40 / max(1 - rho, 1e-6), 300, 20000))


def evaluate(m: dict, g: dict, pts: dict | None = None, d_on_meas: bool = False) -> dict:
    """Robustness and unit-step performance of gains g on model m, with Ms on measured points."""
    ts = m["ts"]
    cl = closed_loop(m, g, d_on_meas)
    rho = spectral_radius(cl["char"])
    w = np.geomspace(1e-5, 0.999, 800) * np.pi / ts
    out = margins(pid_fr(g, ts, w) * plant_fr(m, w), w)
    out["stable"] = bool(rho < 1 - 1e-9)
    # rms of the controller output per unit rms of white noise on the feedback
    wn = (np.arange(256) + 0.5) / 256 * np.pi / ts
    c = pid_fr(g, ts, wn)
    out["noise_gain"] = float(np.sqrt((np.abs(c / (1 + c * plant_fr(m, wn))) ** 2).mean()))
    if pts is not None and len(pts["f"]):
        out["ms_measured"] = _measured_ms(g, ts, pts)
        wc = out["wc_hz"]
        out["crossover_measured"] = bool(wc and pts["f"].min() <= wc <= pts["f"].max())
    if out["stable"]:
        step = np.ones(_horizon(rho))
        y = lfilter(cl["ref_to_fb"], cl["char"], step)
        out.update(step_metrics(ts, y, 0.0, 1.0))
        out["u_peak_per_unit_step"] = float(
            np.abs(lfilter(cl["ref_to_out"], cl["char"], step)).max()
        )
        out["iae_load"] = float(np.abs(lfilter(cl["load_to_fb"], cl["char"], step)).sum() * ts)
    return out


def _starts(m: dict, ctrl: str, d_alpha, start: dict | None) -> list[dict]:
    """Candidate gains: the current ones plus phase-margin designs over a sweep of crossovers."""
    ts, out = m["ts"], []
    al = 1.0 if d_alpha is None else d_alpha
    sign = float(np.sign(start["kp"])) if start else 0.0
    if start and all(start.get(k, 0.0) * sign > 0 for k in GAINS[ctrl]):
        out.append(dict(start))
    for wc in np.geomspace(1e-4, 0.6, 60) * np.pi / ts:
        q = np.exp(-1j * wc * ts)
        i_fr, d_fr = ts / (1 - q), (1 - q) / ts * al / (1 - (1 - al) * q)
        for pm in (65.0, 40.0):
            want = (
                -np.exp(1j * np.radians(pm)) / plant_fr(m, [wc])[0]
            )  # controller response for that margin
            if ctrl == "p":
                cands = [{"kp": want.real}]
            elif ctrl == "pi":
                ki = want.imag / i_fr.imag
                cands = [{"kp": want.real - ki * i_fr.real, "ki": ki}]
            elif ctrl == "pd":
                kd = want.imag / d_fr.imag
                cands = [{"kp": want.real - kd * d_fr.real, "kd": kd}]
            else:
                cands = []
                for ratio in (
                    3.0,
                    8.0,
                ):  # integral time in units of 1/wc, derivative a quarter of it
                    ti = ratio / wc
                    kp = (want / (1 + i_fr / ti + d_fr * ti / 4)).real
                    cands.append({"kp": kp, "ki": kp / ti, "kd": kp * ti / 4})
            for g in cands:
                vals = np.array([g[k] for k in GAINS[ctrl]])
                # the working loop fixes the sign of the feedback; without one, either may do
                same = np.all(vals * sign > 0) if sign else np.all(vals > 0) or np.all(vals < 0)
                if np.all(np.isfinite(vals)) and same:
                    out.append(g)
    if d_alpha is not None:
        for g in out:
            if g.get("kd"):
                g["d_alpha"] = d_alpha
    return out


def design(
    m: dict,
    ctrl: str,
    pts: dict | None = None,
    start: dict | None = None,
    m_max: float = 1.4,
    overshoot: float | None = None,
    noise_limit: float | None = None,
    d_on_meas: bool = False,
    d_alpha: float | None = None,
    gain_range=None,
    u_peak: float | None = None,
    hold=None,
):
    """Gains that serve setpoint following and disturbance rejection equally, inside limits.

    Objective: IAE of the setpoint-step error plus IAE of the response to a step disturbance
    at the plant input, each divided by the best value it can reach alone under the same
    limits. Limits: closed loop stable; sensitivity peaks Ms and Mt at most m_max on the
    model; Ms on the measured points within 15 % of it; the gain crossover inside the measured
    band, so the result never rests on extrapolation; controller-output noise gain at most
    noise_limit; setpoint-step overshoot at most `overshoot` percent; gain_range(gains), the
    share of the firmware variables' range the gains take, at most 1; the controller output
    after a unit setpoint step at most u_peak in size. This is the constrained
    IAE design of Astrom & Hagglund (Advanced PID Control, 2006) and Garpinger et al.
    (J. Process Control 24, 2014), solved numerically so it holds for any plant model and any
    of P, PI, PD, PID. Returns (gains, violations) with violations = {limit: value / allowed},
    all at most 1 when the design is feasible; None when no candidate stabilises the model.

    hold(gains) lists the gain sets the firmware's variables can store next to them, nearest
    first. The result is then one of those: the nearest that meets the limits, else the one
    that misses them by the least, with `gain_resolution` added to its violations when only
    the storing is to blame.
    """
    ts, names = m["ts"], GAINS[ctrl]
    w = np.geomspace(1e-5, 0.999, 500) * np.pi / ts
    wn = (np.arange(128) + 0.5) / 128 * np.pi / ts
    gw, gn = plant_fr(m, w), plant_fr(m, wn)

    ranked = []
    for g in _starts(m, ctrl, d_alpha, start):
        rho = spectral_radius(closed_loop(m, g, d_on_meas)["char"])
        if rho < 1 - 1e-6:
            ranked.append((rho, g))
    if not ranked:
        return None
    # one horizon for the whole search, long enough for the slower half of the candidates
    step = np.ones(_horizon(float(np.median([rho for rho, _ in ranked]))))

    def violations(g, cl):
        loop = pid_fr(g, ts, w) * gw
        v = {
            "sensitivity": max(np.abs(1 / (1 + loop)).max(), np.abs(loop / (1 + loop)).max())
            / m_max
        }
        if pts is not None and len(pts["f"]):
            v["sensitivity_measured"] = _measured_ms(g, ts, pts) / (1.15 * m_max)
            mag = np.abs(loop)
            cross = w[np.nonzero((mag[:-1] - 1) * (mag[1:] - 1) < 0)[0]] / (2 * np.pi)
            wc = cross.max() if len(cross) else 0.0
            v["crossover_below_band"] = pts["f"].min() / max(wc, 1e-12)
            v["crossover_above_band"] = wc / pts["f"].max()
        if noise_limit:
            c = pid_fr(g, ts, wn)
            v["output_noise"] = float(np.sqrt((np.abs(c / (1 + c * gn)) ** 2).mean())) / noise_limit
        if overshoot is not None:
            y = lfilter(cl["ref_to_fb"], cl["char"], step)
            v["overshoot"] = y.max() / (y[-1] if y[-1] > 0 else 1.0) / (1 + overshoot / 100)
        if gain_range is not None:
            v["gain_range"] = gain_range(g)
        if u_peak is not None:
            v["output_peak"] = np.abs(lfilter(cl["ref_to_out"], cl["char"], step)).max() / u_peak
        return v

    def gains_of(x, sign, extra):
        return {**extra, **{k: sign * float(np.exp(v)) for k, v in zip(names, x, strict=True)}}

    def cost(x, sign, extra, weights):
        g = gains_of(x, sign, extra)
        cl = closed_loop(m, g, d_on_meas)
        rho = spectral_radius(cl["char"])
        if rho >= 1 - 1e-6:
            return 1e12 * rho
        iae_ref = np.abs(1 - lfilter(cl["ref_to_fb"], cl["char"], step)).sum()
        iae_load = np.abs(lfilter(cl["load_to_fb"], cl["char"], step)).sum()
        penalty = sum(max(v - 1, 0.0) ** 2 for v in violations(g, cl).values())
        return (weights[0] * iae_ref + weights[1] * iae_load) * (1 + 1e4 * penalty)

    def solve(weights, seeds):
        scored = sorted(seeds, key=lambda seed: cost(*seed, weights))
        best = None
        for x, sign, extra in scored[:4]:
            for _ in range(2):  # a restart shakes the simplex off a constraint edge
                options = {"xatol": 1e-4, "fatol": 1e-9, "maxiter": 300 * len(x)}
                res = minimize(cost, x, (sign, extra, weights), "Nelder-Mead", options=options)
                x = res.x
            if best is None or res.fun < best[0]:
                best = (res.fun, (x, sign, extra))
        return best

    seeds = [
        (
            np.log([abs(g[k]) for k in names]),
            float(np.sign(g["kp"])),
            {k: v for k, v in g.items() if k not in names},
        )
        for _, g in ranked
    ]
    ref_best, ref_seed = solve((1.0, 0.0), seeds)
    load_best, load_seed = solve((0.0, 1.0), seeds)
    _, (x, sign, extra) = solve((1 / ref_best, 1 / load_best), [ref_seed, load_seed])
    gains = {"kp": 0.0, "ki": 0.0, "kd": 0.0, **gains_of(x, sign, extra)}

    def missed(g):
        cl = closed_loop(m, g, d_on_meas)
        if spectral_radius(cl["char"]) >= 1 - 1e-6:
            return None
        return {k: float(v) for k, v in violations(g, cl).items()}

    viol = missed(gains)
    if hold is not None:
        rated = [(g, v) for g in hold(gains) for v in [missed(g)] if v]
        if not rated:
            return None
        fit = [r for r in rated if max(r[1].values()) <= 1.002]
        gains, stored = fit[0] if fit else min(rated, key=lambda r: max(r[1].values()))
        if not fit and max(viol.values()) <= 1.002:
            stored["gain_resolution"] = max(stored.values())
        viol = stored
    return gains, viol
