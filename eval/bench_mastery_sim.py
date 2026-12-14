"""
Mastery-tracking benchmark on simulated students. Pure CPU: no LLM calls and no Neo4j, so the
LLM/embedding cache does not apply.

Arms (``eval/mastery_sim.py``):
- ``hard_reset_v1``: frozen v1. A misconception writes 0.0 and a correct Quick Check writes 1.0.
- ``bkt_severity_v2``: the src default.
- Two ablations of v2: ``bkt_v2_noprop`` (no propagation to dependents) and ``bkt_plain``
  (standard BKT: every severity weight 1.0, no propagation).

Every arm sees the same students, the same starting latent state and the same random draws on
every turn (common random numbers), so every comparison is paired.

Primary metrics per (student, arm); lower is better:
- ``rmse``: root mean squared error between the stored score (missing = 0.0, as every src reader
  treats it) and the latent 0/1 mastery, over all turns x concepts.
- ``unnecessary_reteach_turns``, "False-reset re-teaching turns": TEACH turns on a concept the
  student truly knows that is uncertified only because of a false reset (its score fell below 0.8
  while the student knew it). This counts v1's failure mode only.
- ``teach_turns_while_known``, "Total teaching turns on known concepts (reset + slow
  certification)": every TEACH turn on a concept the student already knows, whatever the cause. It
  also counts teaching a known concept that is not certified yet, which is where v2 pays for
  needing two correct checks. It sits next to the false-reset count so neither arm's failure mode
  is left out.
- ``turns_to_target_restricted``: the first turn the target concept c3 is truly known. A student
  who has not learned it by the last turn counts as ``turns + 1`` (restricted mean). The share who
  reach it is reported separately, with a Wilson 95% CI.

Secondary metrics:
- ``false_resets`` and ``premature_certification_turns`` (concept-turns at >= 0.8 while not known).
- ``turns_to_target`` (only students who reach the target).
- ``turns_to_certified_target`` and its restricted form (truly learned and scored >= 0.8).
- ``n_flagged``, ``n_teach``, ``n_review``.

Fail-loud: any of these logs the offending row (with the trajectory up to the failing turn), marks
the run ABORTED and exits 1, without writing aggregate CSVs:
- a score outside [0.01, 0.99] in a BKT arm, or not exactly 0 or 1 in v1;
- broken prerequisite gating, a concept forgotten, or a NaN;
- any other exception.

Artifacts (``eval/artifacts/<run_id>/``):
- ``config.json``: the run config plus every simulator parameter (archetypes, severity channel,
  tutor and observation rules, seeding), every arm's tracker parameters, and the numpy/scipy versions.
- ``samples.jsonl``: one row per (student, arm) with the per-turn arrays (action, concept,
  learned, correct, flagged, cause, severity, latent vector, score vector, propagated drops) and
  every metric.
- ``mastery_sim_agg.csv``: mean, std and 95% t-CI per archetype (and pooled "all") x arm x metric.
- ``mastery_sim_reach.csv``: the share of students who truly learn the target, and who are also
  certified on it, with Wilson 95% CIs.
- ``mastery_sim_paired.csv``: the pairs in ``COMPARISONS``, per archetype x primary metric:
  bkt_severity_v2 against each other arm, and bkt_v2_noprop against bkt_plain (severity weighting
  alone: both are BKT without propagation and differ only in the misconception weights). Each row has:
  - mean difference (first arm - other) with a 95% t-CI;
  - wins/ties/losses (a win means the first arm is lower);
  - two-sided Wilcoxon signed-rank p over the non-tied pairs, Holm-adjusted within each comparison
    (16 tests: 4 archetypes x 4 primary metrics).
- ``summary.json``.

Usage:
    uv run python -m eval.bench_mastery_sim --smoke-test --seed 42
    uv run python -m eval.bench_mastery_sim --seed 42
    uv run python -m eval.bench_mastery_sim --seed 42 --severity-channel uninformative
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Sequence

from eval.config import ARTIFACTS_DIR, SMOKE_TEST_MAX_SAMPLES, add_common_args, make_run_config, set_global_seed
from eval.graph_metrics import TIE_TOLERANCE, holm_adjust, mean_ci
from eval.mastery_sim import (ARCHETYPE_ORDER, ARMS, DEFAULT_P_FLAG, DEFAULT_P_REVIEW, DEFAULT_TURNS, PRIMARY_ARM,
                              REFERENCE_ARM, SEVERITY_CHANNELS, SIM_VERSION, Student, arm_config, roster, sim_config,
                              simulate)

RUN_NAME = "mastery_sim"
DEFAULT_N_STUDENTS = 500
POOLED = "all"
# The two re-teaching metrics sit side by side: the false-reset count is v1's failure mode only, and
# the total also counts v2's (a known concept that still needs a second correct check).
PRIMARY_METRICS: tuple[str, ...] = ("rmse", "unnecessary_reteach_turns", "teach_turns_while_known",
                                    "turns_to_target_restricted")
SECONDARY_METRICS: tuple[str, ...] = ("turns_to_target", "false_resets", "premature_certification_turns",
                                      "turns_to_certified_target", "turns_to_certified_target_restricted",
                                      "n_flagged", "n_teach", "n_review")
AGG_METRICS = PRIMARY_METRICS + SECONDARY_METRICS
REACH_OUTCOMES: tuple[str, ...] = ("reached_target", "reached_certified_target")
METRIC_LABELS = {
    "unnecessary_reteach_turns": "False-reset re-teaching turns",
    "teach_turns_while_known": "Total teaching turns on known concepts (reset + slow certification)",
}
PAIRED_SHORT_NAMES = {"rmse": "rmse", "unnecessary_reteach_turns": "fr_reteach",
                      "teach_turns_while_known": "teach_known", "turns_to_target_restricted": "to_target"}
# Paired comparisons (first arm, other arm), each its own Holm family. The last one isolates
# severity weighting: both arms are BKT without propagation and differ only in the misconception
# weights (0.5 / 1 / 2 vs 1 / 1 / 1).
COMPARISONS: tuple[tuple[str, str], ...] = (
    (PRIMARY_ARM, "hard_reset_v1"), (PRIMARY_ARM, "bkt_v2_noprop"), (PRIMARY_ARM, "bkt_plain"),
    ("bkt_v2_noprop", "bkt_plain"),
)
COMPARISON_NOTES = {("bkt_v2_noprop", "bkt_plain"): "severity weighting alone: both arms are BKT without "
                                                    "propagation and differ only in the misconception weights"}
if any(a not in ARMS or b not in ARMS or a == b for a, b in COMPARISONS):
    raise ValueError(f"COMPARISONS must pair two different arms from {list(ARMS)}: {COMPARISONS}")
METRIC_DEFINITIONS = {
    "rmse": "sqrt(mean over turns x concepts of (stored score after the turn - latent 0/1 after the turn)^2); "
            "a missing score is 0.0",
    "unnecessary_reteach_turns": f"{METRIC_LABELS['unnecessary_reteach_turns']}: TEACH turns on a concept that is "
                                 "truly known and uncertified because of a false reset (its score fell below the "
                                 "threshold while the student knew it)",
    "turns_to_target_restricted": "first turn the target is truly known; turns + 1 if never",
    "turns_to_target": "first turn the target is truly known (students who never learn it are excluded)",
    "false_resets": "events where a truly known concept falls from >= threshold to < threshold",
    "premature_certification_turns": "concept-turns with score >= threshold while the concept is not known",
    "teach_turns_while_known": f"{METRIC_LABELS['teach_turns_while_known']}: TEACH turns on a concept the student "
                               "already knows, any cause (a false reset, or a known concept not yet certified)",
    "turns_to_certified_target": "first turn the target is truly known and scored >= threshold",
    "reached_target": "target truly known by the last turn (Wilson 95% CI)",
}


class SimulationAbort(RuntimeError):
    """A simulated trajectory broke an invariant or raised; the run stops."""


def run_name(channel: str) -> str:
    return RUN_NAME if channel == "informative" else f"{RUN_NAME}_{channel}"


def library_versions() -> dict[str, str]:
    import numpy
    import scipy

    return {"numpy": numpy.__version__, "scipy": scipy.__version__}


def _probability(text: str) -> float:
    value = float(text)
    if not (math.isfinite(value) and 0.0 <= value <= 1.0):
        raise argparse.ArgumentTypeError(f"must be a probability in [0, 1], got {text!r}")
    return value


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {text!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--n-students", type=_positive_int, default=DEFAULT_N_STUDENTS,
                   help=f"students, round-robin over the 4 archetypes (default {DEFAULT_N_STUDENTS} = 125 each)")
    p.add_argument("--turns", type=_positive_int, default=DEFAULT_TURNS, help="tutoring turns per student")
    p.add_argument("--arms", nargs="+", default=list(ARMS), choices=list(ARMS))
    p.add_argument("--severity-channel", default="informative", choices=list(SEVERITY_CHANNELS),
                   help="P(severity | cause) of Diagnoser flags; 'uninformative' is the sensitivity run")
    p.add_argument("--p-flag", type=_probability, default=DEFAULT_P_FLAG,
                   help="P(the Diagnoser flags a wrong answer as a misconception)")
    p.add_argument("--p-review", type=_probability, default=DEFAULT_P_REVIEW,
                   help="P(a turn reviews a certified concept instead of teaching)")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--progress-every", type=int, default=100, help="print progress every N students (0: off)")
    return p


def select_n_students(args: argparse.Namespace) -> int:
    """--n-students, capped at SMOKE_TEST_MAX_SAMPLES for a smoke test and at --max-samples."""
    limit = SMOKE_TEST_MAX_SAMPLES if args.smoke_test else None
    if args.max_samples:
        limit = min(limit, args.max_samples) if limit else args.max_samples
    return min(args.n_students, limit) if limit else args.n_students


# --------------------------------------------------------------------------- #
# One student
# --------------------------------------------------------------------------- #

def run_student(student: Student, arms: Sequence[str], logger, *, p_review: float, p_flag: float,
                channel: str) -> list[dict[str, Any]]:
    """Simulate ``student`` under every arm and log one row per arm. Any exception logs the offending
    row and raises ``SimulationAbort``."""
    rows = []
    for arm in arms:
        sample_id = f"{student.student_id}|{arm}"
        t0 = time.perf_counter()
        try:
            res = simulate(student, arm, p_review=p_review, p_flag=p_flag, channel=channel)
        except Exception as exc:  # noqa: BLE001 - logged, then the run fails
            logger.log_sample({
                "sample_id": sample_id, "student_id": student.student_id, "archetype": student.archetype,
                "student_index": student.index, "seed": student.seed, "arm": arm,
                "input": {"archetype": student.archetype, "turns": int(student.uniforms.shape[0]),
                          "p_review": p_review, "p_flag": p_flag, "severity_channel": channel},
                "partial": getattr(exc, "partial", None),
                "latency_ms": round((time.perf_counter() - t0) * 1000, 3),
                "error": f"{type(exc).__name__}: {exc}"})
            raise SimulationAbort(f"{sample_id}: {type(exc).__name__}: {exc}") from exc
        row = {"sample_id": sample_id, **res,
               "output": {"final_scores": res["final_scores"], "final_latent": res["final_latent"]},
               "scores": {m: res[m] for m in PRIMARY_METRICS},
               "latency_ms": round((time.perf_counter() - t0) * 1000, 3)}
        logger.log_sample(row)
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #

def _groups(rows: Sequence[dict[str, Any]], arms: Sequence[str]) -> Iterator[tuple[str, str, list[dict]]]:
    for archetype in (*ARCHETYPE_ORDER, POOLED):
        for arm in arms:
            grp = [r for r in rows if r["arm"] == arm and (archetype == POOLED or r["archetype"] == archetype)]
            if grp:
                yield archetype, arm, grp


def aggregate(rows: Sequence[dict[str, Any]], arms: Sequence[str]) -> list[dict[str, Any]]:
    """Mean / std / 95% t-CI of every metric per archetype (and pooled) x arm. ``n`` counts the
    students the metric applies to (``turns_to_target`` skips students who never reach it)."""
    out = []
    for archetype, arm, grp in _groups(rows, arms):
        for metric in AGG_METRICS:
            out.append({"archetype": archetype, "arm": arm, "metric": metric, "n_students": len(grp),
                        **mean_ci([r[metric] for r in grp])})
    return out


def reach_rates(rows: Sequence[dict[str, Any]], arms: Sequence[str]) -> list[dict[str, Any]]:
    from scipy.stats import binomtest

    out = []
    for archetype, arm, grp in _groups(rows, arms):
        for outcome in REACH_OUTCOMES:
            k, n = sum(bool(r[outcome]) for r in grp), len(grp)
            ci = binomtest(k, n).proportion_ci(confidence_level=0.95, method="wilson")
            out.append({"archetype": archetype, "arm": arm, "outcome": outcome, "k": k, "n": n,
                        "rate": k / n, "ci_lo": float(ci.low), "ci_hi": float(ci.high)})
    return out


def paired_diff(primary: Sequence[float], other: Sequence[float], tol: float = TIE_TOLERANCE) -> dict[str, Any]:
    """Paired comparison where lower is better: wins/ties/losses for ``primary``, the mean
    difference (primary - other) with a 95% t-CI, and the two-sided Wilcoxon signed-rank p over
    the non-tied pairs (None when every pair is tied)."""
    from scipy import stats

    if len(primary) != len(other) or not primary:
        raise ValueError(f"paired samples must be non-empty and of equal length ({len(primary)} vs {len(other)})")
    diffs = [float(a) - float(b) for a, b in zip(primary, other)]
    wins = sum(d < -tol for d in diffs)
    losses = sum(d > tol for d in diffs)
    nonzero = [d for d in diffs if abs(d) > tol]
    p = float(stats.wilcoxon(nonzero, zero_method="wilcox", alternative="two-sided").pvalue) if nonzero else None
    ci = mean_ci(diffs)
    return {"n": len(diffs), "mean_primary": sum(primary) / len(primary), "mean_other": sum(other) / len(other),
            "mean_diff": ci["mean"], "diff_ci_lo": ci["ci_lo"], "diff_ci_hi": ci["ci_hi"],
            "wins": wins, "ties": len(diffs) - wins - losses, "losses": losses, "wilcoxon_p": p}


def paired(rows: Sequence[dict[str, Any]], arms: Sequence[str]) -> list[dict[str, Any]]:
    """Every pair in ``COMPARISONS`` whose two arms both ran, on the same students. Holm-adjusted
    within each comparison (one family = one pair of arms, 4 archetypes x the primary metrics), so
    adding a comparison leaves the other families' adjusted p-values unchanged. The ``primary``
    field holds the pair's first arm."""
    by_key = {(r["arm"], r["student_id"]): r for r in rows}
    out = []
    for first, other in COMPARISONS:
        if first not in arms or other not in arms:
            continue
        students = [(r["student_id"], r["archetype"]) for r in rows if r["arm"] == first]
        family = []
        for archetype in ARCHETYPE_ORDER:
            ids = [sid for sid, a in students if a == archetype]
            if not ids:
                continue
            for metric in PRIMARY_METRICS:
                family.append({"archetype": archetype, "metric": metric, "primary": first, "vs": other,
                               **paired_diff([by_key[(first, s)][metric] for s in ids],
                                             [by_key[(other, s)][metric] for s in ids])})
        for r, adj in zip(family, holm_adjust([r["wilcoxon_p"] for r in family])):
            r["wilcoxon_p_holm"] = adj
            r["holm_family_size"] = sum(x["wilcoxon_p"] is not None for x in family)
        out.extend(family)
    return out


def write_csv(path: Path, rows: Sequence[dict[str, Any]]) -> None:
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fields = list(rows[0])
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})


# --------------------------------------------------------------------------- #
# Console tables
# --------------------------------------------------------------------------- #

def _fmt(r: dict | None, digits: int) -> str:
    if not r or r["mean"] is None:
        return "-"
    hw = r["half_width"]
    return f"{r['mean']:.{digits}f}" + (f"±{hw:.{digits}f}" if hw is not None else "")


def format_tables(agg: Sequence[dict], reach: Sequence[dict], pairs: Sequence[dict], arms: Sequence[str],
                  turns: int) -> str:
    look = {(r["archetype"], r["arm"], r["metric"]): r for r in agg}
    groups = [a for a in (*ARCHETYPE_ORDER, POOLED) if any(r["archetype"] == a for r in agg)]
    col, lab = 17, 26
    header = f"  {'':<{lab}}" + "".join(f"{a:>{col}}" for a in arms)
    lines: list[str] = []
    for metric, title, digits in (
            ("rmse", "RMSE, stored score vs latent mastery (mean ± 95% CI half-width; lower is better)", 3),
            ("unnecessary_reteach_turns", f"{METRIC_LABELS['unnecessary_reteach_turns']} (mean ± 95% CI)", 2),
            ("teach_turns_while_known", f"{METRIC_LABELS['teach_turns_while_known']} (mean ± 95% CI)", 2),
            ("turns_to_target_restricted",
             f"Turns until the target is truly learned (restricted mean: never = {turns + 1})", 2),
            ("false_resets", "False resets: a known concept dropped below 0.8 (mean ± 95% CI)", 2),
            ("premature_certification_turns", "Premature certification: concept-turns >= 0.8 while not known", 2)):
        lines += ["", title, header]
        for g in groups:
            lines.append(f"  {g:<{lab}}" + "".join(f"{_fmt(look.get((g, a, metric)), digits):>{col}}" for a in arms))
    rl = {(r["archetype"], r["arm"], r["outcome"]): r for r in reach}
    lines += ["", f"Target truly learned by turn {turns}, % [Wilson 95% CI]", header]
    for g in groups:
        cells = []
        for a in arms:
            r = rl.get((g, a, "reached_target"))
            cells.append("-" if r is None else f"{100 * r['rate']:.0f} [{100 * r['ci_lo']:.0f},{100 * r['ci_hi']:.0f}]")
        lines.append(f"  {g:<{lab}}" + "".join(f"{c:>{col}}" for c in cells))
    if pairs:
        pcol = 30
        pl = {(p["archetype"], p["metric"], p["primary"], p["vs"]): p for p in pairs}
        present = list(dict.fromkeys((p["primary"], p["vs"]) for p in pairs))
        for i, first in enumerate(dict.fromkeys(a for a, _ in present)):        # one block per first arm
            vs = [b for a, b in present if a == first]
            lines += ["", f"Paired {first} vs {'each arm' if len(vs) > 1 else vs[0]}: mean diff ({first} - other), "
                          f"W/T/L (win = {first} lower), Holm-adjusted Wilcoxon p"]
            lines += [f"  {COMPARISON_NOTES[(first, b)]}" for b in vs if (first, b) in COMPARISON_NOTES]
            if i == 0:
                lines.append("  " + "; ".join(f"{PAIRED_SHORT_NAMES[m]} = {label}" for m, label in METRIC_LABELS.items()))
            lines.append(f"  {'':<{lab + 12}}" + "".join(f"{a:>{pcol}}" for a in vs))
            for g in ARCHETYPE_ORDER:
                for metric in PRIMARY_METRICS:
                    cells = []
                    for a in vs:
                        p = pl.get((g, metric, first, a))
                        if p is None:
                            cells.append("-")
                            continue
                        ph = p["wilcoxon_p_holm"]
                        diff = f"{p['mean_diff']:+.4f}" if metric == "rmse" else f"{p['mean_diff']:+.2f}"
                        cells.append(f"{diff} {p['wins']}/{p['ties']}/{p['losses']} "
                                     f"p={'n/a' if ph is None else f'{ph:.1e}'}")
                    if any(c != "-" for c in cells):
                        lines.append(f"  {g:<{lab}}{PAIRED_SHORT_NAMES[metric]:<12}"
                                     + "".join(f"{c:>{pcol}}" for c in cells))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    hash_seed_at_start = os.environ.get("PYTHONHASHSEED")
    set_global_seed(args.seed)

    from eval.logger import RunLogger

    arms = [a for a in ARMS if a in args.arms]
    n_students = select_n_students(args)
    students = roster(n_students, args.seed, args.turns)
    per_archetype = {a: sum(s.archetype == a for s in students) for a in ARCHETYPE_ORDER}
    name = run_name(args.severity_channel)
    cfg = make_run_config(name, args, sim_version=SIM_VERSION, n_students=n_students, turns=args.turns, arms=arms,
                          severity_channel=args.severity_channel, p_flag=args.p_flag, p_review=args.p_review)
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "simulator": sim_config(turns=args.turns, p_review=args.p_review, p_flag=args.p_flag,
                                channel=args.severity_channel),
        "arms": arm_config(arms),
        "primary_arm": PRIMARY_ARM,
        "reference_arm": REFERENCE_ARM,
        "paired_comparisons": [[a, b] for a, b in COMPARISONS if a in arms and b in arms],
        "students": {"n": n_students, "per_archetype": per_archetype},
        "metric_definitions": METRIC_DEFINITIONS,
        "statistics": {"ci": "Student-t 95% CI of the mean (eval.graph_metrics.mean_ci)",
                       "reach_ci": "Wilson 95% score interval (scipy.stats.binomtest)",
                       "paired_test": "two-sided Wilcoxon signed-rank over non-tied pairs (zero_method='wilcox')",
                       "multiplicity": f"Holm within each comparison (one family per pair in paired_comparisons): "
                                       f"{len(ARCHETYPE_ORDER)} archetypes x {len(PRIMARY_METRICS)} primary metrics",
                       "tie_tolerance": TIE_TOLERANCE},
        "library_versions": library_versions(),
        "python_hash_seed_at_start": hash_seed_at_start,
        "hash_seed_independence": "no output depends on set or hash order; checked by tests/test_mastery_sim.py "
                                  "(subprocess under a different PYTHONHASHSEED)",
        "llm_cache": "not applicable: no LLM or embedding calls",
    })
    print(f"{name}: {n_students} students ({', '.join(f'{a} {n}' for a, n in per_archetype.items())}) x "
          f"{len(arms)} arms ({', '.join(arms)}); {args.turns} turns; severity channel {args.severity_channel}; "
          f"p_flag={args.p_flag}; p_review={args.p_review}")
    print(f"Artifacts: {logger.dir}")

    rows: list[dict[str, Any]] = []
    failure: SimulationAbort | None = None
    t0 = time.perf_counter()
    for i, student in enumerate(students, 1):
        try:
            rows.extend(run_student(student, arms, logger, p_review=args.p_review, p_flag=args.p_flag,
                                    channel=args.severity_channel))
        except SimulationAbort as exc:
            failure = exc
            break
        if args.progress_every and (i % args.progress_every == 0 or i == n_students):
            print(f"  [{i}/{n_students}] {student.student_id}  elapsed {time.perf_counter() - t0:.1f}s", flush=True)

    if failure is not None:
        logger.finalize({"aborted": f"{type(failure.__cause__).__name__}: {failure}",
                         "n_rows_before_failure": len(rows)},
                        notes="ABORTED: fail-loud rule triggered; do not report these numbers.", quiet=True)
        print(f"\nFAILED RUN ({type(failure.__cause__).__name__}): {failure}")
        print(f"Offending row is in {logger.samples_path}")
        return 1

    agg = aggregate(rows, arms)
    reach = reach_rates(rows, arms)
    pairs = paired(rows, arms)
    write_csv(logger.dir / "mastery_sim_agg.csv", agg)
    write_csv(logger.dir / "mastery_sim_reach.csv", reach)
    write_csv(logger.dir / "mastery_sim_paired.csv", pairs)
    turn_checks = len(rows) * args.turns
    metrics = {
        "n_students": n_students, "n_rows": len(rows), "arms": arms, "per_archetype": per_archetype,
        "severity_channel": args.severity_channel, "p_flag": args.p_flag, "p_review": args.p_review,
        "invariants": {"student_turns_checked": turn_checks, "violations": 0},
        "bench_wall_time_s": round(time.perf_counter() - t0, 3),
        "aggregates": agg, "reach": reach, "paired": pairs,
    }
    logger.finalize(metrics, notes="smoke test: not a benchmark result" if cfg.smoke_test else None, quiet=True)

    print(format_tables(agg, reach, pairs, arms, args.turns))
    print("")
    print(f"INVARIANTS: 0 violations in {turn_checks} student-turns (BKT scores in [0.01, 0.99], v1 scores in "
          f"{{0, 1}}, prerequisite gating, no forgetting, no NaN)")
    print(f"Wall time {metrics['bench_wall_time_s']}s. Artifacts: {logger.dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
