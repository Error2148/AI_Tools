"""pid-tool: every command prints one JSON object on stdout."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import traceback
from pathlib import Path

import numpy as np

from . import __version__
from .analyze import analyze_noise, analyze_relay, analyze_square, predict_fit, step_metrics
from .dataset import find_runs, load_run, periods, save_run, write_json
from .identify import consistent, describe, fit_models, fit_percent, frf_points
from .model import Loop, from_firmware, plant_fr, to_firmware
from .tune import design, evaluate, relay_rule

FIT_GATE = 80.0  # a model must reproduce an independent step this well before it yields gains


class ToolError(Exception):
    def __init__(self, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}


def _clean(x):
    """JSON-safe copy with floats cut to 5 significant digits."""
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple, np.ndarray)):
        return [_clean(v) for v in x]
    if isinstance(x, (bool, np.bool_)):
        return bool(x)
    if isinstance(x, (float, np.floating)):
        return float(f"{x:.5g}") if math.isfinite(x) else None
    if isinstance(x, np.integer):
        return int(x)
    return x


def _project(a) -> tuple[Path, dict, dict]:
    session = Path(a.dir)
    file = session / "project.json"
    if not file.is_file():
        raise ToolError("no_project", f"{file} not found; write it first (references/project.md)")
    state_file = session / "state.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
    for key in ("committed", "tuned", "firmware", "evaluated"):
        state.setdefault(key, {})
    state.setdefault("int_params", {})
    return session, json.loads(file.read_text(encoding="utf-8")), state


def _save(session: Path, changes: dict) -> None:
    """Merge one command's results into state.json; another command may have written since."""
    file = session / "state.json"
    state = json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    for section, part in changes.items():
        state.setdefault(section, {}).update(part)
    write_json(file, state)


def _loop(project: dict, name: str) -> tuple[dict, str]:
    if name not in project["loops"]:
        raise ToolError(
            "bad_args", f"unknown loop {name!r}; project.json has {list(project['loops'])}"
        )
    loop = project["loops"][name]
    pid = loop["pid"]
    return loop, "p" + ("i" if pid.get("ki") else "") + ("d" if pid.get("kd") else "")


def _gains(text: str | None) -> dict | None:
    if not text:
        return None
    try:
        g = {k.strip(): float(v) for k, v in (item.split("=") for item in text.split(","))}
    except ValueError:
        raise ToolError("bad_args", "--gains expects kp=..,ki=..,kd=..") from None
    if "kp" not in g or set(g) - {"kp", "ki", "kd"}:
        raise ToolError("bad_args", "--gains expects kp=..,ki=..,kd=..")
    return {"kp": g["kp"], "ki": g.get("ki", 0.0), "kd": g.get("kd", 0.0)}


def _model(session: Path, name: str) -> dict | None:
    file = session / "models" / f"{name}.json"
    return json.loads(file.read_text(encoding="utf-8")) if file.is_file() else None


def _model_points(model: dict) -> dict:
    p = model["points"]
    return {"f": np.array(p["f"]), "g": np.array(p["re"]) + 1j * np.array(p["im"])}


def _with_alpha(g: dict, pid: dict) -> dict:
    return {**g, "d_alpha": pid["d_alpha"]} if "d_alpha" in pid and g.get("kd") else g


def _unit(project: dict, loop: dict) -> float:
    s = project.get("scales", {})
    return s.get(loop["out"], 1) / s.get(loop["fb"], 1)


def _raw(values: dict, project: dict) -> dict:
    """Numbers as stored in the firmware variables (the probe API takes them divided by scale)."""
    return {k: v * project.get("scales", {}).get(k, 1) for k, v in values.items()}


def _stored(values: dict, project: dict, state: dict) -> dict:
    """Values as the firmware holds them: an integer variable keeps a whole raw number in range."""
    s, room = project.get("scales", {}), state["int_params"]
    return {
        k: min(max(round(v * s.get(k, 1)), -room[k]), room[k]) / s.get(k, 1) if k in room else v
        for k, v in values.items()
    }


def _storable(values: dict, project: dict, state: dict) -> list[dict]:
    """Value sets the firmware can hold next to these, nearest first: an integer variable keeps
    the whole raw number below or the one above."""
    s, room = project.get("scales", {}), state["int_params"]
    sets = [({}, 0.0)]
    for k, v in values.items():
        raw = v * s.get(k, 1)
        whole = sorted({float(np.floor(raw)), float(np.ceil(raw))}) if k in room else [raw]
        sets = [
            ({**done, k: w / s.get(k, 1)}, far + abs(w - raw)) for done, far in sets for w in whole
        ]
    return [done for done, _ in sorted(sets, key=lambda item: item[1])]


def cmd_info(a) -> dict:
    from .probe import open_probe

    _, project, _ = _project(a)
    with open_probe(project["link"], project.get("scales")) as p:
        info, params, measured = p.info, p.params(), p.tick_hz_measured(1.0)
    chans, names = [c["name"] for c in info["channels"]], list(params)
    problems = []
    if abs(measured / info["tick_hz"] - 1) > 0.05:
        problems.append(
            f"firmware declares {info['tick_hz']:.6g} ticks/s but {measured:.6g} were counted: "
            "fix the value passed to pid_probe_init, every time constant scales with it"
        )
    for name, loop in project["loops"].items():
        for key in ("ref", "fb", "out"):
            if loop[key] not in chans:
                problems.append(f"loop {name}: {key} channel {loop[key]!r} is not registered")
        used = [loop["pid"].get(k) for k in ("kp", "ki", "kd")] + list(loop.get("setup", {}))
        problems += [
            f"loop {name}: param {n!r} is not registered" for n in used if n and n not in names
        ]
        if loop.get("guard", {}).get("ch") not in chans:
            problems.append(f"loop {name}: guard channel missing or not registered")
    return {
        "summary": "probe reachable" + (f", {len(problems)} problem(s)" if problems else ""),
        "details": {**info, "tick_hz_measured": measured, "params": params, "problems": problems},
    }


def cmd_run(a) -> dict:
    from .probe import open_probe
    from .report import plot_bode, plot_time

    session, project, state = _project(a)
    loop, _ = _loop(project, a.loop)
    scales, pid = project.get("scales", {}), loop["pid"]
    if "guard" not in loop:
        raise ToolError("no_guard", f"loop {a.loop} has no guard in project.json")
    at = "out" if a.open else a.at
    if a.exc == "relay":
        at, a.open = "out", True
    if a.exc != "none" and (a.hi is None or a.lo is None):
        raise ToolError("bad_args", "--hi and --lo are required")
    channels = list(
        dict.fromkeys(
            [loop["ref"], loop["fb"], loop["out"], *(a.also.split(",") if a.also else [])]
        )
    )

    with open_probe(project["link"], scales) as probe:
        info = probe.info
        base = max(round(info["tick_hz"] / loop["rate_hz"]), 1)
        ts = base / info["tick_hz"]
        room = info["buf_words"] // len(channels)
        exp = {
            "mode": a.exc,
            "point": loop["out_point" if at == "out" else "ref_point"],
            "replace": bool(a.open),
            "hi": a.hi or 0.0,
            "lo": a.lo or 0.0,
            "scale": scales.get(loop["out" if at == "out" else "ref"], 1),
            "channels": channels,
            "guard": loop["guard"],
        }
        if a.exc == "prbs":
            bit = max(round((a.bit or 2 * ts) / ts), 1)
            need = a.periods * (2**a.order - 1) * bit
            if a.periods < 3:
                raise ToolError(
                    "bad_args", "prbs needs --periods >= 3: one settles, two measure the noise"
                )
            if need > room:
                raise ToolError(
                    "window_too_long",
                    f"{need} samples needed, the buffer holds {room}: lower --order or --periods, "
                    "shorten --bit, or enlarge PID_PROBE_BUF_WORDS",
                )
            k, span = 1, None
            exp.update(period_s=bit * ts, prbs_order=a.order, periods=a.periods)
        elif a.exc == "square":
            if not a.period:
                raise ToolError("bad_args", "square needs --period (seconds, one full cycle)")
            span = a.periods * a.period
            exp.update(period_s=a.period, periods=a.periods)
        else:
            if not a.duration:
                raise ToolError("bad_args", f"{a.exc} needs --duration")
            span = a.duration
            exp["duration_s"] = a.duration
            if a.exc == "relay":
                if a.hyst is None:
                    raise ToolError(
                        "bad_args", "relay needs --hyst (about 3x the feedback noise std)"
                    )
                exp["relay"] = {"ref": loop["ref"], "fb": loop["fb"], "hyst": a.hyst}
        if span is not None:
            k = max(math.ceil(span / ts / room), 1)
        settle = a.settle
        if settle is None and a.exc != "none":
            # Default: twice the settle time of the loop's last setpoint step; one that did not
            # settle took at least its half period.
            last = [
                (p, m)
                for p, m in find_runs(session, a.loop, "square")
                if m["state"] == "done" and m["at"] == "ref"
            ][-1:]
            for p, m in last:
                steps = json.loads((p / "analysis.json").read_text(encoding="utf-8"))
                half = m["period_samples"] * m["dt"] / 2
                settle = 2 * max(
                    (
                        (steps[s]["settle_s"] if steps[s]["settled"] else half)
                        for s in ("up", "down")
                        if steps[s]["responded"]
                    ),
                    default=0.0,
                )
        exp["decim"], exp["settle_s"] = base * k, settle or 0.0

        params = dict(loop.get("setup", {}))
        for name, other in project["loops"].items():
            if name != a.loop and name in state["committed"]:
                g = state["committed"][name]
                params.update(
                    to_firmware(g, other["pid"], 1 / other["rate_hz"], _unit(project, other))
                )
        gains = _gains(a.gains) or (
            state["tuned"].get(a.loop) if a.tuned else state["committed"].get(a.loop)
        )
        if a.tuned and not gains:
            raise ToolError("bad_args", f"no tune result stored for loop {a.loop}")
        if gains:
            params.update(to_firmware(gains, pid, ts, _unit(project, loop)))
        # integer params and the largest raw value each can hold (types: probe._BITS)
        state["int_params"] = {
            e["name"]: 2 ** ((0, 31, 32, 15, 16, 7, 8)[e["type"]]) - 1
            for e in info["params"]
            if e["type"]
        }
        exp["params"] = params = _stored(params, project, state)
        res = probe.run(exp)

    _save(session, {"int_params": state["int_params"]})
    current = {**res["params_before"], **params}
    meta = {
        "loop": a.loop,
        "mode": a.exc,
        "at": at,
        "open": bool(a.open),
        "state": res["state"],
        "dt": res["dt"],
        "ts": ts,
        "period_samples": res["period_samples"],
        "periods": res["periods"],
        "bits": 2**a.order - 1,
        "channels": res["channels"],
        "roles": {k: loop[k] for k in ("ref", "fb", "out")},
        "exp": res["exp"],
        "gains": from_firmware(current, pid, ts, _unit(project, loop))
        if pid["kp"] in current
        else None,
        "params": params,
        "trip": res["trip"],
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    path = save_run(session, meta, res["data"])
    d = {name: res["data"][:, i] for i, name in enumerate(res["channels"])}
    t = np.arange(len(res["data"])) * res["dt"]
    r, y, u = d[loop["ref"]], d[loop["fb"]], d[loop["out"]]
    title = f"run {meta['id']} {a.loop} {a.exc}"
    hints, an = [], {}
    for name in _inner_loops(project, loop):
        limit = state["evaluated"].get(name, {}).get("step_limit")
        if limit and np.abs(np.diff(u)).max() > limit:
            hints.append(
                f"{loop['out']} jumps by up to {np.abs(np.diff(u)).max():.4g}, but inner loop "
                f"{name} follows only {limit:.4g} without saturating: lower the amplitude, "
                "the plant seen from here is not linear above that"
            )

    if res["state"] != "done":
        an = {"trip": res["trip"]}
        plot_time(path / "plot.png", t, {loop["ref"]: r, loop["fb"]: y}, {loop["out"]: u}, title)
        if res["trip"] and not len(t):
            hints.append(
                f"{loop['guard']['ch']} read {res['trip']['value']:.4g}, outside the guard, "
                "before the first sample: the system was not at its start condition, or left "
                "the guard while settling. Bring it back before the next run"
            )
        else:
            hints.append(
                "the window ended early and the firmware restored its own gains; data is partial"
            )
    elif a.exc == "square":
        an = analyze_square(meta, d, loop.get("out_limit"))
        top = {loop["ref"]: periods(meta, r).mean(0), loop["fb"]: periods(meta, y).mean(0)}
        model, retake = _model(session, a.loop), ""
        if k > 1:
            hints.append(
                f"the window is longer than the buffer holds at full rate, so one sample in "
                f"{k} was recorded (dt {res['dt']:.4g} s): a peak or a clipped output between "
                f"them is not seen. Up to {room * ts:.4g} s fit at full rate"
            )
        if model and model["valid"] and meta["gains"] and not a.open:
            retake = (
                f"the plant differs at this amplitude or at these gains (this run moved "
                f"{loop['fb']} over {np.ptp(top[loop['fb']]):.3g}, the model's prbs run over "
                f"{model['fb_swing']['fit']:.3g}): take a prbs run that moves {loop['fb']} as "
                "far as this one, with these gains, then identify and tune again"
            )
            g = _with_alpha(meta["gains"], pid)
            an["predicted_fit_pct"], sim = predict_fit(
                meta, d, model, g, pid.get("d_on_meas", False)
            )
            if sim is not None:
                top["predicted " + loop["fb"]] = sim
            if sim is not None and at == "ref":
                rows = len(y) // meta["period_samples"]
                ideal = analyze_square(meta, {**d, loop["fb"]: np.tile(sim, rows)})
                for name in ("up", "down"):
                    if an[name]["responded"] and ideal[name]["responded"]:
                        an[name]["predicted_overshoot_pct"] = ideal[name]["overshoot_pct"]
        if an.get("saturated_pct", 0) > 2:
            hints.append(
                "controller output saturates: metrics and predicted_fit_pct are not linear "
                "behaviour, repeat with a smaller step "
                "(tune reports largest_step_without_saturation)"
            )
        elif (an.get("predicted_fit_pct") or 100) < FIT_GATE:
            hints.append(f"measured response departs from the model's prediction; {retake}")
        else:
            for name in ("up", "down"):
                step = an[name]
                over = step.get("overshoot_pct", 0) - step.get("predicted_overshoot_pct", 1e9)
                if over > max(5.0, 2 * step.get("band_pct", 0)):
                    hints.append(
                        f"{name} step overshoots {step['overshoot_pct']:.0f} % where the model "
                        f"predicts {step['predicted_overshoot_pct']:.0f} %; {retake}"
                    )
                    break
        for name in ("up", "down"):
            step = an[name]
            if not step["responded"]:
                hints.append(
                    f"no repeatable {name} step: {loop['fb']} changes less than the periods "
                    f"differ from each other (noise_rms {an['noise_rms']:.4g}). Either the loop "
                    "was not yet periodic (lengthen --settle and --period: a slow loop needs "
                    "several settling times), a slow disturbance acts on it, or the step is "
                    "too small"
                )
            elif "peak" in step:
                if not step["recovered"]:
                    hints.append(
                        f"{name} disturbance not ridden out inside the half period: "
                        "lengthen --period"
                    )
            elif not step["settled"]:
                short = f", {abs(step['error_pct']):.0f} % away from the setpoint"
                hints.append(
                    f"{name} step not settled when the half period ends"
                    f"{short if at == 'ref' else ''}: lengthen --period. Until then "
                    "overshoot_pct is measured from where the half period ended"
                )
            elif (step.get("rise_s") or 1) <= 2 * res["dt"] and res["dt"] > 1.5 * ts:
                hints.append(
                    f"{name} step rises within 2 samples of this window: "
                    "shorten --period for time resolution"
                )
            elif step.get("band_pct", 0) > 10:
                hints.append(
                    f"{name} step: the periods differ so much that settling is judged within "
                    f"±{step['band_pct']:.0f} % of the step, so settle_s and overshoot_pct are "
                    "coarse: more --periods average it out, a larger step helps only while "
                    "the output and the inner loop have room for it"
                )
        tp = np.arange(meta["period_samples"]) * res["dt"]
        plot_time(
            path / "plot.png",
            tp,
            top,
            {loop["out"]: periods(meta, u).mean(0)},
            title + " (period average)",
        )
    elif a.exc == "prbs":
        pts = frf_points(meta, u, y)
        an = {"reliable_points": len(pts["f"]), "period_s": meta["period_samples"] * res["dt"]}
        if len(pts["f"]):
            an["band_hz"] = [float(pts["f"].min()), float(pts["f"].max())]
            plot_bode(path / "plot.png", pts, None, title + ": plant frequency response")
        else:  # nothing to draw in frequency: show what the signals did
            plot_time(
                path / "plot.png", t, {loop["ref"]: r, loop["fb"]: y}, {loop["out"]: u}, title
            )
        yp = periods(meta, y)
        moved = float(np.abs(np.diff(yp.mean(1))).max()) if len(yp) > 1 else 0.0
        inside = float(yp.std(axis=1).mean())
        if len(pts["f"]) >= 15:
            pass
        elif moved > 0.2 * inside:
            hints.append(
                f"too few reliable frequency points: the mean of {loop['fb']} moved by up to "
                f"{moved:.3g} from one period to the next, against {inside:.3g} rms inside a "
                "period. Either the start-up was not over (lengthen --settle; after a baseline "
                "square run the default comes from its settle time), or a slow disturbance "
                "acts on the loop: raise the amplitude, and a lower --order with more --periods "
                "lets it average out"
            )
        else:
            hints.append(
                "too few reliable frequency points: raise the excitation amplitude or --periods; "
                "a longer --bit moves the excitation to lower frequencies, where a plant "
                "responds more"
            )
    elif a.exc == "relay":
        an = analyze_relay(meta, d)
        plot_time(path / "plot.png", t, {loop["ref"]: r, loop["fb"]: y}, {loop["out"]: u}, title)
        if not an["oscillating"]:
            hints.append("no sustained oscillation: raise the relay amplitude or --duration")
        elif not an["converged"]:
            hints.append("oscillation not yet steady: lengthen --duration")
        elif an["samples_per_cycle"] < 12:
            hints.append("fewer than 12 samples per cycle: ultimate period poorly resolved")
    else:
        an = analyze_noise(meta, d)
        plot_time(path / "plot.png", t, {loop["ref"]: r, loop["fb"]: y}, {loop["out"]: u}, title)
    write_json(path / "analysis.json", _clean(an))
    return {
        "summary": f"run {meta['id']} {res['state']}"
        + ("" if res["state"] == "done" else ": the window ended early, no result"),
        "details": {
            "run": meta["id"],
            "state": res["state"],
            "dir": str(path),
            "plot": str(path / "plot.png"),
            "samples": len(t),
            "dt": res["dt"],
            "gains": meta["gains"],
            # the raw numbers this loop's gain variables held during the window
            "firmware": _raw({k: current[k] for k in pid.values() if k in current}, project),
            "analysis": an,
            "hints": hints,
        },
    }


def _run_path(session: Path, run_id: int) -> Path:
    found = list((session / "runs").glob(f"{run_id:03d}_*"))
    if not found:
        raise ToolError("bad_args", f"run {run_id} not found")
    return found[0]


def cmd_identify(a) -> dict:
    from .report import plot_bode

    session, project, _ = _project(a)
    loop, _ = _loop(project, a.loop)
    if a.fit:
        fit_paths = [_run_path(session, int(i)) for i in a.fit.split(",")]
    else:
        fit_paths = [p for p, m in find_runs(session, a.loop, "prbs") if m["state"] == "done"][-1:]
    if not fit_paths:
        raise ToolError("no_data", f"no finished prbs run for loop {a.loop}")
    f, g, rel, last, ran_with = [], [], [], None, []
    for p in fit_paths:
        meta, d = load_run(p)
        if (meta["loop"], meta["mode"], meta["state"]) != (a.loop, "prbs", "done"):
            raise ToolError(
                "bad_args",
                f"--fit takes finished prbs runs of loop {a.loop}; run {meta['id']} is "
                f"{meta['loop']} {meta['mode']}, {meta['state']}",
            )
        pts = frf_points(meta, d[loop["out"]], d[loop["fb"]])
        f, g, rel = [*f, *pts["f"]], [*g, *pts["g"]], [*rel, *pts["rel"]]
        last = (meta, d)
        if meta["open"] or meta["gains"]:
            ran_with.append(None if meta["open"] else _with_alpha(meta["gains"], loop["pid"]))
    pts = {"f": np.array(f), "g": np.array(g), "rel": np.array(rel)}
    if len(f) < 15:
        raise ToolError(
            "no_data",
            f"only {len(f)} reliable frequency points: raise the excitation amplitude or --periods",
        )
    ts = last[0]["ts"]
    # each experiment ran stably: a model that says otherwise is wrong whatever its fit
    on_meas = loop["pid"].get("d_on_meas", False)
    models = [m for m in fit_models(pts, ts) if all(consistent(m, g, on_meas) for g in ran_with)]
    if not models:
        raise ToolError(
            "no_data",
            "no model both fits the measured band and agrees with the loop having run stably: "
            "add a second prbs run at another --bit or amplitude and pool both with --fit",
        )
    best = models[0]
    est_fit = fit_percent(best, last[0], last[1][loop["out"]], last[1][loop["fb"]])[0]
    band = [float(pts["f"].min()), float(pts["f"].max())]

    if a.validate:
        val_paths = [_run_path(session, a.validate)]
    else:
        # The square whose period is closest to the PRBS period shares most of its band.
        span = last[0]["period_samples"] * last[0]["dt"]
        squares = [(p, m) for p, m in find_runs(session, a.loop, "square") if m["state"] == "done"]
        squares.sort(
            key=lambda pm: (
                abs(math.log(pm[1]["period_samples"] * pm[1]["dt"] / span)),
                -pm[1]["id"],
            )
        )
        val_paths = [p for p, _ in squares[:1]]
    val_fit, hints = None, []
    fb = loop["fb"]
    # how far each run moved the feedback: a model only speaks for the range it was taken in
    fb_swing = {"fit": float(np.ptp(periods(last[0], last[1][fb]).mean(0))), "validation": None}
    if val_paths:
        vmeta, vd = load_run(val_paths[0])
        if vmeta["loop"] != a.loop or vmeta["state"] != "done" or vmeta["mode"] == "relay":
            raise ToolError(
                "bad_args",
                f"--validate takes a finished square or prbs run of loop {a.loop}; run "
                f"{vmeta['id']} is {vmeta['loop']} {vmeta['mode']}, {vmeta['state']}",
            )
        val_fit, signal = fit_percent(best, vmeta, vd[loop["out"]], vd[fb], band)
        swing, fitted = float(np.ptp(periods(vmeta, vd[fb]).mean(0))), fb_swing["fit"]
        fb_swing["validation"] = swing
        if signal is not None and signal < 50:
            val_fit = None
            hints.append(
                f"the validation run has too little signal inside the identified band "
                f"{band[0]:.3g}-{band[1]:.3g} Hz to judge the model: run a square with "
                f"--period {span:.3g} (it need not settle), then identify again"
            )
        elif val_fit < FIT_GATE:
            if swing > 2 * fitted:
                remedy = "repeat the validation with smaller levels or a shorter period"
            elif fitted > 2 * swing:
                remedy = "repeat the validation with larger levels"
            else:
                remedy = "repeat both nearer the amplitude the loop works at, or use relay"
            hints.append(
                f"the model does not carry over to run {vmeta['id']}, which moved {fb} over "
                f"{swing:.3g} against {fitted:.3g} in the prbs run: the plant depends on "
                f"amplitude or operating point (friction, saturation, backlash, a sign "
                f"change of speed); {remedy}"
            )
    else:
        hints.append(
            "no independent square run to validate against: "
            f"run one with --period {span:.3g}, then identify again"
        )
    valid = val_fit is not None and val_fit >= FIT_GATE
    model = {
        **best,
        "valid": valid,
        "val_fit": val_fit,
        "est_fit": est_fit,
        "fit_runs": [int(p.name[:3]) for p in fit_paths],
        "val_run": int(val_paths[0].name[:3]) if val_paths else None,
        "fb_swing": fb_swing,
        "band_hz": band,
        "points": {
            "f": pts["f"].tolist(),
            "re": pts["g"].real.tolist(),
            "im": pts["g"].imag.tolist(),
        },
    }
    write_json(session / "models" / f"{a.loop}.json", model)
    plot = session / "models" / f"{a.loop}.png"
    plot_bode(plot, pts, best, f"{a.loop}: measured plant and fitted model ({_structure(best)})")
    keys = ("unstable_poles", "rhp_zeros", "rms_error", "valid", "val_fit", "est_fit", "fb_swing")
    shown = {
        "structure": _structure(best),
        **describe(best),
        **{k: model[k] for k in (*keys, "fit_runs", "val_run", "band_hz")},
    }
    verdict = f"validation fit {val_fit:.0f}%" if val_fit is not None else "not validated"
    return {
        "summary": f"model ({_structure(best)}), {verdict}",
        "details": {
            "model": shown,
            "points": len(f),
            "alternatives": [
                {"structure": _structure(m), "bic": m["bic"], "rms_error": m["rms_error"]}
                for m in models[:5]
            ],
            "plot": str(plot),
            "hints": hints,
        },
    }


def _structure(m: dict) -> str:
    """A model's structure in words."""
    poles, zeros = len(m["den"]) - 1, len(m["num"]) - 1
    order = f"{m['integrators']} integrator(s), {poles} pole(s), {zeros} zero(s)"
    return f"{order}, delay {m['delay']} sample(s)"


def _noise(session: Path, name: str, model: dict, pid: dict) -> float | None:
    """White feedback noise that explains the controller-output noise the loop really showed.

    Taken from the latest closed-loop square or capture-only run and the gains it ran with,
    so sensor filters and separate sensors the model does not know are accounted for: the
    output noise at other gains is this figure times the model's noise gain at those gains.
    """
    for p, meta in reversed(find_runs(session, name)):
        if meta["state"] != "done" or meta["open"] or not meta["gains"]:
            continue
        an = json.loads((p / "analysis.json").read_text(encoding="utf-8"))
        if meta["mode"] == "square":
            rms = an.get("out_noise_rms")
        else:
            rms = an[meta["roles"]["out"]]["std"] if meta["mode"] == "none" else None
        ran = evaluate(model, _with_alpha(meta["gains"], pid), None, pid.get("d_on_meas", False))
        if rms and ran["stable"] and ran["noise_gain"] > 0:
            return rms / ran["noise_gain"]
    return None


def _inner_loops(project: dict, loop: dict) -> list[str]:
    """Loops whose setpoint is this loop's output: the same channel or the same injection point."""
    point = loop.get("out_point")
    return [
        name
        for name, other in project["loops"].items()
        if other is not loop
        and (other["ref"] == loop["out"] or (point is not None and other.get("ref_point") == point))
    ]


def _inner_limit(project: dict, state: dict, loop: dict) -> float | None:
    """Largest setpoint jump the committed loop inside this one follows without saturating."""
    limits = [
        state["evaluated"].get(name, {}).get("step_limit") for name in _inner_loops(project, loop)
    ]
    return min((x for x in limits if x), default=None)


def _room(limit, inner) -> float:
    """How far the output may go: to its own clamp and as far as the inner loop follows linearly."""
    return min([abs(x) for x in limit or ()] + [inner or np.inf])


def _predicted(ev: dict, limit, noise=None, inner=None) -> dict:
    keys = (
        "ms",
        "mt",
        "ms_measured",
        "crossover_measured",
        "gain_up_db",
        "gain_down_db",
        "pm_deg",
        "wc_hz",
        "overshoot_pct",
        "rise_s",
        "settle_s",
        "iae_load",
    )
    out = {k: ev.get(k) for k in keys}
    room = _room(limit, inner)
    if np.isfinite(room) and ev.get("u_peak_per_unit_step"):
        out["largest_step_without_saturation"] = room / ev["u_peak_per_unit_step"]
    if limit and noise:
        out["output_noise_pct"] = 100 * ev["noise_gain"] * noise / ((limit[1] - limit[0]) / 2)
    return out


# what to do about the limit a design misses by the most
ADVICE = {
    "sensitivity": "this controller structure cannot reach the robustness limit on this plant: "
    "raise --ms, or the loop needs a term the firmware lacks (see the model's delay and poles)",
    "sensitivity_measured": "the measured points leave less margin than the model: dynamics the "
    "model misses; identify again with more data, or raise --ms",
    "crossover_below_band": "a robust loop would cross over below the measured band: repeat the "
    "prbs with a longer --bit and pool both runs with identify --fit",
    "crossover_above_band": "the loop could cross over above the measured band: repeat the prbs "
    "with the shortest --bit (2 loop periods) at a higher amplitude",
    "output_noise": "the noise already seen on the controller output would grow beyond 10 % of "
    "its range: filter the feedback or the derivative in the firmware, or accept a slower loop",
    "overshoot": "the overshoot cap cannot be met together with the other limits: "
    "raise --overshoot or --ms",
    "gain_range": "no gains that fit the firmware's integer gain variables meet the limits: "
    "the variables need a coarser fixed-point scale",
    "output_peak": "no gains inside the other limits keep the output in its range for a setpoint "
    "step of --step: lower --step, or ramp the setpoint in the firmware and tune without it",
    "gain_resolution": "the firmware's integer gain variables cannot hold gains that meet the "
    "limits (details.missed names what their nearest values miss): the variables need a finer "
    "fixed-point scale",
}
OUTPUT_NOISE_SHARE = 0.1  # feedback noise may move the output by this share of half its range


def cmd_tune(a) -> dict:
    session, project, state = _project(a)
    loop, ctrl = _loop(project, a.loop)
    pid = loop["pid"]
    model = _model(session, a.loop)
    hints = []
    if a.relay:
        if a.step:
            raise ToolError(
                "bad_args",
                "--step limits the design on a model, and a relay tune has fixed settings: "
                "leave it out and see what they follow in predicted",
            )
        meta, d = load_run(_run_path(session, a.relay))
        rel = analyze_relay(meta, d)
        if not rel.get("converged") or "ku" not in rel:
            raise ToolError("no_data", "that relay run has no steady oscillation to tune from", rel)
        gains, source, ts = relay_rule(rel["ku"], rel["tu_s"], ctrl), "relay", meta["ts"]
        details = {"ultimate": rel}
        if model and model["valid"]:
            ev = evaluate(
                model, _with_alpha(gains, pid), _model_points(model), pid.get("d_on_meas", False)
            )
            details["predicted"] = _predicted(
                ev, loop.get("out_limit"), None, _inner_limit(project, state, loop)
            )
    else:
        if not model:
            raise ToolError("no_model", f"no model for loop {a.loop}: run identify")
        if not model["valid"]:
            raise ToolError(
                "model_not_valid",
                f"the model failed validation (fit {model['val_fit']}, gate {FIT_GATE}): "
                "gains from it would be guesses. "
                "Collect better data or tune from a relay run (--relay RUN)",
            )
        ts, pts, limit = model["ts"], _model_points(model), loop.get("out_limit")
        on_meas = pid.get("d_on_meas", False)
        # the gains the loop last ran with: they fix the sign of the feedback
        start = state["committed"].get(a.loop) or next(
            (
                m["gains"]
                for _, m in reversed(find_runs(session, a.loop))
                if m["state"] == "done" and m["gains"] and not m["open"]
            ),
            None,
        )
        noise = _noise(session, a.loop, model, pid)
        noise_limit = (
            OUTPUT_NOISE_SHARE * (limit[1] - limit[0]) / 2 / noise if noise and limit else None
        )
        unit, inner = _unit(project, loop), _inner_limit(project, state, loop)

        try:
            cap = None if a.overshoot == "none" else float(a.overshoot)
        except ValueError:
            raise ToolError("bad_args", "--overshoot takes a percentage or 'none'") from None
        room, travel = state["int_params"], _room(limit, inner)
        if a.step and not np.isfinite(travel):
            raise ToolError(
                "bad_args",
                "--step keeps the output inside its range, and this loop has none: give the "
                "loop an out_limit in project.json",
            )
        peak = travel / abs(a.step) if a.step else None

        def gain_range(g):  # share of its integer variable's range each gain would take
            raw = _raw(to_firmware(g, pid, ts, unit), project)
            return max((abs(v) / room[k] for k, v in raw.items() if k in room), default=0.0)

        ideal = {}  # the optimum before the integer gain variables had their say

        def storable(g):  # the gain sets those variables can hold next to g, nearest first
            ideal.update(g)
            near = _storable(to_firmware(g, pid, ts, unit), project, state)
            return [{**g, **from_firmware(v, pid, ts, unit)} for v in near]

        def solve(m_max, overshoot=cap, u_peak=peak):
            return design(
                model,
                ctrl,
                pts,
                start,
                m_max,
                overshoot,
                noise_limit,
                on_meas,
                pid.get("d_alpha"),
                gain_range if room else None,
                u_peak,
                storable if room else None,
            )

        res = solve(a.ms)
        if res is None:
            raise ToolError(
                "no_design",
                f"no {ctrl.upper()} gains stabilise the identified plant: the controller lacks a "
                "term this plant needs (derivative or integral), or the model is wrong"
                + (
                    ", or the firmware's integer gain variables hold no value that does"
                    * bool(room)
                ),
            )
        gains, viol = res
        moved = [
            f"{k} {ideal[k]:.4g} -> {gains[k]:.4g}"
            for k in ("kp", "ki", "kd")
            if ideal and abs(gains[k] - ideal[k]) > 0.05 * abs(ideal[k])
        ]
        ev = evaluate(model, gains, pts, on_meas)
        worst = "gain_resolution" if "gain_resolution" in viol else max(viol, key=viol.get)
        if viol[worst] > 1.002:
            missed = {
                "missed": {k: v for k, v in viol.items() if v > 1.002},
                "closest": {"gains": gains, "predicted": _predicted(ev, limit, noise, inner)},
            }
            for other in (1.7, 2.0):  # the tightest standard level this plant allows
                alt = solve(other) if other > a.ms + 0.05 else None
                if alt and max(alt[1].values()) <= 1.002:
                    missed["feasible_ms"] = other
                    break
            can = f" (--ms {missed['feasible_ms']} can be met)" if "feasible_ms" in missed else ""
            raise ToolError("limits_not_met", ADVICE[worst] + can, missed)
        source = "design"
        binding = [k for k, v in viol.items() if v > 0.98]
        if "crossover_above_band" in binding:
            hints.append(
                f"the measured band ends at {pts['f'].max():.4g} Hz and holds the loop back: a "
                "prbs run with a shorter --bit (2 loop periods is the shortest), pooled with "
                "identify --fit, lets tune go faster"
            )
        if "crossover_below_band" in binding:
            hints.append(
                f"the measured band starts at {pts['f'].min():.4g} Hz and the loop crosses over "
                "right there: a prbs run with a longer --bit, pooled with identify --fit, "
                "shows what a slower loop would gain"
            )
        if "output_noise" in binding:
            hints.append(
                "controller output noise holds the loop back (output_noise_pct): a quieter "
                "feedback or a filtered derivative would allow more gain"
            )
        if "gain_range" in binding:
            hints.append(
                "an integer gain variable is at the end of its range and holds the loop back: "
                "a coarser fixed-point scale in the firmware would allow more gain"
            )
        if "output_peak" in binding:
            follows = inner is not None and inner <= travel
            hints.append(
                f"a setpoint step of {abs(a.step):.4g} may move the output by {travel:.4g} at "
                + (
                    f"most (what inner loop {', '.join(_inner_loops(project, loop))} follows "
                    "without saturating)"
                    if follows
                    else "most (out_limit)"
                )
                + ", and that holds the loop back: alternatives shows it without --step. A "
                "setpoint ramp in the firmware protects the output without slowing the loop"
                + ("; an inner loop tuned with a --step of its own follows more" if follows else "")
            )
        if moved:
            hints.append(
                "the firmware's integer gain variables round "
                + ", ".join(moved)
                + ": predicted describes the rounded gains; a finer fixed-point scale in the "
                "firmware removes the step"
            )
        details = {
            "predicted": _predicted(ev, limit, noise, inner),
            "limited_by": binding,
            "alternatives": [],
        }
        # what the other choices would give: more or less margin, and a limit lifted
        options = [(f"--ms {m}", m, cap, peak) for m in (1.4, 1.7, 2.0) if abs(m - a.ms) > 0.05]
        if "overshoot" in binding:
            options.append(("--overshoot none", a.ms, None, peak))
        if "output_peak" in binding:
            options.append(("without --step", a.ms, cap, None))
        for option, m_max, overshoot, u_peak in options:
            alt = solve(m_max, overshoot, u_peak)
            if alt and max(alt[1].values()) <= 1.002:
                shown = _predicted(evaluate(model, alt[0], pts, on_meas), limit, noise, inner)
                keys = ("overshoot_pct", "settle_s", "iae_load", "largest_step_without_saturation")
                details["alternatives"].append(
                    {
                        "option": option,
                        **{k: alt[0][k] for k in ("kp", "ki", "kd")},
                        **{k: shown.get(k) for k in keys},
                    }
                )
        gains = {k: gains[k] for k in ("kp", "ki", "kd")}
    _save(session, {"tuned": {a.loop: gains}})
    return {
        "summary": f"{ctrl.upper()} gains from {source}",
        "details": {
            "gains": gains,
            "firmware": _raw(to_firmware(gains, pid, ts, _unit(project, loop)), project),
            **details,
            "hints": hints,
        },
    }


def cmd_simulate(a) -> dict:
    from .report import plot_time

    session, project, state = _project(a)
    loop, _ = _loop(project, a.loop)
    pid, model = loop["pid"], _model(session, a.loop)
    if not model:
        raise ToolError("no_model", f"no model for loop {a.loop}: run identify")
    gains = _gains(a.gains) or state["tuned"].get(a.loop)
    if not gains:
        raise ToolError("bad_args", "give --gains or run tune first")
    g, ts = _with_alpha(gains, pid), model["ts"]
    ev = evaluate(model, g, _model_points(model), pid.get("d_on_meas", False))
    details = {
        "gains": gains,
        "model_valid": model["valid"],
        "predicted": _predicted(
            ev,
            loop.get("out_limit"),
            _noise(session, a.loop, model, pid),
            _inner_limit(project, state, loop),
        ),
    }
    if ev["stable"]:
        n = int(np.clip(3 * (ev.get("settle_s") or 2000 * ts) / ts, 200, 20000))
        y, u = Loop(model, g, loop.get("out_limit"), pid.get("d_on_meas", False)).run(
            np.full(n, a.step)
        )
        details["step"] = {"size": a.step, **step_metrics(ts, y, 0.0, a.step)}
        if loop.get("out_limit"):
            lo, hi = loop["out_limit"]
            details["step"]["saturated_pct"] = float(100 * ((u <= lo) | (u >= hi)).mean())
        plot = session / f"simulate_{a.loop}.png"
        plot_time(
            plot,
            np.arange(n) * ts,
            {"setpoint": np.full(n, a.step), "predicted " + loop["fb"]: y},
            {"predicted " + loop["out"]: u},
            f"{a.loop}: simulated step",
        )
        details["plot"] = str(plot)
    return {"summary": "stable" if ev["stable"] else "UNSTABLE on the model", "details": details}


def cmd_commit(a) -> dict:
    session, project, state = _project(a)
    loop, _ = _loop(project, a.loop)
    gains = _gains(a.gains) or state["tuned"].get(a.loop)
    if not gains:
        raise ToolError(
            "no_data",
            f"nothing to commit for loop {a.loop}: run tune first, or pass --gains "
            "kp=..,ki=..,kd=.. in the form tune prints under gains",
        )
    # the finished runs that used exactly these gains
    ran = [
        {"run": m["id"], "exc": m["mode"]}
        for _, m in find_runs(session, a.loop)
        if m["state"] == "done"
        and m["gains"]
        and all(abs(m["gains"][k] - gains[k]) <= 1e-3 * abs(gains[k]) for k in gains)
    ]
    ts = 1 / loop["rate_hz"]
    state["committed"][a.loop] = gains
    state["firmware"][a.loop] = _raw(
        to_firmware(gains, loop["pid"], ts, _unit(project, loop)), project
    )
    model = _model(session, a.loop)
    if model and model["valid"]:
        ev = evaluate(
            model,
            _with_alpha(gains, loop["pid"]),
            _model_points(model),
            loop["pid"].get("d_on_meas", False),
        )
        keys = ("ms", "mt", "gain_up_db", "pm_deg", "wc_hz")
        state["evaluated"][a.loop] = {k: ev.get(k) for k in keys}
        state["evaluated"][a.loop]["step_limit"] = _predicted(
            ev, loop.get("out_limit"), None, _inner_limit(project, state, loop)
        ).get("largest_step_without_saturation")
    keys = ("committed", "firmware", "evaluated")
    _save(session, {k: {a.loop: state[k][a.loop]} for k in keys if a.loop in state[k]})
    hints = []
    if not any(r["exc"] == "square" for r in ran):
        hints.append(
            "no finished square run of this loop used these gains: verify them with run "
            "--exc square --tuned (or --gains) before building the next loop on them"
        )
    return {
        "summary": f"loop {a.loop} committed; later runs of other loops apply these gains",
        "details": {
            "gains": gains,
            "firmware": state["firmware"][a.loop],
            "runs_with_these_gains": ran,
            "hints": hints,
        },
    }


def cmd_history(a) -> dict:
    session, _, state = _project(a)
    rows = []
    for p, meta in find_runs(session, a.loop):
        an = json.loads((p / "analysis.json").read_text(encoding="utf-8"))
        rows.append(
            {
                "run": meta["id"],
                "loop": meta["loop"],
                "exc": meta["mode"],
                "open": meta["open"],
                "state": meta["state"],
                "gains": meta["gains"],
                "analysis": an,
            }
        )
    return {
        "summary": f"{len(rows)} run(s)",
        "details": {"runs": rows, "committed": state["committed"], "firmware": state["firmware"]},
    }


def cmd_report(a) -> dict:
    from .report import write_report

    session, project, state = _project(a)
    return {
        "summary": "report written",
        "details": {"report": str(write_report(session, project, state))},
    }


def cmd_self_test(a) -> dict:
    """Offline check of the whole analysis chain on a simulated loop with a known plant."""
    ts, start = 1e-3, {"kp": 0.3, "ki": 10.0}
    true = {"ts": ts, "delay": 3, "integrators": 0, "num": [2.0], "den": [0.02, 1.0]}
    reg, bits = [1] * 7, []
    for _ in range(127):
        bits.append(reg[-1])
        reg = [reg[6] ^ reg[5], *reg[:-1]]
    r = np.tile(np.repeat(np.array(bits) * 2.0 - 1, 2), 5)
    y, u = Loop(true, start).run(r)
    y = y + np.random.default_rng(1).normal(0, 0.01, len(y))
    meta = {"dt": ts, "ts": ts, "period_samples": 254, "mode": "prbs", "bits": 127}
    pts = frf_points(meta, u, y)
    best = fit_models(pts, ts)[0]
    w = 2 * np.pi * pts["f"]
    error = float(np.abs(np.log(plant_fr(best, w) / plant_fr(true, w))).max())
    res = design(best, "pi", pts, start)
    on_true = evaluate(true, res[0]) if res else {"stable": False, "ms": 99.0}
    ok = error < 0.15 and res and max(res[1].values()) <= 1.002
    if not (ok and on_true["stable"] and on_true["ms"] < 1.6):
        raise ToolError(
            "self_test_failed",
            "the analysis chain did not recover the known plant",
            {"model": describe(best), "response_error": error, "on_true_plant": on_true},
        )
    return {
        "summary": "analysis chain ok",
        "details": {
            "version": __version__,
            "model": describe(best),
            "response_error": error,
            "gains": {k: res[0][k] for k in ("kp", "ki", "kd")},
            "ms_on_true_plant": on_true["ms"],
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pid-tool", description="AI-driven PID tuning")
    parser.add_argument(
        "--dir", default="pid_session", help="session directory holding project.json"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, text, loop=True):
        p = sub.add_parser(name, help=text)
        p.set_defaults(func=func)
        if loop:
            p.add_argument("loop", help="loop name from project.json")
        return p

    add("self-test", cmd_self_test, "offline check of the analysis chain", loop=False)
    add("info", cmd_info, "connect, list channels and params, check project.json", loop=False)
    p = add("run", cmd_run, "run one experiment on the target and analyse it")
    p.add_argument("--exc", required=True, choices=("square", "prbs", "relay", "none"))
    p.add_argument(
        "--hi", type=float, help="upper excitation level, in the injected variable's unit"
    )
    p.add_argument("--lo", type=float, help="lower excitation level")
    p.add_argument(
        "--at",
        choices=("ref", "out"),
        default="ref",
        help="add the excitation to the setpoint or to the controller output",
    )
    p.add_argument(
        "--open",
        action="store_true",
        help="replace the controller output by the excitation (open loop)",
    )
    p.add_argument("--period", type=float, help="square: one full cycle, seconds")
    p.add_argument("--bit", type=float, help="prbs: bit time, seconds (default 2 loop periods)")
    p.add_argument(
        "--order", type=int, default=7, help="prbs: sequence length 2^n-1 bits, n = 5..11"
    )
    p.add_argument(
        "--periods", type=int, default=5, help="excitation periods; the first is discarded"
    )
    p.add_argument("--duration", type=float, help="relay / none: seconds")
    p.add_argument(
        "--settle",
        type=float,
        help="seconds held at the mid level before the excitation starts "
        "(prbs default: twice the last step's settle time)",
    )
    p.add_argument("--hyst", type=float, help="relay hysteresis, in the feedback's unit")
    p.add_argument("--gains", help="candidate gains kp=..,ki=..,kd=.. (continuous parallel form)")
    p.add_argument("--tuned", action="store_true", help="use the gains of the last tune")
    p.add_argument("--also", help="extra channels to record, comma separated")
    p = add(
        "identify", cmd_identify, "fit a plant model to prbs data and validate it on a square run"
    )
    p.add_argument("--fit", help="prbs run ids to pool, comma separated (default: latest)")
    p.add_argument(
        "--validate",
        type=int,
        help="run id to validate on (default: the square run whose period is closest to the "
        "prbs period)",
    )
    p = add("tune", cmd_tune, "compute gains from the validated model, or from a relay run")
    p.add_argument(
        "--ms",
        type=float,
        default=1.4,
        help="largest sensitivity peak allowed: 1.4 robust (default), 1.7 fast, 2.0 aggressive",
    )
    p.add_argument(
        "--overshoot",
        default="10",
        help="largest setpoint-step overshoot allowed, percent (default 10); 'none' lifts the "
        "cap for a loop that only holds a fixed setpoint against disturbances",
    )
    p.add_argument(
        "--step",
        type=float,
        help="largest setpoint step the loop must follow with its output inside out_limit and, "
        "in a cascade, inside what the committed inner loop follows (default: not limited)",
    )
    p.add_argument("--relay", type=int, help="tune from this relay run instead of the model")
    p = add("simulate", cmd_simulate, "predict the response of gains on the model")
    p.add_argument("--gains")
    p.add_argument("--step", type=float, default=1.0, help="setpoint step size")
    p = add("commit", cmd_commit, "record a loop's accepted gains")
    p.add_argument("--gains")
    p = add("history", cmd_history, "all runs with gains and metrics", loop=False)
    p.add_argument("--loop")
    add("report", cmd_report, "write report.html", loop=False)
    return parser


def main(argv: list[str] | None = None) -> int:
    from .probe import ProbeError

    argv = [x for x in (sys.argv[1:] if argv is None else argv) if x != "--json"]
    args = build_parser().parse_args(argv)
    try:
        out = {"status": "ok", "action": args.command, **args.func(args)}
        code = 0
    except (ToolError, ProbeError) as exc:
        error = {"code": exc.code, "message": exc.message}
        out = {
            "status": "error",
            "action": args.command,
            "summary": exc.message,
            "error": error,
            "details": exc.details,
        }
        code = 1
    except Exception as exc:  # keep the one-JSON-object contract; the traceback goes to stderr
        traceback.print_exc()
        error = {"code": "unexpected_error", "message": f"{type(exc).__name__}: {exc}"}
        out = {
            "status": "error",
            "action": args.command,
            "summary": error["message"],
            "error": error,
        }
        code = 1
    sys.stdout.write(json.dumps(_clean(out), ensure_ascii=True, separators=(",", ":")) + "\n")
    return code
