"""Fit a rational plant model to a measured frequency response and validate it on other data."""

from __future__ import annotations

import itertools

import numpy as np
from scipy.optimize import least_squares

from .dataset import frf, periods
from .model import closed_loop, plant_fr, spectral_radius

REL_MAX = 0.25  # a harmonic is used when its response is known to better than 25 %
EVIDENCE = 2.0  # an unstable pole or right-half-plane zero must cut the squared error this much


def frf_points(meta: dict, u, y) -> dict:
    """Reliable FRF points of one run: {f, g, rel}."""
    with np.errstate(divide="ignore", invalid="ignore"):
        r = frf(meta, u, y)
    # Only lines the excitation feeds are a plant response; elsewhere the periodic output is
    # nonlinear distortion and rounding. PRBS power falls to zero at 1/bit, a square has odd lines.
    k = np.arange(1, len(r["f"]) + 1)
    excited = k <= 0.85 * meta["bits"] if meta["mode"] == "prbs" else (k % 2 == 1) & (k <= 21)
    ok = np.isfinite(r["g"]) & (np.abs(r["g"]) > 0) & (r["rel"] < REL_MAX) & (r["f"] <= _fmax(meta))
    return {k: v[excited & ok] for k, v in r.items()}


def _fmax(meta: dict) -> float:
    """Highest trustworthy frequency: sampled slower than the loop runs, the top is aliased."""
    return 0.5 / meta["dt"] * (1.0 if meta["dt"] <= meta["ts"] * 1.01 else 0.4)


def _rational(s, target, wt, n, m):
    """B(s)/A(s) through target with A monic of degree n: Sanathanan-Koerner iteration.

    Each pass is a linear least-squares problem weighted by the previous denominator, which
    turns the equation error into the relative response error. Returns ascending coefficients.
    """
    den = np.ones(len(s))
    powers = s[:, None] ** np.arange(max(n, m) + 1)
    for _ in range(12):
        wgt = (wt / (np.abs(target) * den))[:, None]
        lhs = np.hstack([powers[:, : m + 1], -target[:, None] * powers[:, :n]]) * wgt
        rhs = target * powers[:, n] * wgt[:, 0]
        x = np.linalg.lstsq(np.r_[lhs.real, lhs.imag], np.r_[rhs.real, rhs.imag], rcond=None)[0]
        b, a = x[: m + 1], np.r_[x[m + 1 :], 1.0]
        den = np.abs(powers[:, : n + 1] @ a)
    return b, a


def _cost(x, s, target, wt, m):
    """Residuals of the complex log ratio measured/model: relative magnitude and phase error."""
    b, a = x[: m + 1], np.r_[x[m + 1 :], 1.0]
    model = np.polyval(b[::-1], s) / np.polyval(a[::-1], s)
    with np.errstate(divide="ignore", invalid="ignore"):
        d = np.log(target / model)
    d = np.where(np.isfinite(d), d, 50.0)
    return np.r_[d.real * wt, d.imag * wt]


def fit_models(pts: dict, ts: float, max_poles: int = 5, max_zeros: int = 4) -> list[dict]:
    """Plant models of every structure up to the given order, best first.

    Structure = whole-sample delay, number of integrators, pole and zero counts. Each is fitted
    in the w-plane, scored by BIC on relative response error (confidence-weighted, equal weight
    per decade), and the lowest wins. Rules that keep the model honest about what was measured:
    no zero below the band, an unstable pole only inside it, no pole next to a zero, and an
    unstable pole or right-half-plane zero inside the band only on strong evidence, since a
    spurious one would change what stabilises the loop.
    """
    w, gm = 2 * np.pi * pts["f"], pts["g"]
    wt = 1 / (pts["rel"] + 0.03) / np.sqrt(pts["f"])
    wt = wt / np.sqrt((wt**2).sum())
    z = np.exp(1j * w * ts)
    v = (2 / ts) * np.tan(w * ts / 2)
    v0 = float(np.exp(np.log(v).mean()))  # frequency scale for conditioning
    s = 1j * v / v0
    # the phase slope bounds the delay: lags only add to it
    ph = np.unwrap(np.angle(gm))
    slope = max(-(ph[-1] - ph[0]) / (w[-1] - w[0]), 0.0) if len(w) > 1 else 0.0
    delays = range(min(max(int(slope / ts) + 2, 2), 60) + 1)
    n_res = 2 * len(w)

    out = []
    for integ, n in itertools.product(range(3), range(max_poles + 1)):
        for m in range(min(n + integ, max_zeros) + 1):
            best = None
            for d in delays:
                target = gm * z ** (1 + d) * (1j * v) ** integ
                b, a = _rational(s, target, wt, n, m)
                x0 = np.r_[b, a[:-1]]
                cost = float((_cost(x0, s, target, wt, m) ** 2).sum())
                if best is None or cost < best[0]:
                    best = (cost, d, x0, target)
            cost, d, x0, target = best
            sol = least_squares(_cost, x0, args=(s, target, wt, m), x_scale="jac")
            if 2 * sol.cost < cost:
                cost, x0 = 2 * sol.cost, sol.x
            b, a = x0[: m + 1], np.r_[x0[m + 1 :], 1.0]
            # back to rad/s: multiply numerator and denominator by v0^n
            num = [float(b[j] * v0 ** (n - j)) for j in range(m, -1, -1)]
            den = [float(a[j] * v0 ** (n - j)) for j in range(n, -1, -1)]
            poles, zeros = np.roots(den), np.roots(num)
            unstable = poles[poles.real > 0]
            if (np.abs(np.r_[unstable, zeros]) < v.min() / 2).any() or (
                np.abs(unstable) > v.max()
            ).any():
                continue
            # a pole next to a zero cancels: the structure has more terms than the data supports
            gaps = np.abs(poles[:, None] - zeros[None, :])
            if gaps.size and (gaps < 0.3 * np.maximum(np.abs(poles[:, None]), np.abs(zeros))).any():
                continue
            out.append(
                {
                    "ts": ts,
                    "delay": int(1 + d),
                    "integrators": integ,
                    "num": num,
                    "den": den,
                    "unstable_poles": len(unstable),
                    # above the band a right-half-plane zero is only a fraction of a sample of delay
                    "rhp_zeros": int(((zeros.real > 0) & (np.abs(zeros) <= v.max())).sum()),
                    "rms_error": float(np.sqrt(cost)),
                    "bic": float(n_res * np.log(cost / n_res) + (n + m + 2) * np.log(n_res)),
                }
            )
    out.sort(key=lambda mdl: mdl["bic"])
    plain = [mdl for mdl in out if not mdl["unstable_poles"] and not mdl["rhp_zeros"]]
    if (
        plain
        and plain[0] is not out[0]
        and plain[0]["rms_error"] ** 2 < EVIDENCE * out[0]["rms_error"] ** 2
    ):
        out.remove(plain[0])
        out.insert(0, plain[0])
    return out


def consistent(m: dict, gains: dict | None, d_on_meas: bool = False) -> bool:
    """Whether the model agrees with the fact that its experiment ran stably.

    A closed-loop run (gains given) was stable, so the model closed with those gains must be
    stable; an open-loop run (gains None) only works on a plant without unstable poles.
    """
    if gains is None:
        return not m["unstable_poles"]
    return spectral_radius(closed_loop(m, gains, d_on_meas)["char"]) < 1


def describe(m: dict) -> dict:
    """The model in engineering terms: gain, lags, resonances, zeros, delay."""
    poles, zeros = np.roots(m["den"]), np.roots(m["num"])
    real = poles[np.abs(poles.imag) <= 1e-9 * np.abs(poles)].real
    pairs = poles[poles.imag > 1e-9 * np.abs(poles)]
    return {
        "gain": float(np.polyval(m["num"], 0) / np.polyval(m["den"], 0)),
        "integrators": m["integrators"],
        "delay_s": (m["delay"] - 1) * m["ts"],
        "lags_s": sorted((float(-1 / p) for p in real if p < 0), reverse=True),
        "unstable_poles_rad_s": sorted(float(p) for p in real if p > 0),
        "resonances": [
            {"hz": float(abs(p) / (2 * np.pi)), "damping": float(-p.real / abs(p))} for p in pairs
        ],
        "zeros_rad_s": [[float(q.real), float(q.imag)] for q in zeros if q.imag >= 0],
    }


def fit_percent(m: dict, meta: dict, u, y, band=None) -> tuple[float, float | None]:
    """How well the model reproduces the measured periodic output from the measured input, 0..100.

    Works harmonic by harmonic on the steady-state periods, so integrating and unstable plants
    need no special handling and nothing depends on the controller. `band` (Hz) restricts the
    comparison to the frequencies the model was identified on. The noise power, known from the
    scatter between periods, is taken out of both error and signal, so the figure rates the
    model and not the data. Also returns the signal share of the data, 0..100 (None with one
    period): low means the data cannot judge any model.
    """
    yp = np.fft.rfft(periods(meta, y, True), axis=1)
    su, sy = np.fft.rfft(periods(meta, u, True).mean(0)), yp.mean(0)
    f = np.arange(len(su)) / (meta["period_samples"] * meta["dt"])
    keep = (f > 0) & (f <= _fmax(meta))
    if band is not None:
        keep &= (f >= band[0] * 0.999) & (f <= band[1] * 1.001)
    ref = (np.abs(sy[keep]) ** 2).sum()
    if ref == 0:
        return 0.0, 0.0
    err = (np.abs(sy[keep] - su[keep] * plant_fr(m, 2 * np.pi * f[keep])) ** 2).sum()
    if len(yp) < 2:
        return float(100 * max(0.0, 1 - np.sqrt(err / ref))), None
    noise = (np.abs(yp - sy) ** 2).sum(0)[keep].sum() / (len(yp) * (len(yp) - 1))
    if noise >= ref:
        return 0.0, 0.0
    fit = 100 * max(0.0, 1 - np.sqrt(max(err - noise, 0.0) / (ref - noise)))
    return float(fit), float(100 * (1 - np.sqrt(noise / ref)))
