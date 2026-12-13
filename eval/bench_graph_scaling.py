"""
MSMS-CPO scaling benchmark on synthetic prerequisite DAGs (pure CPU, no LLM calls).

Arms (``eval/graph_planners.py``): msms_cpo (src, v2), msms_cpo_v1 (frozen), bfs_baseline,
indep_dijkstra, topo_greedy. All of them are evaluated under the same Eq. 1 cost table. The
grid is V x density x |W| x trials (``eval/dag_generator.py``), and every instance runs
through every arm.

For V <= --exact-max-v, a MILP oracle (``eval/exact_opt.py``) gives the proven optimum.
Any arm whose cost falls below it aborts the run.

Fail-loud rules: a planner exception, any prerequisite-integrity violation, a cost below the
proven optimum, an oracle that raises or returns any status but "optimal" (including a time
limit: gap statistics need a proven optimum on every instance), or a non-positive reference cost
(BFS plan or optimum, which would make a percentage undefined) writes the offending rows, then
stops the run with exit code 1.

Frozen v1 iterates Python sets, so its emitted paths depend on the string-hash seed. The bench
therefore relaunches itself with PYTHONHASHSEED=--seed (skip this with --in-process), which
makes every artifact bit-reproducible.

Artifacts (``eval/artifacts/<run_id>/``):
- ``config.json``: run config, generator parameters, arms, cost lambdas, oracle settings, hash seed,
  and the numpy / scipy / HiGHS versions.
- ``samples.jsonl``: one row per (instance, arm) with params, paths, study sequence, every
  metric, integrity detail, oracle cost, chosen nodes (``oracle_nodes``) and gap, and runtime_ms.
- ``instances.jsonl.gz``: full planner inputs per instance (edges, S, W, mu, delta) plus hashes.
- ``graph_scaling_agg.csv``: mean, std and 95% t-CI per metric, at levels cell (V, density, |W|),
  V_density and sinks_density.
- ``graph_scaling_paired.csv``: msms_cpo against each other arm (wins/ties/losses, % saving
  with CI, Wilcoxon p, Holm-adjusted p).
- ``summary.json``.

Usage:
    uv run python -m eval.bench_graph_scaling --smoke-test --seed 42
    uv run python -m eval.bench_graph_scaling --seed 42
    uv run python -m eval.bench_graph_scaling --sizes 20 50 --trials 5 --planners msms_cpo bfs_baseline
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Sequence

from eval.config import ARTIFACTS_DIR, REPO_ROOT, SMOKE_TEST_MAX_SAMPLES, add_common_args, make_run_config, set_global_seed
from eval.dag_generator import (DENSITIES, SINK_COUNTS, SIZES, SMOKE_GRID, TRIALS, ScalingInstance, assert_dag,
                                generate_instance, generator_config, iter_grid)
from eval.graph_metrics import (TIE_TOLERANCE, OracleBoundError, PrerequisiteIntegrityError, check_integrity,
                                closure_rate, group_rows, holm_adjust, mean_ci, paired_compare, plan_cost,
                                redundant_visits)
from eval.graph_planners import ARMS, PRIMARY_ARM, REFERENCE_ARM, WarmUpError, run_arm, warm_up

RUN_NAME = "graph_scaling"
HASHSEED_MARKER = "GRAPH_SCALING_HASHSEED_PINNED"
ORACLE_TOL_ABS = 1e-6
METRICS: tuple[str, ...] = ("total_cognitive_cost", "cost_reduction_vs_bfs_pct", "redundant_nodes_visited",
                            "runtime_ms", "n_studied", "closure_rate", "opt_gap_pct", "prerequisite_integrity")
AGG_LEVELS: dict[str, tuple[str, ...]] = {
    "cell": ("V", "density", "n_sinks"),
    "V_density": ("V", "density"),
    "sinks_density": ("n_sinks", "density"),
    "V": ("V",),
    "n_sinks": ("n_sinks",),
    "all": (),
}
PAIRED_LEVELS = ("V_density", "sinks_density", "V", "n_sinks", "all")


class PlannerError(RuntimeError):
    """A planner raised; the run stops."""


class OracleStatusError(RuntimeError):
    """The exact oracle raised, or returned any status but "optimal"; the run stops."""


class DegenerateCostError(RuntimeError):
    """A reference cost (BFS plan or proven optimum) is not a positive finite number, so a
    percentage against it is undefined; the run stops."""


def library_versions() -> dict[str, str]:
    """numpy, scipy and the HiGHS build inside scipy (the MILP oracle's solver)."""
    import numpy
    import scipy

    out = {"numpy": numpy.__version__, "scipy": scipy.__version__}
    try:
        from scipy.optimize._highspy import _core  # private module: the HiGHS build scipy ships
        out["highs"] = f"{_core.HIGHS_VERSION_MAJOR}.{_core.HIGHS_VERSION_MINOR}.{_core.HIGHS_VERSION_PATCH}"
    except (ImportError, AttributeError) as exc:
        out["highs"] = f"unavailable: {type(exc).__name__}: {exc}"
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--sizes", type=int, nargs="+", default=list(SIZES), help="graph sizes V")
    p.add_argument("--densities", nargs="+", default=list(DENSITIES), choices=list(DENSITIES))
    p.add_argument("--sinks", type=int, nargs="+", default=list(SINK_COUNTS), help="weak-sink counts |W|")
    p.add_argument("--trials", type=int, default=TRIALS, help="seeded trials per (V, density, |W|)")
    p.add_argument("--planners", nargs="+", default=list(ARMS), choices=list(ARMS))
    p.add_argument("--exact-max-v", type=int, default=100, help="solve the exact MILP optimum when V <= this (0: off)")
    p.add_argument("--exact-time-limit", type=float, default=60.0, help="seconds per MILP solve")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--in-process", action="store_true",
                   help="run here instead of relaunching with PYTHONHASHSEED pinned to --seed")
    p.add_argument("--progress-every", type=int, default=25)
    return p


def select_cells(args: argparse.Namespace) -> list[tuple[int, str, int, int]]:
    if args.smoke_test:
        cells = list(iter_grid(**SMOKE_GRID))
    else:
        cells = list(iter_grid(args.sizes, args.densities, args.sinks, args.trials))
    limit = SMOKE_TEST_MAX_SAMPLES if args.smoke_test else None
    if args.max_samples:
        limit = min(limit, args.max_samples) if limit else args.max_samples
    return cells[:limit] if limit else cells


# --------------------------------------------------------------------------- #
# One instance
# --------------------------------------------------------------------------- #

def evaluate_instance(inst: ScalingInstance, arms: Sequence[str], logger, *, exact_max_v: int,
                      exact_time_limit: float, instances_fh=None) -> tuple[list[dict[str, Any]], dict | None]:
    """Run every arm on ``inst``, log one row per arm, then raise if any rule was broken."""
    from eval.exact_opt import solve_exact
    from src.pathing.msms import cognitive_cost_table

    graph, mastered = inst.graph, set(inst.sources)
    assert_dag(graph)                                   # Kahn again, right before planning
    record = inst.to_record()
    if instances_fh is not None:
        instances_fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    costs = cognitive_cost_table(graph, inst.mastery, inst.sources, inst.difficulty)
    base = {"instance_id": inst.instance_id, "V": inst.V, "E": inst.meta["E"], "density": inst.density,
            "n_sinks": inst.n_sinks, "trial": inst.trial, "seed": inst.seed, "attempts": inst.attempts,
            "graph_sha256": record["graph_sha256"], "instance_sha256": record["instance_sha256"],
            "mastered_frac": inst.meta["mastered_frac"], "n_sources": len(mastered),
            "avg_in_degree_nonroot": inst.meta["avg_in_degree_nonroot"],
            "input": {"targets": inst.targets, "sources": inst.sources}}
    problems: list[Exception] = []
    oracle = None
    if exact_max_v and inst.V <= exact_max_v:
        try:
            oracle = solve_exact(graph, inst.sources, inst.targets, costs, time_limit_s=exact_time_limit)
        except Exception as exc:  # noqa: BLE001 - logged, then the run fails
            logger.log_sample({**base, "sample_id": f"{inst.instance_id}|exact_opt", "planner": "exact_opt",
                               "error": f"{type(exc).__name__}: {exc}"})
            raise OracleStatusError(f"{inst.instance_id}: exact oracle raised {type(exc).__name__}: {exc}") from exc
        if oracle["status"] != "optimal":
            problems.append(OracleStatusError(
                f"{inst.instance_id}: exact oracle status {oracle['status']!r} ({oracle.get('message')}); "
                f"every instance with V <= --exact-max-v needs a proven optimum"))
    opt_cost = oracle["cost"] if oracle is not None else None
    base.update({"opt_cost": opt_cost, "opt_status": oracle["status"] if oracle is not None else None,
                 "opt_runtime_ms": oracle["runtime_ms"] if oracle is not None else None,
                 "oracle_nodes": oracle["nodes"] if oracle is not None else None,
                 "oracle_solver_objective": oracle.get("solver_objective") if oracle is not None else None})

    outs = {}
    for arm in arms:
        try:
            outs[arm] = run_arm(arm, inst)
        except Exception as exc:  # noqa: BLE001 - logged, then the run fails
            logger.log_sample({**base, "sample_id": f"{inst.instance_id}|{arm}", "planner": arm,
                               "error": f"{type(exc).__name__}: {exc}"})
            raise PlannerError(f"{inst.instance_id} {arm}: {type(exc).__name__}: {exc}") from exc

    bfs_cost = plan_cost(outs[REFERENCE_ARM].sequence, costs) if REFERENCE_ARM in outs else None
    def reference(name: str, value: float | None) -> float | None:
        """``value`` as a percentage base. Targets are never mastered, so every plan costs >= COST_FLOOR:
        a reference that is 0, negative or NaN is a bug, recorded as a problem (the run stops)."""
        if value is not None and not (math.isfinite(value) and value > 0):
            problems.append(DegenerateCostError(f"{inst.instance_id}: {name} = {value!r}; "
                                                f"percentages against it are undefined"))
            return None
        return value

    bfs_ref = reference("bfs_baseline plan cost", bfs_cost)
    opt_ref = reference("proven optimum", opt_cost)
    rows = []
    for arm, out in outs.items():
        cost = plan_cost(out.sequence, costs)
        integ = check_integrity(graph, mastered, inst.targets, out.paths, out.sequence)
        row = {
            **base, "sample_id": f"{inst.instance_id}|{arm}", "planner": arm,
            "output": out.sequence, "paths": out.paths,
            "total_cognitive_cost": cost,
            "cost_reduction_vs_bfs_pct": 100.0 * (bfs_ref - cost) / bfs_ref if bfs_ref is not None else None,
            "redundant_nodes_visited": redundant_visits(out.paths, mastered),
            "n_studied": len(out.sequence), "n_paths": len(out.paths),
            "closure_rate": closure_rate(out.sequence, graph, mastered),
            "prerequisite_integrity": integ["pct"], "integrity": integ,
            "opt_gap_pct": 100.0 * (cost - opt_ref) / opt_ref if opt_ref is not None else None,
            "runtime_ms": out.runtime_ms, "latency_ms": out.runtime_ms,
            "planner_info": out.info,
        }
        logger.log_sample(row)
        rows.append(row)
        if not integ["ok"]:
            problems.append(PrerequisiteIntegrityError(
                f"{inst.instance_id} {arm}: prerequisite integrity {integ['pct']:.4f}% "
                f"violations={integ['violations']} examples={integ['examples']}"))
        if opt_cost is not None and cost < opt_cost - max(ORACLE_TOL_ABS, 1e-9 * opt_cost):
            problems.append(OracleBoundError(f"{inst.instance_id} {arm}: cost {cost!r} < proven optimum {opt_cost!r}"))
    if problems:
        raise problems[0].__class__("; ".join(str(p) for p in problems))
    return rows, oracle


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #

def _sort_key(keys: Sequence[str], gkey: tuple) -> tuple:
    out = []
    for k, v in zip(keys, gkey):
        if k == "density":
            out.append(DENSITIES.index(v) if v in DENSITIES else 99)
        elif k == "planner":
            out.append(ARMS.index(v) if v in ARMS else 99)
        else:
            out.append(v)
    return tuple(out)


def aggregate(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mean / std / 95% t-CI of every metric per planner at every level in ``AGG_LEVELS``."""
    out = []
    for level, keys in AGG_LEVELS.items():
        gkeys = (*keys, "planner")
        groups = group_rows(rows, gkeys)
        for gkey in sorted(groups, key=lambda g: _sort_key(gkeys, g)):
            grp = groups[gkey]
            for metric in METRICS:
                ci = mean_ci([r.get(metric) for r in grp if r.get(metric) is not None])
                if ci["n"] == 0:
                    continue
                out.append({"level": level, **{k: None for k in ("V", "density", "n_sinks")},
                            **dict(zip(keys, gkey[:-1])), "planner": gkey[-1], "metric": metric, **ci})
    return out


def paired(rows: Sequence[dict[str, Any]], arms: Sequence[str]) -> list[dict[str, Any]]:
    """msms_cpo against each other arm on the same instances; Holm-adjusted within each level."""
    if PRIMARY_ARM not in arms:
        return []
    out = []
    for level in PAIRED_LEVELS:
        keys = AGG_LEVELS[level]
        level_rows = []
        groups = group_rows(rows, keys)
        for gkey in sorted(groups, key=lambda g: _sort_key(keys, g)):
            cost: dict[str, dict[str, float]] = {}
            for r in groups[gkey]:
                cost.setdefault(r["planner"], {})[r["instance_id"]] = r["total_cognitive_cost"]
            for other in arms:
                if other == PRIMARY_ARM or other not in cost:
                    continue
                ids = sorted(set(cost[PRIMARY_ARM]) & set(cost[other]))
                pc = paired_compare([cost[PRIMARY_ARM][i] for i in ids], [cost[other][i] for i in ids])
                level_rows.append({"level": level, **{k: None for k in ("V", "density", "n_sinks")},
                                   **dict(zip(keys, gkey)), "primary": PRIMARY_ARM, "vs": other,
                                   "n": pc["n"], "wins": pc["wins"], "ties": pc["ties"], "losses": pc["losses"],
                                   "mean_cost_diff": pc["mean_diff"],
                                   "pct_saving_mean": pc["pct_saving"]["mean"],
                                   "pct_saving_ci_lo": pc["pct_saving"]["ci_lo"],
                                   "pct_saving_ci_hi": pc["pct_saving"]["ci_hi"],
                                   "wilcoxon_p": pc["wilcoxon_p"]})
        for r, adj in zip(level_rows, holm_adjust([r["wilcoxon_p"] for r in level_rows])):
            r["wilcoxon_p_holm"] = adj
        out.extend(level_rows)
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

def _lookup(agg: Sequence[dict], level: str, metric: str) -> dict[tuple, dict]:
    keys = AGG_LEVELS[level]
    return {(*(r[k] for k in keys), r["planner"]): r for r in agg if r["level"] == level and r["metric"] == metric}


def _fmt_ci(r: dict | None, digits: int = 3) -> str:
    if not r or r["mean"] is None:
        return "-"
    hw = r["half_width"]
    return f"{r['mean']:.{digits}f}" + (f"±{hw:.{digits}f}" if hw is not None else "")


def format_tables(agg: Sequence[dict], pairs: Sequence[dict], rows: Sequence[dict], arms: Sequence[str]) -> str:
    lines: list[str] = []
    vd = sorted({(r["V"], r["density"]) for r in rows}, key=lambda k: _sort_key(("V", "density"), k))
    col = 19

    def table(title: str, metric: str, level: str, keys_list, label, show_arms, digits=3):
        look = _lookup(agg, level, metric)
        lines.append("")
        lines.append(title)
        lines.append(f"  {'':<14}" + "".join(f"{a:>{col}}" for a in show_arms))
        for k in keys_list:
            lines.append(f"  {label(k):<14}" + "".join(f"{_fmt_ci(look.get((*k, a)), digits):>{col}}" for a in show_arms))

    vd_label = lambda k: f"V={k[0]:<4}{k[1]}"
    table("Total cognitive cost (mean ± 95% CI half-width; lower is better)", "total_cognitive_cost",
          "V_density", vd, vd_label, arms)
    opt = _lookup(agg, "V_density", "opt_gap_pct")
    if opt:
        table("Gap to proven optimum, % (exact MILP; V <= --exact-max-v)", "opt_gap_pct", "V_density",
              [k for k in vd if any((*k, a) in opt for a in arms)], vd_label, arms, 2)
    others = [a for a in arms if a != REFERENCE_ARM]
    table("Cost reduction vs bfs_baseline, % (mean ± 95% CI; higher is better)", "cost_reduction_vs_bfs_pct",
          "V_density", vd, vd_label, others, 2)
    table("Planning runtime, ms (mean ± 95% CI)", "runtime_ms", "V_density", vd, vd_label, arms, 2)
    table("Redundant node visits (mean)", "redundant_nodes_visited", "V_density", vd, vd_label, arms, 2)
    table("closure_rate: share of studied concepts with ALL prerequisites met (reported, not asserted)",
          "closure_rate", "V_density", vd, vd_label, arms, 3)
    sinks = sorted({(r["n_sinks"], r["density"]) for r in rows}, key=lambda k: _sort_key(("n_sinks", "density"), k))
    table("Cost reduction vs bfs_baseline by |W|, % (pooled over V)", "cost_reduction_vs_bfs_pct",
          "sinks_density", sinks, lambda k: f"|W|={k[0]:<3}{k[1]}", others, 2)

    if pairs:
        vs = [a for a in arms if a != PRIMARY_ARM]
        lines.append("")
        lines.append(f"Paired {PRIMARY_ARM} vs each arm: wins/ties/losses (Holm-adjusted Wilcoxon p)")
        lines.append(f"  {'':<14}" + "".join(f"{a:>{col + 4}}" for a in vs))
        for level, keys_list, label in (("V_density", vd, vd_label),
                                        ("sinks_density", sinks, lambda k: f"|W|={k[0]:<3}{k[1]}"),
                                        ("all", [()], lambda k: "all")):
            keys = AGG_LEVELS[level]
            look = {(*(p[k] for k in keys), p["vs"]): p for p in pairs if p["level"] == level}
            for k in keys_list:
                cells = []
                for a in vs:
                    p = look.get((*k, a))
                    if p is None:
                        cells.append("-")
                        continue
                    ph = p["wilcoxon_p_holm"]
                    cells.append(f"{p['wins']}/{p['ties']}/{p['losses']} ({'n/a' if ph is None else f'{ph:.1e}'})")
                lines.append(f"  {label(k):<14}" + "".join(f"{c:>{col + 4}}" for c in cells))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    argv_list = sys.argv[1:] if argv is None else list(argv)
    args = build_parser().parse_args(argv_list)
    if not args.in_process and os.environ.get(HASHSEED_MARKER) != str(args.seed):
        env = {**os.environ, "PYTHONHASHSEED": str(args.seed), HASHSEED_MARKER: str(args.seed)}
        return subprocess.run([sys.executable, "-m", "eval.bench_graph_scaling", *argv_list],
                              cwd=REPO_ROOT, env=env).returncode
    pinned_hash_seed = os.environ.get("PYTHONHASHSEED") if os.environ.get(HASHSEED_MARKER) == str(args.seed) else None
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    set_global_seed(args.seed)

    from eval.logger import RunLogger
    from src.pathing.msms import DEFAULT_LAMBDAS

    cells = select_cells(args)
    arms = [a for a in ARMS if a in args.planners]
    if not cells or not arms:
        print("Nothing to run.")
        return 1
    cfg = make_run_config(RUN_NAME, args, n_instances=len(cells), planners=arms,
                          sizes=sorted({c[0] for c in cells}), densities=sorted({c[1] for c in cells}),
                          sinks=sorted({c[2] for c in cells}), trials=args.trials if not args.smoke_test else 1)
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "generator": generator_config(),
        "planners": arms,
        "cost_function": {"formula": "c(v) = l1*(1 - mu) + l2*delta + l3*outdeg/max_outdeg; 0 for mastered",
                          "lambdas": DEFAULT_LAMBDAS, "source": "src.pathing.msms.cognitive_cost_table"},
        "exact_oracle": {"max_v": args.exact_max_v, "time_limit_s": args.exact_time_limit,
                         "solver": "scipy.optimize.milp (HiGHS), mip_rel_gap=0",
                         "fail_loud": "any status but 'optimal' (incl. time limit) or an oracle exception stops the run"},
        "library_versions": library_versions(),
        "integrity": "path-order semantics asserted (I1 order, I2 grounding, I3 coverage, I4 paths); "
                     "closure_rate reported, not asserted",
        "python_hash_seed": pinned_hash_seed,
        "tie_tolerance": TIE_TOLERANCE,
    })
    print(f"{RUN_NAME}: {len(cells)} instances x {len(arms)} arms ({', '.join(arms)}); "
          f"exact oracle for V <= {args.exact_max_v}; PYTHONHASHSEED={pinned_hash_seed or 'not pinned'}")
    print(f"Artifacts: {logger.dir}")

    rows: list[dict[str, Any]] = []
    oracle_stats = {"attempted": 0, "optimal": 0, "other_status": {}}
    failure: Exception | None = None
    try:
        warm_up(arms)
    except WarmUpError as exc:
        logger.log_sample({"sample_id": f"warm_up|{exc.arm}", "planner": exc.arm, "error": str(exc)})
        failure = PlannerError(str(exc))
    t0 = time.perf_counter()
    with gzip.open(logger.dir / "instances.jsonl.gz", "wt", encoding="utf-8") as inst_fh:
        for i, (V, density, n_sinks, trial) in enumerate([] if failure else cells, 1):
            inst = generate_instance(V, density, n_sinks, trial, base_seed=args.seed)
            try:
                inst_rows, oracle = evaluate_instance(inst, arms, logger, exact_max_v=args.exact_max_v,
                                                      exact_time_limit=args.exact_time_limit, instances_fh=inst_fh)
            except (PrerequisiteIntegrityError, OracleBoundError, OracleStatusError, DegenerateCostError,
                    PlannerError) as exc:
                failure = exc
                break
            rows.extend(inst_rows)
            if oracle is not None:
                oracle_stats["attempted"] += 1
                if oracle["status"] == "optimal":
                    oracle_stats["optimal"] += 1
                else:
                    oracle_stats["other_status"][oracle["status"]] = oracle_stats["other_status"].get(oracle["status"], 0) + 1
            if args.progress_every and (i % args.progress_every == 0 or i == len(cells)):
                print(f"  [{i}/{len(cells)}] {inst.instance_id}  elapsed {time.perf_counter() - t0:.1f}s", flush=True)

    if failure is not None:
        logger.finalize({"aborted": f"{type(failure).__name__}: {failure}", "n_rows_before_failure": len(rows)},
                        notes="ABORTED: fail-loud rule triggered; do not report these numbers.", quiet=True)
        print(f"\nFAILED RUN ({type(failure).__name__}): {failure}")
        print(f"Offending rows are in {logger.samples_path}")
        return 1

    agg = aggregate(rows)
    pairs = paired(rows, arms)
    write_csv(logger.dir / "graph_scaling_agg.csv", agg)
    write_csv(logger.dir / "graph_scaling_paired.csv", pairs)
    integrity_min = min(r["prerequisite_integrity"] for r in rows)
    metrics = {
        "n_instances": len({r["instance_id"] for r in rows}), "n_rows": len(rows), "arms": arms,
        "integrity": {"rows_at_100pct": sum(r["prerequisite_integrity"] == 100.0 for r in rows),
                      "min_pct": integrity_min},
        "oracle": oracle_stats,
        "bench_wall_time_s": round(time.perf_counter() - t0, 3),
        "aggregates_V_density": [r for r in agg if r["level"] in ("V_density", "sinks_density", "all")],
        "paired": pairs,
    }
    notes = "smoke test: not a benchmark result" if cfg.smoke_test else None
    logger.finalize(metrics, notes=notes, quiet=True)

    print(format_tables(agg, pairs, rows, arms))
    print("")
    print(f"INTEGRITY: {metrics['integrity']['rows_at_100pct']}/{len(rows)} rows at 100.0% prerequisite integrity "
          f"(min {integrity_min:.1f}%)")
    print(f"ORACLE: {oracle_stats['optimal']}/{oracle_stats['attempted']} instances solved to proven optimality; "
          f"no arm below OPT; other statuses: {oracle_stats['other_status'] or 'none'}")
    print(f"Wall time {metrics['bench_wall_time_s']}s. Artifacts: {logger.dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
