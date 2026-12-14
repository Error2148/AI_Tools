"""Plots for single results and the one-page HTML report."""

from __future__ import annotations

import base64
import html
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from .dataset import find_runs  # noqa: E402
from .model import plant_fr  # noqa: E402


def plot_time(path: Path, t, top: dict, bottom: dict, title: str) -> None:
    fig, (a, b) = plt.subplots(2, 1, figsize=(8, 5), sharex=True, height_ratios=(2, 1))
    for name, x in top.items():
        a.plot(t, x, label=name, lw=1.2, ls="--" if name.startswith("predicted") else "-")
    for name, x in bottom.items():
        b.plot(t, x, label=name, lw=1.0, color="tab:red")
    a.set_title(title, fontsize=10)
    b.set_xlabel("time (s)")
    for ax in (a, b):
        ax.grid(alpha=0.3)
        ax.legend(loc="best", fontsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


def plot_bode(path: Path, pts: dict, model: dict | None, title: str) -> None:
    fig, (a, b) = plt.subplots(2, 1, figsize=(8, 5), sharex=True)
    a.semilogx(pts["f"], 20 * np.log10(np.abs(pts["g"])), ".", ms=4, label="measured")
    b.semilogx(pts["f"], np.degrees(np.unwrap(np.angle(pts["g"]))), ".", ms=4)
    if model:
        f = np.geomspace(pts["f"].min(), pts["f"].max(), 300)
        g = plant_fr(model, 2 * np.pi * f)
        ph = np.unwrap(np.angle(g))
        ph += 2 * np.pi * np.round((np.unwrap(np.angle(pts["g"]))[0] - ph[0]) / (2 * np.pi))
        a.semilogx(f, 20 * np.log10(np.abs(g)), label="model")
        b.semilogx(f, np.degrees(ph))
    a.set_ylabel("gain (dB)")
    b.set_ylabel("phase (deg)")
    b.set_xlabel("frequency (Hz)")
    a.set_title(title, fontsize=10)
    a.legend(fontsize=8)
    for ax in (a, b):
        ax.grid(alpha=0.3, which="both")
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


def _img(path: Path, caption: str) -> str:
    if not path.is_file():
        return ""
    data = base64.b64encode(path.read_bytes()).decode()
    image = f'<img src="data:image/png;base64,{data}">'
    return f"<figure>{image}<figcaption>{caption}</figcaption></figure>"


def _num(x) -> str:
    return "–" if x is None else f"{x:.4g}" if isinstance(x, float) else html.escape(str(x))


def _table(head: list[str], rows: list[list]) -> str:
    body = "".join("<tr>" + "".join(f"<td>{_num(c)}</td>" for c in r) + "</tr>" for r in rows)
    return "<table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>" + body + "</table>"


def write_report(session: Path, project: dict, state: dict) -> Path:
    """One HTML page for the user: final gains per loop, before/after steps, the run history."""
    parts, summary = [], []
    for loop in project["loops"]:
        runs = [
            (p, meta, json.loads((p / "analysis.json").read_text(encoding="utf-8")))
            for p, meta in find_runs(session, loop)
        ]
        if not runs:
            continue
        final = state["committed"].get(loop)
        mfile = session / "models" / f"{loop}.json"
        model = json.loads(mfile.read_text(encoding="utf-8")) if mfile.is_file() else None
        ev = state.get("evaluated", {}).get(loop, {})
        fw = state.get("firmware", {}).get(loop, {})
        summary.append(
            [
                loop,
                "，".join(f"{k} = {v:.5g}" for k, v in fw.items()) if final else "未确定",
                f"{model['integrators']} 个积分、{len(model['den']) - 1} 个极点、"
                f"延迟 {model['delay']} 拍（验证吻合 {model['val_fit']:.0f}%）"
                if model and model.get("val_fit")
                else "–",
                ev.get("pm_deg"),
                ev.get("gain_up_db"),
                ev.get("ms"),
            ]
        )
        rows = []
        for _, meta, an in runs:
            g, worst = meta.get("gains") or {}, {}
            if meta["mode"] == "square":
                steps = [an[k] for k in ("up", "down") if an.get(k, {}).get("responded")]
                for key in ("overshoot_pct", "rise_s", "settle_s"):
                    vals = [s[key] for s in steps if s.get(key) is not None]
                    worst[key] = max(vals) if vals else None
            rows.append(
                [
                    meta["id"],
                    {
                        "square": "方波阶跃",
                        "prbs": "伪随机激励",
                        "relay": "继电器振荡",
                        "none": "静态采集",
                    }[meta["mode"]]
                    + (
                        "（开环）"
                        if meta.get("open")
                        else "（加在输出上）"
                        if meta["at"] == "out"
                        else ""
                    ),
                    g.get("kp"),
                    g.get("ki"),
                    g.get("kd"),
                    worst.get("overshoot_pct"),
                    worst.get("rise_s"),
                    worst.get("settle_s"),
                    an.get("predicted_fit_pct"),
                    {"done": "完成", "tripped": "超限停机", "aborted": "中止"}[meta["state"]],
                ]
            )
        squares = [
            p
            for p, meta, _ in runs
            if meta["mode"] == "square" and meta["state"] == "done" and meta["at"] == "ref"
        ]
        parts.append(
            f"<h2>{html.escape(loop)}</h2>"
            + (_img(squares[0] / "plot.png", "调参前的阶跃响应") if squares else "")
            + (_img(squares[-1] / "plot.png", "最后一次阶跃响应") if len(squares) > 1 else "")
            + _img(session / "models" / f"{loop}.png", "被控对象频率响应：实测点与模型")
            + _table(
                ["#", "试验", "Kp", "Ki", "Kd", "超调 %", "上升 s", "调节 s", "预测吻合 %", "状态"],
                rows,
            )
        )
    page = (
        "<!doctype html><meta charset='utf-8'><title>PID 调参报告</title>"
        "<style>body{font-family:'Microsoft YaHei',sans-serif;max-width:1100px;margin:24px auto}"
        "table{border-collapse:collapse;margin:12px 0}"
        "td,th{border:1px solid #bbb;padding:4px 10px;text-align:right}"
        "th{background:#eee}figure{display:inline-block;margin:6px;width:520px}img{width:100%}"
        "figcaption{text-align:center;font-size:13px}</style><h1>PID 调参报告</h1>"
        + _table(
            ["环路", "最终参数（固件变量）", "模型", "相位裕度 °", "增益裕度 dB", "灵敏度峰值 Ms"],
            summary,
        )
        + "<p>相位裕度、增益裕度越大越稳；Ms 是把两者合在一起的稳定性指标，越小越稳，"
        "默认要求不超过 1.7。下面各表里的 Kp、Ki、Kd 是换算成并联连续形式的增益，"
        "固件变量里该填的数值看上表。</p>" + "".join(parts)
    )
    out = session / "report.html"
    out.write_text(page, encoding="utf-8")
    return out
