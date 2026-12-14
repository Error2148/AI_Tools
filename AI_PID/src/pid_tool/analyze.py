"""What a run shows: step metrics, relay oscillation, noise floor, prediction check."""

from __future__ import annotations

import numpy as np

from .dataset import periods
from .model import Loop, closed_loop, plant_fr, spectral_radius


def step_metrics(
    dt: float, y: np.ndarray, y0: float, target: float, band: float = 0.02, on_target: bool = False
) -> dict:
    """Metrics of one step that starts at y[0] from level y0 towards target.

    on_target: the loop integrates, so it ends on the target and has not settled short of it.
    """
    tail = max(len(y) // 10, 1)
    final = float(y[-tail:].mean())
    span = final - y0
    if abs(span) < 1e-12 or abs(span) < 0.05 * abs(target - y0):
        return {"responded": False}
    n = (y - y0) / span
    hit = np.nonzero(n >= 0.9)[0]
    outside = np.nonzero(np.abs(n - 1) > band)[0]
    settle = int(outside[-1]) + 1 if len(outside) else 0
    drift = (
        abs(float(n[-tail:].mean() - n[-2 * tail : -tail].mean())) if len(y) >= 2 * tail else 0.0
    )
    settled = settle <= len(y) - tail and drift <= band
    if on_target:
        settled = settled and abs(target - final) <= band * abs(target - y0)
    # excursions beyond the band once the target is reached: noise inside the band does not count
    after = n[np.argmax(n >= 1) :] - 1 if n.max() >= 1 else np.zeros(1)
    side = np.sign(after[np.abs(after) > band])
    swings = int((np.diff(side) != 0).sum()) + 1 if len(side) else 0
    return {
        "responded": True,
        "overshoot_pct": float(max(n.max() - 1, 0.0) * 100),
        "rise_s": float((hit[0] - np.argmax(n >= 0.1)) * dt) if len(hit) else None,
        "settle_s": settle * dt if settled else None,
        "settled": bool(settled),
        "band_pct": 100 * band,
        "error": float(target - final),
        "error_pct": float(100 * (target - final) / (target - y0)) if target != y0 else 0.0,
        "swings": swings,
    }


def disturbance_metrics(dt: float, y: np.ndarray, y0: float, band: float) -> dict:
    """How the feedback, at y0 before, rides out a step disturbance; band in feedback units."""
    tail = max(len(y) // 10, 1)
    final = float(y[-tail:].mean())
    outside = np.nonzero(np.abs(y - final) > band)[0]
    recover = int(outside[-1]) + 1 if len(outside) else 0
    recovered = recover <= len(y) - tail
    return {
        "responded": True,
        "peak": float((y - y0)[np.argmax(np.abs(y - y0))]),
        "offset": final - y0,
        "recover_s": recover * dt if recovered else None,
        "recovered": bool(recovered),
        "band": band,
    }


def analyze_square(meta: dict, d: dict, limit=None) -> dict:
    """Averaged up and down steps of a square run.

    At the setpoint: step metrics. At the controller output with the loop closed: the
    feedback's excursion after a step disturbance. Open loop: the plant's own step.
    """
    roles, dt = meta["roles"], meta["dt"]
    fb_p = periods(meta, d[roles["fb"]])
    u = periods(meta, d[roles["out"]])  # the start-up into the operating point is not the step
    y = fb_p.mean(0)
    r = periods(meta, d[roles["out" if meta["at"] == "out" else "ref"]]).mean(0)
    h, tail = len(y) // 2, max(len(y) // 20, 1)
    noise = float(np.sqrt(((fb_p - y) ** 2).mean())) if len(fb_p) > 1 else 0.0
    integrates = meta["at"] == "ref" and bool((meta.get("gains") or {}).get("ki"))
    out = {
        "noise_rms": noise,
        "out_noise_rms": float(np.sqrt(((u - u.mean(0)) ** 2).mean())) if len(u) > 1 else 0.0,
        "periods_averaged": len(fb_p),
    }
    for name, seg, y0, lvl in (
        ("up", y[:h], y[-tail:].mean(), r[h - tail : h].mean()),
        ("down", y[h:], y[h - tail : h].mean(), r[-tail:].mean()),
    ):
        # what the step does must exceed what differs from one period to the next
        if meta["at"] == "out" and not meta["open"]:
            peak = np.abs(seg - y0).max()
            if peak > 3 * noise:
                out[name] = disturbance_metrics(dt, seg, float(y0), max(0.02 * peak, 3 * noise))
                continue
        elif (span := abs(seg[-tail:].mean() - y0)) > 3 * noise:
            target = lvl if meta["at"] == "ref" else float(seg[-tail:].mean())
            band = max(0.02, 3 * noise / span)
            out[name] = step_metrics(dt, seg, float(y0), float(target), band, integrates)
            continue
        out[name] = {"responded": False}
    if limit:  # over the whole capture: one clipped sample anywhere is not linear behaviour
        edge, u = 0.005 * (limit[1] - limit[0]), d[roles["out"]]
        out["saturated_pct"] = float(100 * ((u <= limit[0] + edge) | (u >= limit[1] - edge)).mean())
    return out


def predict_fit(meta: dict, d: dict, m: dict, g: dict, d_on_meas=False):
    """Agreement (0..100) between the measured closed-loop response and the model's prediction.

    Returns (fit, predicted feedback over one period); (None, None) if the model loop is unstable.
    A setpoint square also gets the overshoot the model predicts for each step, for comparison.
    The noise left in the period average, known from the scatter between periods, is taken out
    of both error and signal, so the figure rates the model and not the data.
    """
    roles = meta["roles"]
    r = periods(meta, d[roles["ref"]]).mean(0)
    fb = periods(meta, d[roles["fb"]])
    y = fb.mean(0)
    left = ((fb - y) ** 2).sum() / (len(fb) - 1) / fb.size if len(fb) > 1 else 0.0
    k = max(round(meta["dt"] / meta["ts"]), 1)
    if spectral_radius(closed_loop(m, g, d_on_meas)["char"]) >= 1:
        return None, None
    if meta["at"] == "out":
        # the disturbance enters with the controller output: the plant model alone must turn
        # the measured plant input into the measured feedback, harmonic by harmonic
        su = np.fft.rfft(periods(meta, d[roles["out"]]).mean(0))
        w = 2 * np.pi * np.arange(1, len(su)) / (len(y) * meta["dt"])
        sim = np.fft.irfft(np.r_[0, su[1:] * plant_fr(m, w)], len(y))
    else:
        sim = Loop(m, g, d_on_meas=d_on_meas).run(np.tile(np.repeat(r - r.mean(), k), 3))[0]
        sim = sim[-len(r) * k :: k]
    sim = sim - sim.mean() + y.mean()  # the model is linear around the operating point
    error, power = ((y - sim) ** 2).mean() - left, ((y - y.mean()) ** 2).mean() - left
    if power <= left:  # the response does not stand out of the noise
        return None, sim
    return float(100 * max(0.0, 1 - np.sqrt(max(error, 0.0) / power))), sim


def analyze_relay(meta: dict, d: dict) -> dict:
    """Ultimate gain and period from a relay experiment (Astrom & Hagglund 1984)."""
    u, y = d[meta["roles"]["out"]], d[meta["roles"]["fb"]]
    mid = (u.max() + u.min()) / 2
    edges = np.nonzero((u[:-1] <= mid) & (u[1:] > mid))[0]
    if len(edges) < 6:
        return {"oscillating": False, "cycles": max(len(edges) - 1, 0)}
    edges = edges[len(edges) // 2 :]  # the first half is the build-up
    cyc = np.diff(edges)
    amp = np.array(
        [(y[a:b].max() - y[a:b].min()) / 2 for a, b in zip(edges[:-1], edges[1:], strict=True)]
    )
    a, hyst = float(amp.mean()), meta["exp"]["relay"]["hyst"]
    out = {
        "oscillating": True,
        "cycles": len(cyc),
        "tu_s": float(cyc.mean() * meta["dt"]),
        "amplitude": a,
        "converged": bool(cyc.std() / cyc.mean() < 0.1 and amp.std() / a < 0.15),
        "samples_per_cycle": float(cyc.mean()),
    }
    if a > hyst:
        sign = 1.0 if meta["exp"]["hi"] > meta["exp"]["lo"] else -1.0
        out["ku"] = float(
            sign * 4 * (u.max() - u.min()) / 2 / (np.pi * np.sqrt(a * a - hyst * hyst))
        )
    return out


def analyze_noise(meta: dict, d: dict) -> dict:
    return {name: {"mean": float(x.mean()), "std": float(x.std())} for name, x in d.items()}
