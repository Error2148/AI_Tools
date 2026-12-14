"""Discrete plant model, the PID as firmware runs it, and their closed loop.

Plant:  G(z) = z^-delay * num(w) / (w^integrators * den(w)),   w = (2/ts) (z - 1) / (z + 1).

One rational form covers lags, integrators, resonances, zeros of either sign and unstable poles.
The w-plane keeps slow and fast dynamics well conditioned at any sample rate and maps back to an
exact rational function of z. `delay` counts whole loop periods from an output to its first
effect on the feedback; 1 is the minimum a sampled loop has.
"""

from __future__ import annotations

import numpy as np


def plant_fr(m: dict, w) -> np.ndarray:
    """Frequency response at angular frequencies w (rad/s)."""
    w = np.asarray(w, float)
    v = 1j * (2 / m["ts"]) * np.tan(w * m["ts"] / 2)
    lag = np.exp(-1j * w * m["ts"] * m["delay"])
    return lag * np.polyval(m["num"], v) / (v ** m["integrators"] * np.polyval(m["den"], v))


def _conv_pow(base, n):
    out = np.ones(1)
    for _ in range(n):
        out = np.convolve(out, base)
    return out


def _add(p, q):
    """Sum of two polynomials in ascending powers."""
    out = np.zeros(max(len(p), len(q)))
    out[: len(p)] += p
    out[: len(q)] += q
    return out


def plant_tf(m: dict):
    """(b, a) in ascending powers of z^-1, a[0] = 1."""
    c = 2 / m["ts"]
    den_w = np.polymul(np.r_[1.0, np.zeros(m["integrators"])], m["den"])[::-1]  # ascending in w
    num_w = np.asarray(m["num"], float)[::-1]
    n = len(den_w) - 1

    def to_q(poly):  # sum p_i w^i (1 + q)^n with w = c (1 - q) / (1 + q)
        terms = [
            p * c**i * np.convolve(_conv_pow([1.0, -1.0], i), _conv_pow([1.0, 1.0], n - i))
            for i, p in enumerate(poly)
        ]
        return np.sum(terms, axis=0)

    a = to_q(den_w)
    b = np.r_[np.zeros(m["delay"]), to_q(num_w)]
    return b / a[0], a / a[0]


def pid_tf(g: dict, ts: float):
    """The PID in powers of z^-1 as two fractions: (P+I num, den), (D num, den).

    Backward-Euler integral; backward-difference derivative behind a one-pole filter d_alpha.
    """
    pi_num, pi_den = np.array([g["kp"]]), np.array([1.0])
    if g.get("ki"):
        pi_num, pi_den = (
            _add(g["kp"] * np.array([1.0, -1.0]), [g["ki"] * ts]),
            np.array([1.0, -1.0]),
        )
    d_num, d_den = np.zeros(1), np.array([1.0])
    if g.get("kd"):
        al = g.get("d_alpha", 1.0)
        d_num = g["kd"] * al / ts * np.array([1.0, -1.0])
        d_den = np.array([1.0, -(1 - al)]) if al < 1 else np.array([1.0])
    return (pi_num, pi_den), (d_num, d_den)


def pid_fr(g: dict, ts: float, w) -> np.ndarray:
    """Frequency response of the whole PID (the feedback path)."""
    q = np.exp(-1j * np.asarray(w, float) * ts)
    (pn, pd), (dn, dd) = pid_tf(g, ts)
    return _val(pn, q) / _val(pd, q) + _val(dn, q) / _val(dd, q)


def _val(p, q):
    return np.polyval(np.asarray(p)[::-1], q)


def closed_loop(m: dict, g: dict, d_on_meas: bool = False) -> dict:
    """Polynomials of the loop in powers of z^-1.

    `char` is the characteristic polynomial; the others are numerators over it:
    setpoint to feedback, setpoint to controller output, plant-input disturbance to feedback.
    """
    b, a = plant_tf(m)
    (pn, pd), (dn, dd) = pid_tf(g, m["ts"])
    fb = _add(np.convolve(pn, dd), np.convolve(dn, pd))  # feedback controller numerator
    den = np.convolve(pd, dd)
    fwd = np.convolve(pn, dd) if d_on_meas else fb  # what the setpoint sees
    return {
        "char": _add(np.convolve(a, den), np.convolve(b, fb)),
        "ref_to_fb": np.convolve(b, fwd),
        "ref_to_out": np.convolve(a, fwd),
        "load_to_fb": np.convolve(b, den),
    }


def spectral_radius(char) -> float:
    """Largest closed-loop pole magnitude; the loop is stable below 1."""
    roots = np.roots(np.trim_zeros(char, "b"))
    return float(np.abs(roots).max()) if len(roots) else 0.0


class Loop:
    """Time simulation of the loop with the PID exactly as the firmware runs it, limits included."""

    def __init__(self, m, g, limit=None, d_on_meas=False):
        self.b, self.a = plant_tf(m)
        self.g, self.ts, self.d_on_meas = g, m["ts"], d_on_meas
        self.lo, self.hi = limit or (-np.inf, np.inf)

    def run(self, r):
        g, ts, b, a = self.g, self.ts, self.b[1:], self.a[1:]
        kp, ki, kd, al = g["kp"], g.get("ki", 0.0), g.get("kd", 0.0), g.get("d_alpha", 1.0)
        up, yp = np.zeros(len(b)), np.zeros(len(a))  # past outputs and feedback, newest first
        integ = d = dv_prev = 0.0
        y, u = np.empty(len(r)), np.empty(len(r))
        for k, rk in enumerate(r):
            yk = float(b @ up - a @ yp)
            e = rk - yk
            dv = -yk if self.d_on_meas else e
            integ = min(max(integ + ki * ts * e, self.lo), self.hi)
            d += al * (kd * (dv - dv_prev) / ts - d)
            uk = min(max(kp * e + integ + d, self.lo), self.hi)
            dv_prev = dv
            if len(up):
                up = np.r_[uk, up[:-1]]
            if len(yp):
                yp = np.r_[yk, yp[:-1]]
            y[k], u[k] = yk, uk
        return y, u


def margins(loop_fr, w) -> dict:
    """Sensitivity peaks, classical margins and crossover of a loop response on a dense grid."""
    mag, ph = np.abs(loop_fr), np.unwrap(np.angle(loop_fr))
    cross = np.nonzero((mag[:-1] - 1) * (mag[1:] - 1) < 0)[0]
    band = np.floor((ph + np.pi) / (2 * np.pi))
    at180 = mag[np.nonzero(band[:-1] != band[1:])[0]]
    # a loop around an unstable plant without integral action sits on -180 deg at zero frequency
    if abs(abs(np.angle(loop_fr[0])) - np.pi) < 0.02 and abs(mag[1] / mag[0] - 1) < 1e-3:
        at180 = np.r_[at180, mag[0]]
    up, down = at180[at180 < 1], at180[at180 > 1]
    # distance to the nearest -180 deg line, whichever turn of the phase the crossover sits on
    pm = np.abs(np.degrees(ph[cross]) % 360 - 180)
    return {
        "ms": float((1 / np.abs(1 + loop_fr)).max()),
        "mt": float(np.abs(loop_fr / (1 + loop_fr)).max()),
        # the loop gain may rise by gain_up_db, or fall by gain_down_db, before instability
        "gain_up_db": float(-20 * np.log10(up.max())) if len(up) else None,
        "gain_down_db": float(20 * np.log10(down.min())) if len(down) else None,
        "pm_deg": float(pm.min()) if len(cross) else None,
        "wc_hz": float(w[cross].max() / (2 * np.pi)) if len(cross) else None,
    }


def to_firmware(g, pid, ts, unit=1.0):
    """Continuous parallel gains -> values of the firmware's gain variables.

    unit = scale of the output channel / scale of the feedback channel: the gains are in
    scaled units, the firmware multiplies raw ones. `reverse` marks firmware that computes
    feedback minus setpoint.
    """
    series = pid.get("form", "parallel") == "series"
    unit = -unit if pid.get("reverse") else unit
    out = {"kp": g["kp"] * unit}
    if pid.get("ki"):
        ki = g.get("ki", 0.0) / g["kp"] if series else g.get("ki", 0.0) * unit
        out["ki"] = ki * (ts if pid.get("ki_has_ts") else 1)
    if pid.get("kd"):
        kd = g.get("kd", 0.0) / g["kp"] if series else g.get("kd", 0.0) * unit
        out["kd"] = kd / (ts if pid.get("kd_has_ts") else 1)
    return {pid[k]: v for k, v in out.items()}


def from_firmware(values, pid, ts, unit=1.0):
    """Values of the firmware's gain variables -> continuous parallel gains."""
    series = pid.get("form", "parallel") == "series"
    unit = -unit if pid.get("reverse") else unit
    g = {"kp": values[pid["kp"]] / unit, "ki": 0.0, "kd": 0.0}
    if pid.get("ki"):
        ki = values[pid["ki"]] / (ts if pid.get("ki_has_ts") else 1)
        g["ki"] = ki * g["kp"] if series else ki / unit
    if pid.get("kd"):
        kd = values[pid["kd"]] * (ts if pid.get("kd_has_ts") else 1)
        g["kd"] = kd * g["kp"] if series else kd / unit
    if "d_alpha" in pid:
        g["d_alpha"] = pid["d_alpha"]
    return g
