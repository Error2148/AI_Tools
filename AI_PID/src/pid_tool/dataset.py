"""Run storage and the periodic-signal estimators every analysis builds on."""

from __future__ import annotations

import json
import warnings
from pathlib import Path

import numpy as np
from scipy.interpolate import make_interp_spline


def save_run(session: Path, meta: dict, data: np.ndarray) -> Path:
    runs = session / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    meta["id"] = max([int(p.name[:3]) for p in runs.iterdir()], default=0) + 1
    path = runs / f"{meta['id']:03d}_{meta['loop']}_{meta['mode']}"
    path.mkdir()
    np.savetxt(
        path / "data.csv", data, delimiter=",", header=",".join(meta["channels"]), comments=""
    )
    write_json(path / "meta.json", meta)
    return path


def load_run(path: Path):
    meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # a window that tripped before its first sample is empty
        data = np.loadtxt(path / "data.csv", delimiter=",", skiprows=1, ndmin=2)
    data = data.reshape(-1, len(meta["channels"]))
    return meta, {name: data[:, i] for i, name in enumerate(meta["channels"])}


def find_runs(
    session: Path, loop: str | None = None, mode: str | None = None
) -> list[tuple[Path, dict]]:
    """(directory, meta) of every stored run in order, optionally filtered."""
    out = []
    for p in sorted((session / "runs").glob("[0-9][0-9][0-9]_*")):
        meta = json.loads((p / "meta.json").read_text(encoding="utf-8"))
        if (loop is None or meta["loop"] == loop) and (mode is None or meta["mode"] == mode):
            out.append((p, meta))
    return out


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, ensure_ascii=False, default=float), encoding="utf-8")


def periods(meta: dict, x: np.ndarray, detrend: bool = False) -> np.ndarray:
    """Steady-state periods of x, one per row; the first period (the transient) is dropped.

    `detrend` takes out a slow drift, which would otherwise leak into every harmonic: the
    parabolas through the period means follow it up to a constant. A periodic signal has
    equal period means, so only what does not repeat is removed.
    """
    n = meta["period_samples"]
    full = len(x) // n
    p = x[n : full * n].reshape(full - 1, n)
    if detrend and len(p) > 1:
        centre = (np.arange(len(p)) + 0.5) * n - 0.5
        drift = make_interp_spline(centre, p.mean(1), k=min(len(p) - 1, 2))
        p = p - drift(np.arange(p.size)).reshape(p.shape)
    return p


def frf(meta: dict, u: np.ndarray, y: np.ndarray) -> dict:
    """Plant frequency response Y/U at the excited harmonics with its relative standard deviation.

    Averaging whole periods of a periodic excitation removes leakage and, because the excitation
    is uncorrelated with the noise, keeps the estimate consistent inside a closed loop
    (Pintelon & Schoukens, System Identification: A Frequency Domain Approach, ch. 2).
    """
    up = np.fft.rfft(periods(meta, u, True), axis=1)[:, 1:]
    yp = np.fft.rfft(periods(meta, y, True), axis=1)[:, 1:]
    q = len(up)
    um, ym = up.mean(0), yp.mean(0)
    g = ym / um
    f = np.arange(1, up.shape[1] + 1) / (meta["period_samples"] * meta["dt"])
    if q < 2:
        return {"f": f, "g": g, "rel": np.full(len(f), np.nan)}
    du, dy = up - um, yp - ym

    def smooth(x):  # the noise spectrum is smooth; a few periods alone estimate it poorly per bin
        return np.convolve(np.pad(x, 5, mode="edge"), np.ones(11) / 11, mode="valid")

    var = (
        smooth((np.abs(dy) ** 2).sum(0)) / np.abs(ym) ** 2
        + smooth((np.abs(du) ** 2).sum(0)) / np.abs(um) ** 2
        - 2 * (smooth((dy * du.conj()).sum(0)) / (ym * um.conj())).real
    ) / ((q - 1) * q)
    return {"f": f, "g": g, "rel": np.sqrt(np.maximum(var, 0.0))}
