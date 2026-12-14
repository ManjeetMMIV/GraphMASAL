"""
Publication figure for the mastery-tracking benchmark (reads one ``bench_mastery_sim`` run).

Writes ``<run_dir>/figures/fig_mastery_sim`` as PDF (fonts embedded as TrueType) and 300-DPI PNG,
plus ``figure_data.csv`` with every plotted value (the figure's table view).

- **(a) One careless slipper:** true vs estimated mastery per turn, under hard_reset_v1 and
  bkt_severity_v2.
  - One panel per arm: the tutor's choices differ by arm, so the latent trajectory does too.
  - Mastery is the mean over the 4 concepts. A missing score counts as 0.0, as in the RMSE metric.
  - The student is chosen by a rule fixed before any run: the careless slipper whose RMSE gap
    (v1 - v2) is the lower median, with ties going to the lowest student index.
  - Flagged slips (wrong answers on a concept the student knows) are marked by severity.
- **(b) All careless slippers:** per-turn mean estimate with a 95% t-CI band, plus the mean true
  mastery, per arm. This guards against reading too much into the one student in (a).
- **(c) RMSE per archetype x arm:** mean with 95% t-CI whiskers.

Palette: categorical slots of the dataviz reference palette.
- Each arm keeps one colour across this project's figures (v2 = slot 1 blue, v1 = slot 2 orange,
  as in ``fig_a_cost_vs_V``).
- Validated in bar order, light mode: worst adjacent CVD dE 11.8, normal-vision dE 23.0.
- Orange, aqua and yellow are below 3:1 contrast on white. To compensate, bars also carry
  45/135-degree hatching (a print backup), every series is in a legend, and figure_data.csv is the
  table view.
- True mastery is drawn in ink.

The figure states that the students are simulated.

Usage:
    uv run python -m eval.plot_mastery_sim                       # latest non-smoke mastery_sim run
    uv run python -m eval.plot_mastery_sim --run-dir eval/artifacts/<run_id>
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
from matplotlib.colors import to_hex, to_rgb  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from eval.config import ARTIFACTS_DIR  # noqa: E402
from eval.graph_metrics import mean_ci  # noqa: E402
from eval.mastery_sim import ARCHETYPE_ORDER  # noqa: E402
from eval.plot_graph_scaling import AXIS, DPI, INK, INK_2, _style  # noqa: E402

RUN_NAME = "mastery_sim"
SURFACE = "#ffffff"
FOCUS_ARCHETYPE = "careless_slipper"
PAIR = ("hard_reset_v1", "bkt_severity_v2")
ARM_STYLE: dict[str, dict[str, Any]] = {
    "hard_reset_v1":   {"label": "v1 hard reset", "color": "#f47230", "hatch": ""},
    "bkt_severity_v2": {"label": "v2 BKT + severity", "color": "#257de0", "hatch": "////"},
    "bkt_v2_noprop":   {"label": "v2 without propagation", "color": "#00b894", "hatch": "\\\\\\\\"},
    "bkt_plain":       {"label": "Plain BKT (no severity, no prop.)", "color": "#f2a600", "hatch": "xxx"},
}
TRUE_LABEL = "True (latent) mastery"
SEVERITY_MARKER = {"minor": "o", "moderate": "D", "severe": "X"}
ARCHETYPE_LABEL = {"fast_learner": "Fast learner", "careless_slipper": "Careless slipper",
                   "lucky_guesser": "Lucky guesser", "persistent_misconception": "Persistent misconception"}
EST_LW, TRUE_LW = 2.2, 0.9  # estimate wide underneath, truth thin on top
BAR_WIDTH = 0.15          # data units per bar; caps a bar near 24 px wide at the figure's size
GAP_LW = 1.5              # white edge = the 2 px surface gap between touching bars
CSV_FIELDS = ["figure", "panel", "arm", "series", "student_id", "archetype", "x", "n", "mean", "std",
              "ci_lo", "ci_hi", "half_width"]


def _ink_tone(color: str, amount: float = 0.45) -> str:
    """A darker step of ``color`` (mixed toward ink) for tone-on-tone hatching."""
    c, k = to_rgb(color), to_rgb(INK)
    return to_hex(tuple((1 - amount) * a + amount * b for a, b in zip(c, k)))


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #

def find_latest_run(root: Path = ARTIFACTS_DIR, name: str = RUN_NAME) -> Path:
    runs = []
    for d in sorted(root.glob(f"{name}-*")):
        cfg = d / "config.json"
        if not (cfg.exists() and (d / "summary.json").exists()):
            continue
        run = json.loads(cfg.read_text(encoding="utf-8"))["run"]
        if run.get("name") == name and not run.get("smoke_test"):
            runs.append((run.get("created_at", ""), d.name, d))
    if not runs:
        raise FileNotFoundError(f"no finished non-smoke {name} run under {root}")
    return max(runs)[2]


def load_run(run_dir: Path) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """(config, summary, rows) of a finished run. Aborted runs, errored rows and a row count
    that disagrees with summary.json raise."""
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    metrics = summary.get("metrics") or {}
    if "aborted" in metrics:
        raise RuntimeError(f"{run_dir} is an aborted run: {metrics['aborted']}")
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    if not str(config["run"]["name"]).startswith(RUN_NAME):
        raise RuntimeError(f"{run_dir} is not a bench_mastery_sim run (name {config['run']['name']!r})")
    rows = []
    with open(run_dir / "samples.jsonl", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            if r.get("error"):
                raise RuntimeError(f"{run_dir} has an errored row: {r['sample_id']}: {r['error']}")
            rows.append(r)
    if summary.get("n_samples") != len(rows):
        raise RuntimeError(f"{run_dir}: summary.json says {summary.get('n_samples')} samples, "
                           f"samples.jsonl has {len(rows)}")
    return config, summary, rows


def trajectory(row: dict[str, Any]) -> tuple[list[float], list[float]]:
    """(true, estimate), each the mean over concepts, for turn 0 (start, no scores) to the last turn."""
    log = row["turn_log"]
    k = len(row["input"]["initial_latent"])
    true = [sum(row["input"]["initial_latent"]) / k] + [sum(v) / k for v in log["latent"]]
    est = [0.0] + [sum(v) / k for v in log["scores"]]
    return true, est


def pick_representative(rows: Sequence[dict[str, Any]]) -> tuple[str, float, int]:
    """The careless slipper at the lower median of RMSE(v1) - RMSE(v2); among students tied at
    that gap, the lowest index. Returns (student_id, gap, number of candidates)."""
    by = {(r["arm"], r["student_id"]): r for r in rows}
    cands = [(by[(PAIR[0], r["student_id"])]["rmse"] - r["rmse"], r["student_index"], r["student_id"])
             for r in rows if r["archetype"] == FOCUS_ARCHETYPE and r["arm"] == PAIR[1]
             and (PAIR[0], r["student_id"]) in by]
    if not cands:
        raise RuntimeError(f"no {FOCUS_ARCHETYPE} has rows for both {PAIR[0]} and {PAIR[1]}")
    gaps = sorted(c[0] for c in cands)
    median = gaps[(len(gaps) - 1) // 2]
    gap, _, sid = min((c for c in cands if abs(c[0] - median) <= 1e-12), key=lambda c: c[1])
    return sid, gap, len(cands)


def _ci_bounds(ci: dict[str, Any]) -> tuple[float, float]:
    return (ci["mean"] if ci["ci_lo"] is None else ci["ci_lo"],
            ci["mean"] if ci["ci_hi"] is None else ci["ci_hi"])


# --------------------------------------------------------------------------- #
# Drawing
# --------------------------------------------------------------------------- #

def _turn_axis(ax, turns: int) -> None:
    ax.set_xlim(-0.5, turns + 0.5)
    ax.set_ylim(-0.02, 1.04)
    ax.set_xticks(range(0, turns + 1, 5))
    ax.set_yticks([0, 0.25, 0.5, 0.75, 1.0])


def draw_single(ax, row: dict[str, Any], data: list) -> None:
    arm, style = row["arm"], ARM_STYLE[row["arm"]]
    true, est = trajectory(row)
    xs = list(range(len(est)))
    # Truth is drawn thin on top of the wider estimate, so where they agree it shows as an ink core.
    ax.plot(xs, est, drawstyle="steps-mid", color=style["color"], linewidth=EST_LW, zorder=3)
    ax.plot(xs, true, drawstyle="steps-mid", color=INK, linewidth=TRUE_LW, zorder=4)
    log = row["turn_log"]
    for t in range(1, len(est)):
        sev = log["severity"][t - 1]
        if log["flagged"][t - 1] and log["cause"][t - 1] == "slip":
            ax.plot([t], [est[t]], marker=SEVERITY_MARKER[sev], color=INK, markersize=5.5,
                    markeredgecolor=SURFACE, markeredgewidth=1.0, linestyle="none", zorder=6)
            data.append({"figure": "fig_mastery_sim", "panel": "a", "arm": arm, "series": f"flagged_slip_{sev}",
                         "student_id": row["student_id"], "archetype": row["archetype"], "x": t, "mean": est[t]})
    for t in xs:
        for series, vals in (("true_mean_over_concepts", true), ("estimate_mean_over_concepts", est)):
            data.append({"figure": "fig_mastery_sim", "panel": "a", "arm": arm, "series": series,
                         "student_id": row["student_id"], "archetype": row["archetype"], "x": t, "mean": vals[t]})
    ax.text(0.98, 0.04, f"RMSE {row['rmse']:.3f}", transform=ax.transAxes, ha="right", va="bottom",
            fontsize=7.5, color=INK_2)


def draw_population(ax, rows: Sequence[dict[str, Any]], arm: str, data: list) -> int:
    group = [r for r in rows if r["arm"] == arm and r["archetype"] == FOCUS_ARCHETYPE]
    trajs = [trajectory(r) for r in group]
    turns = len(trajs[0][1])
    xs = list(range(turns))
    true_m, est_m, lo, hi = [], [], [], []
    for t in xs:
        ct = mean_ci([tr[0][t] for tr in trajs])
        ce = mean_ci([tr[1][t] for tr in trajs])
        a, b = _ci_bounds(ce)
        true_m.append(ct["mean"])
        est_m.append(ce["mean"])
        lo.append(a)
        hi.append(b)
        data.append({"figure": "fig_mastery_sim", "panel": "b", "arm": arm, "series": "true_mean_over_concepts",
                     "archetype": FOCUS_ARCHETYPE, "x": t, **ct})
        data.append({"figure": "fig_mastery_sim", "panel": "b", "arm": arm, "series": "estimate_mean_over_concepts",
                     "archetype": FOCUS_ARCHETYPE, "x": t, **ce})
    color = ARM_STYLE[arm]["color"]
    ax.fill_between(xs, lo, hi, step="mid", color=color, alpha=0.12, linewidth=0, zorder=2)
    ax.plot(xs, est_m, drawstyle="steps-mid", color=color, linewidth=EST_LW, zorder=3)
    ax.plot(xs, true_m, drawstyle="steps-mid", color=INK, linewidth=TRUE_LW, zorder=4)
    ax.text(0.98, 0.04, "band: 95% CI of the mean estimate", transform=ax.transAxes, ha="right", va="bottom",
            fontsize=7, color=INK_2)
    return len(group)


def draw_rmse_bars(ax, rows: Sequence[dict[str, Any]], arms: Sequence[str], data: list) -> bool:
    """Grouped bars with 95% t-CI whiskers. The y-axis stops at RMSE's range [0, 1]; returns True
    when a whisker reaches past it (only with very few students) so the caller can say so."""
    groups = [a for a in ARCHETYPE_ORDER if any(r["archetype"] == a for r in rows)]
    lows, highs, means = [], [], []
    for i, arm in enumerate(arms):
        style = ARM_STYLE[arm]
        xs, ys, err_lo, err_hi = [], [], [], []
        for j, archetype in enumerate(groups):
            vals = [r["rmse"] for r in rows if r["arm"] == arm and r["archetype"] == archetype]
            if not vals:
                continue
            ci = mean_ci(vals)
            a, b = _ci_bounds(ci)
            xs.append(j + (i - (len(arms) - 1) / 2) * BAR_WIDTH)
            ys.append(ci["mean"])
            err_lo.append(ci["mean"] - a)
            err_hi.append(b - ci["mean"])
            lows.append(a)
            highs.append(b)
            means.append(ci["mean"])
            data.append({"figure": "fig_mastery_sim", "panel": "c", "arm": arm, "series": "rmse",
                         "archetype": archetype, "x": archetype, **ci})
        ax.bar(xs, ys, width=BAR_WIDTH, color=style["color"], edgecolor=SURFACE, linewidth=GAP_LW,
               hatch=style["hatch"], hatchcolor=_ink_tone(style["color"]), label=style["label"], zorder=3)
        ax.errorbar(xs, ys, yerr=[err_lo, err_hi], fmt="none", ecolor=INK, elinewidth=0.9, capsize=2, zorder=4)
    ax.set_xticks(range(len(groups)), [f"{ARCHETYPE_LABEL[g]}\n(n={sum(r['archetype'] == g and r['arm'] == arms[0] for r in rows)})"
                                       for g in groups])
    ax.set_xlim(-0.5, len(groups) - 0.5)
    top = min(1.0, max(max(highs) * 1.08, max(means) * 1.15))
    ax.set_ylim(0, top)
    ax.axhline(0, color=AXIS, linewidth=1.0, zorder=2)
    ax.tick_params(axis="x", length=0)
    return max(highs) > top or min(lows) < 0.0


def plot_figure(rows: Sequence[dict[str, Any]], arms: Sequence[str], config: dict[str, Any],
                out_dir: Path, data: list) -> list[Path]:
    sid, gap, n_candidates = pick_representative(rows)
    by = {(r["arm"], r["student_id"]): r for r in rows}
    run = config["run"]
    sim = config["simulator"]
    turns = sim["turns"]

    fig = plt.figure(figsize=(7.16, 6.6))
    gs = fig.add_gridspec(3, 2, height_ratios=[1.0, 1.0, 1.15])
    ax_a = [fig.add_subplot(gs[0, 0])]
    ax_a.append(fig.add_subplot(gs[0, 1], sharey=ax_a[0]))
    ax_b = [fig.add_subplot(gs[1, 0], sharex=ax_a[0])]
    ax_b.append(fig.add_subplot(gs[1, 1], sharex=ax_a[1], sharey=ax_b[0]))
    ax_c = fig.add_subplot(gs[2, :])

    for ax, arm in zip(ax_a, PAIR):
        draw_single(ax, by[(arm, sid)], data)
        ax.set_title(f"(a) {ARM_STYLE[arm]['label']}: {sid}", loc="left")
    for ax, arm in zip(ax_b, PAIR):
        n_slippers = draw_population(ax, rows, arm, data)
        ax.set_title(f"(b) {ARM_STYLE[arm]['label']}: all {n_slippers} careless slippers", loc="left")
    for ax in (*ax_a, *ax_b):
        _turn_axis(ax, turns)
    for ax in ax_a:
        ax.tick_params(labelbottom=False)
    for ax in (ax_a[0], ax_b[0]):
        ax.set_ylabel("Mastery, mean of 4 concepts")
    for ax in ax_b:
        ax.set_xlabel("Tutoring turn (0 = before the first turn)")
    for ax in (ax_a[1], ax_b[1]):
        ax.tick_params(labelleft=False)

    clipped = draw_rmse_bars(ax_c, rows, arms, data)
    ax_c.set_ylabel("RMSE vs latent mastery")
    ax_c.set_title("(c) Mastery-estimate RMSE by archetype (mean ± 95% CI over students; lower is better)"
                   + (" *" if clipped else ""), loc="left")
    bar_handles = [Patch(facecolor=ARM_STYLE[a]["color"], edgecolor=SURFACE, hatch=ARM_STYLE[a]["hatch"],
                         hatchcolor=_ink_tone(ARM_STYLE[a]["color"]), label=ARM_STYLE[a]["label"]) for a in arms]
    ax_c.legend(handles=bar_handles, loc="upper center", bbox_to_anchor=(0.5, -0.3), ncol=len(arms),
                frameon=False, handlelength=2.2, columnspacing=1.4)

    line_handles = [Line2D([], [], color=INK, linewidth=TRUE_LW + 0.3, label=TRUE_LABEL)]
    line_handles += [Line2D([], [], color=ARM_STYLE[a]["color"], linewidth=EST_LW,
                            label=f"{ARM_STYLE[a]['label']} estimate") for a in PAIR]
    line_handles += [Line2D([], [], marker=m, color=INK, markeredgecolor=SURFACE, markeredgewidth=1.0,
                            markersize=5.5, linestyle="none", label=f"{sev} slip")
                     for sev, m in SEVERITY_MARKER.items()]
    fig.legend(handles=line_handles, loc="upper center", ncol=6, frameon=False, bbox_to_anchor=(0.5, 1.0),
               handlelength=2.0, columnspacing=1.0, fontsize=7)

    sev = sim["severity_channel"]
    footnote = (f"Simulated students (eval/mastery_sim.py v{sim['sim_version']}), not learner data: "
                f"{run['extra']['n_students']} students, {turns} turns, severity channel '{sev['name']}', "
                f"p_flag={sim['p_flag']}, p_review={sim['p_review']}, seed {run['seed']}. "
                f"(a) is the lower-median slipper by RMSE gap v1-v2 ({gap:+.3f}; {n_candidates} slippers). "
                f"Missing score = 0. Run {run['run_id']}. Values: figure_data.csv"
                + (". * (c): CI whiskers clipped to RMSE's range [0, 1]" if clipped else ""))
    fig.text(0.5, 0.004, footnote, ha="center", va="bottom", fontsize=6, color=INK_2, wrap=True)
    fig.tight_layout(rect=(0, 0.035, 1, 0.955), h_pad=1.2, w_pad=1.0)

    out = []
    stem = out_dir / "fig_mastery_sim"
    for ext in ("pdf", "png"):
        p = stem.with_suffix(f".{ext}")
        fig.savefig(p, dpi=DPI, bbox_inches="tight", facecolor=SURFACE)
        out.append(p)
    plt.close(fig)
    return out


def write_figure_data(path: Path, data: Sequence[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in data:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in CSV_FIELDS})


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run-dir", type=Path, default=None, help="a bench_mastery_sim run directory")
    p.add_argument("--out-dir", type=Path, default=None, help="default: <run-dir>/figures")
    args = p.parse_args(argv)
    run_dir = args.run_dir or find_latest_run()
    config, _summary, rows = load_run(run_dir)
    arms = [a for a in ARM_STYLE if any(r["arm"] == a for r in rows)]
    missing = [a for a in PAIR if a not in arms]
    if missing:
        raise RuntimeError(f"{run_dir} has no rows for {missing}; panels (a) and (b) need both {list(PAIR)}")
    out_dir = args.out_dir or run_dir / "figures"
    out_dir.mkdir(parents=True, exist_ok=True)
    _style()
    data: list[dict] = []
    written = plot_figure(rows, arms, config, out_dir, data)
    write_figure_data(out_dir / "figure_data.csv", data)
    sid, gap, n = pick_representative(rows)
    print(f"Run: {run_dir}")
    print(f"Representative careless slipper: {sid} (RMSE v1 - v2 = {gap:+.4f}, lower median of {n})")
    for w in [*written, out_dir / "figure_data.csv"]:
        print(f"  wrote {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
