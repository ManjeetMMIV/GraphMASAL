"""
Publication figures for the MSMS-CPO scaling benchmark (reads one ``bench_graph_scaling`` run).

Writes ``<run_dir>/figures/`` as PDF (fonts embedded as TrueType) and 300-DPI PNG:

- ``fig_a_cost_vs_V``: graph size V vs total cognitive remediation cost, mean ± 95% t-CI, every
  arm, with the proven optimum (exact MILP, V <= --exact-max-v) as a gray dotted reference.
- ``fig_b_runtime_vs_V``: V vs planning runtime in ms (log-log).
- ``fig_c_savings_vs_sinks``: |W| vs % cost saving over bfs_baseline, pooled over V. topo_greedy
  (AND-closure) is far off-scale, so its range is printed in the panel instead of plotted.

topo_greedy plans under a stricter rule than the other arms (every prerequisite of every studied
concept, not one prerequisite path), so its curve is a reference, not a like-for-like competitor;
its legend label says "AND-closure". bfs_baseline is the multi-source BFS of ``eval/graph_planners.py``.

Each figure has two panels (sparse | dense). ``figure_data.csv`` holds every plotted
point, so no value is readable only from the image.

Palette: slots 1-5 of the dataviz reference categorical palette, validated (light mode,
adjacent pairs: worst CVD dE 11.8, normal-vision dE 20.5). Four slots are below 3:1 contrast
on white, so every arm also gets its own marker and line style, plus a legend.

Usage:
    uv run python -m eval.plot_graph_scaling                       # latest non-smoke run
    uv run python -m eval.plot_graph_scaling --run-dir eval/artifacts/<run_id>
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Sequence

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FixedLocator, FuncFormatter, LogLocator, NullFormatter, NullLocator  # noqa: E402

from eval.config import ARTIFACTS_DIR  # noqa: E402
from eval.graph_metrics import mean_ci  # noqa: E402

ARM_STYLE: dict[str, dict[str, Any]] = {
    "msms_cpo":       {"label": "MSMS-CPO (v2)", "color": "#257de0", "marker": "o", "linestyle": "-"},
    "msms_cpo_v1":    {"label": "MSMS-CPO v1",   "color": "#f47230", "marker": "s", "linestyle": "--"},
    "bfs_baseline":   {"label": "BFS (multi-source)", "color": "#00b894", "marker": "^", "linestyle": "-."},
    "indep_dijkstra": {"label": "Indep. Dijkstra", "color": "#f2a600", "marker": "D", "linestyle": ":"},
    "topo_greedy":    {"label": "Topo greedy (AND-closure)", "color": "#ee7fac", "marker": "v", "linestyle": (0, (5, 1, 1, 1))},
}
OPT_STYLE = {"label": "Proven optimum (MILP)", "color": "#666666", "marker": "x", "linestyle": ":"}
INK, INK_2, GRID, AXIS = "#191919", "#666666", "#e7e7e7", "#c2c2c2"
DENSITIES = ("sparse", "dense")
DPI = 300


def _style() -> None:
    plt.rcParams.update({
        "font.size": 8, "axes.titlesize": 8.5, "axes.labelsize": 8, "legend.fontsize": 7.5,
        "xtick.labelsize": 7.5, "ytick.labelsize": 7.5,
        "text.color": INK, "axes.labelcolor": INK_2, "axes.edgecolor": AXIS,
        "xtick.color": INK_2, "ytick.color": INK_2, "axes.titlecolor": INK,
        "axes.spines.top": False, "axes.spines.right": False,
        "axes.grid": True, "axes.grid.axis": "y", "grid.color": GRID, "grid.linewidth": 0.6, "grid.linestyle": "-",
        "lines.linewidth": 1.4, "lines.markersize": 4.2, "errorbar.capsize": 2,
        "pdf.fonttype": 42, "ps.fonttype": 42, "savefig.dpi": DPI, "figure.dpi": 100,
    })


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #

def find_latest_run(root: Path = ARTIFACTS_DIR) -> Path:
    runs = []
    for d in sorted(root.glob("graph_scaling-*")):
        cfg = d / "config.json"
        if not (cfg.exists() and (d / "summary.json").exists()):
            continue
        run = json.loads(cfg.read_text(encoding="utf-8"))["run"]
        if not run.get("smoke_test"):
            runs.append((run.get("created_at", ""), d))
    if not runs:
        raise FileNotFoundError(f"no finished non-smoke graph_scaling run under {root}")
    return max(runs)[1]


def load_rows(run_dir: Path) -> list[dict[str, Any]]:
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    if "aborted" in (summary.get("metrics") or {}):
        raise RuntimeError(f"{run_dir} is an aborted run: {summary['metrics']['aborted']}")
    rows = []
    with open(run_dir / "samples.jsonl", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if r.get("error"):
                raise RuntimeError(f"{run_dir} has an errored row: {r['sample_id']}: {r['error']}")
            rows.append(r)
    return rows


def series(rows: Sequence[dict], density: str, arm: str, xkey: str, metric: str) -> list[dict[str, Any]]:
    xs = sorted({r[xkey] for r in rows if r["density"] == density})
    out = []
    for x in xs:
        vals = [r[metric] for r in rows if r["density"] == density and r["planner"] == arm
                and r[xkey] == x and r.get(metric) is not None]
        if vals:
            out.append({"x": x, **mean_ci(vals)})
    return out


def opt_series(rows: Sequence[dict], density: str) -> list[dict[str, Any]]:
    per_instance = {}
    for r in rows:
        if r["density"] == density and r.get("opt_cost") is not None:
            per_instance[r["instance_id"]] = (r["V"], r["opt_cost"])
    xs = sorted({v for v, _ in per_instance.values()})
    return [{"x": x, **mean_ci([c for v, c in per_instance.values() if v == x])} for x in xs]


# --------------------------------------------------------------------------- #
# Drawing
# --------------------------------------------------------------------------- #

def _errorbar(ax, pts, style, dodge: float = 1.0, log_dodge: bool = True, **kw):
    if not pts:
        return None
    xs = [p["x"] * dodge if log_dodge else p["x"] + dodge for p in pts]
    ys = [p["mean"] for p in pts]
    lo = [p["mean"] - p["ci_lo"] if p["ci_lo"] is not None else 0 for p in pts]
    hi = [p["ci_hi"] - p["mean"] if p["ci_hi"] is not None else 0 for p in pts]
    return ax.errorbar(xs, ys, yerr=[lo, hi], color=style["color"], marker=style["marker"],
                       linestyle=style["linestyle"], label=style["label"], elinewidth=0.9,
                       markeredgecolor="white", markeredgewidth=0.5, **kw)


def _log_x(ax, ticks):
    ax.set_xscale("log")
    ax.xaxis.set_major_locator(FixedLocator(ticks))
    ax.xaxis.set_minor_locator(NullLocator())
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{int(round(v))}"))
    ax.set_xlim(ticks[0] / 1.25, ticks[-1] * 1.25)


def _log_y(ax):
    ax.set_yscale("log")
    ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1.0, 2.0, 5.0)))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))
    ax.yaxis.set_minor_formatter(NullFormatter())


def _panel_title(rows, density):
    vals = [r["avg_in_degree_nonroot"] for r in rows if r["density"] == density]
    n_inst = len({r["instance_id"] for r in rows if r["density"] == density})
    return f"{density.capitalize()} (mean in-degree {sum(vals) / len(vals):.1f}, n={n_inst} instances)"


def _finish(fig, axes, handles_labels, path_stem: Path, footnote: str | None = None) -> list[Path]:
    handles, labels = handles_labels
    fig.legend(handles, labels, loc="upper center", ncol=min(len(labels), 6), frameon=False,
               bbox_to_anchor=(0.5, 1.0), handlelength=2.6, columnspacing=1.2)
    bottom = 0.0
    if footnote:
        fig.text(0.5, 0.005, footnote, ha="center", va="bottom", fontsize=7, color=INK_2)
        bottom = 0.06
    fig.tight_layout(rect=(0, bottom, 1, 0.88))
    out = []
    for ext in ("pdf", "png"):
        p = path_stem.with_suffix(f".{ext}")
        fig.savefig(p, dpi=DPI, bbox_inches="tight", facecolor="white")
        out.append(p)
    plt.close(fig)
    return out


def _collect_legend(axes):
    seen, handles, labels = set(), [], []
    for ax in axes:
        for h, l in zip(*ax.get_legend_handles_labels()):
            if l not in seen:
                seen.add(l)
                handles.append(h)
                labels.append(l)
    return handles, labels


def plot_cost_vs_V(rows, arms, out_dir: Path, data: list) -> list[Path]:
    fig, axes = plt.subplots(1, 2, figsize=(7.16, 2.9), sharey=False)
    ticks = sorted({r["V"] for r in rows})
    for ax, density in zip(axes, DENSITIES):
        for i, arm in enumerate(arms):
            pts = series(rows, density, arm, "V", "total_cognitive_cost")
            _errorbar(ax, pts, ARM_STYLE[arm], dodge=1.035 ** (i - (len(arms) - 1) / 2))
            data += [{"figure": "a", "density": density, "series": arm, **p} for p in pts]
        opt = opt_series(rows, density)
        _errorbar(ax, opt, OPT_STYLE, dodge=1.0, zorder=5)
        data += [{"figure": "a", "density": density, "series": "exact_opt", **p} for p in opt]
        _log_x(ax, ticks)
        _log_y(ax)
        ax.set_xlabel("Graph size |V| (concepts, log scale)")
        ax.set_ylabel("Total cognitive cost Σc(v), log scale")
        ax.set_title(_panel_title(rows, density))
    return _finish(fig, axes, _collect_legend(axes), out_dir / "fig_a_cost_vs_V")


def plot_runtime_vs_V(rows, arms, out_dir: Path, data: list) -> list[Path]:
    fig, axes = plt.subplots(1, 2, figsize=(7.16, 2.9), sharey=True)
    ticks = sorted({r["V"] for r in rows})
    for ax, density in zip(axes, DENSITIES):
        for i, arm in enumerate(arms):
            pts = series(rows, density, arm, "V", "runtime_ms")
            _errorbar(ax, pts, ARM_STYLE[arm], dodge=1.035 ** (i - (len(arms) - 1) / 2))
            data += [{"figure": "b", "density": density, "series": arm, **p} for p in pts]
        _log_x(ax, ticks)
        _log_y(ax)
        ax.set_xlabel("Graph size |V| (concepts, log scale)")
        ax.set_ylabel("Planning runtime, ms (log scale)")
        ax.set_title(_panel_title(rows, density))
    axes[1].yaxis.set_tick_params(labelleft=True)
    return _finish(fig, axes, _collect_legend(axes), out_dir / "fig_b_runtime_vs_V")


def plot_savings_vs_sinks(rows, arms, out_dir: Path, data: list) -> list[Path]:
    shown = [a for a in arms if a not in ("bfs_baseline", "topo_greedy")]
    fig, axes = plt.subplots(1, 2, figsize=(7.16, 2.9), sharey=True)
    sinks = sorted({r["n_sinks"] for r in rows})
    off_scale = []
    for ax, density in zip(axes, DENSITIES):
        ax.axhline(0.0, color=AXIS, linewidth=1.0, zorder=1)
        for i, arm in enumerate(shown):
            pts = series(rows, density, arm, "n_sinks", "cost_reduction_vs_bfs_pct")
            pts = [{**p, "x": sinks.index(p["x"])} for p in pts]
            _errorbar(ax, pts, ARM_STYLE[arm], dodge=0.09 * (i - (len(shown) - 1) / 2), log_dodge=False)
            data += [{"figure": "c", "density": density, "series": arm, **{**p, "x": sinks[p["x"]]}} for p in pts]
        if "topo_greedy" in arms:
            tg = series(rows, density, "topo_greedy", "n_sinks", "cost_reduction_vs_bfs_pct")
            data += [{"figure": "c", "density": density, "series": "topo_greedy", **p} for p in tg]
            if tg:
                lo, hi = min(p["mean"] for p in tg), max(p["mean"] for p in tg)
                off_scale.append(f"{density} {lo:.0f}% to {hi:.0f}%")
        ax.set_xticks(range(len(sinks)), [str(s) for s in sinks])
        ax.set_xlim(-0.4, len(sinks) - 0.6)
        ax.set_xlabel("Number of weak target sinks |W| (pooled over |V|)")
        ax.set_ylabel("Cost saving over BFS, % (0 = BFS)")
        ax.set_title(_panel_title(rows, density))
    axes[1].yaxis.set_tick_params(labelleft=True)
    note = ("Not plotted (off-scale): Topo greedy (AND-closure, a stricter rule) mean saving " + "; ".join(off_scale)
            + ". Values: figure_data.csv") if off_scale else None
    return _finish(fig, axes, _collect_legend(axes), out_dir / "fig_c_savings_vs_sinks", footnote=note)


def write_figure_data(path: Path, data: Sequence[dict]) -> None:
    fields = ["figure", "density", "series", "x", "n", "mean", "std", "ci_lo", "ci_hi", "half_width"]
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in data:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run-dir", type=Path, default=None, help="a bench_graph_scaling run directory")
    p.add_argument("--out-dir", type=Path, default=None, help="default: <run-dir>/figures")
    args = p.parse_args(argv)
    run_dir = args.run_dir or find_latest_run()
    rows = load_rows(run_dir)
    arms = [a for a in ARM_STYLE if any(r["planner"] == a for r in rows)]
    out_dir = args.out_dir or run_dir / "figures"
    out_dir.mkdir(parents=True, exist_ok=True)
    _style()
    data: list[dict] = []
    written = plot_cost_vs_V(rows, arms, out_dir, data)
    written += plot_runtime_vs_V(rows, arms, out_dir, data)
    written += plot_savings_vs_sinks(rows, arms, out_dir, data)
    write_figure_data(out_dir / "figure_data.csv", data)
    print(f"Run: {run_dir}")
    for w in [*written, out_dir / "figure_data.csv"]:
        print(f"  wrote {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
