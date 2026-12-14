"""
Calibrate the Tier-1 router's acceptance threshold tau on the VAL split (Phase 4). Offline: it
reads a logged ``eval.bench_router`` val run and makes no model calls.

Rule (LLM parity). For each tau on the grid 0.50, 0.51, ..., 0.99, Tier 1 *accepts* a val message
when its confidence ``max(p, 1 - p) >= tau``. On the accepted messages, compare Tier-1 accuracy
(``router_v2_tier1_only`` arm) with the v1 LLM router's accuracy on the same messages
(``router_v1_llm`` arm). tau* is the smallest grid value such that

* at least ``--min-accepted`` (default 10) messages are accepted, and
* Tier-1 accuracy >= v1 accuracy at tau* and at every larger grid value that still accepts at
  least ``--min-accepted`` messages.

If no grid value qualifies, tau is stored as null and Tier 1 never decides on its own: every
non-rule message then goes to the LLM. Messages decided by a Tier-1 rule (continuation, v1's
definition shortcut) do not depend on tau and are excluded.

The val run must be a complete, error-free, non-smoke val run of both arms, made with the same
split file and the same trained artifact (checked through the artifact's training run id).
Complete means: no ``--max-samples``, its ``sample_qids`` are exactly the val split's items, and
each arm logged a sample for every one of them (so tau is never fitted on a subset of val). The
artifact's ``calibration`` field is then filled in. A smoke run only writes its run directory.

Usage:
    uv run python -m eval.calibrate_router --val-run <router_bench_val run id> --seed 42
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from eval.config import ARTIFACTS_DIR, add_common_args, make_run_config, set_global_seed
from eval.logger import RunLogger
from eval.router_splits import load_router_split, router_items

TAU_GRID = tuple(float(x) for x in np.round(np.arange(0.50, 0.995, 0.01), 2))
MIN_ACCEPTED = 10
V1_ARM, T1_ARM = "router_v1_llm", "router_v2_tier1_only"
SELECTION_RULE = ("smallest tau with >= min_accepted accepted val messages whose Tier-1 accuracy is >= the v1 LLM "
                  "accuracy on the same messages, the condition also holding at every larger grid tau that accepts "
                  ">= min_accepted messages; none -> tau null (Tier 1 never accepts)")


def coverage_curve(conf: Sequence[float], t1_correct: Sequence[bool], llm_correct: Sequence[bool],
                   grid: Sequence[float] = TAU_GRID) -> list[dict[str, Any]]:
    conf_a = np.asarray(conf, dtype=float)
    t1 = np.asarray(t1_correct, dtype=bool)
    llm = np.asarray(llm_correct, dtype=bool)
    n = len(conf_a)
    rows = []
    for tau in grid:
        acc = conf_a >= tau - 1e-12
        k = int(acc.sum())
        a_t1 = float(t1[acc].mean()) if k else None
        a_llm = float(llm[acc].mean()) if k else None
        hybrid = float(np.where(acc, t1, llm).mean()) if n else None
        rows.append({"tau": tau, "n_accepted": k, "coverage": k / n if n else None,
                     "tier1_accuracy": a_t1, "llm_accuracy": a_llm,
                     "parity": (a_t1 is not None and a_t1 >= a_llm),
                     "hybrid_accuracy_val": hybrid, "fallback_rate_val": 1 - k / n if n else None})
    return rows


def choose_tau(curve: Sequence[dict[str, Any]], min_accepted: int = MIN_ACCEPTED) -> float | None:
    """The LLM-parity rule (see module docstring) applied to a coverage curve sorted by tau."""
    rows = sorted(curve, key=lambda r: r["tau"])
    for i, row in enumerate(rows):
        if row["n_accepted"] < min_accepted or not row["parity"]:
            continue
        if all(r["parity"] for r in rows[i:] if r["n_accepted"] >= min_accepted):
            return row["tau"]
    return None


def load_val_run(run_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    samples = [json.loads(line) for line in (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines() if line]
    return config, samples


def coverage_problems(config: dict[str, Any], samples: Sequence[dict[str, Any]],
                      val_qids: Sequence[str]) -> list[str]:
    """Why the run does not cover the whole val split (empty list if it does)."""
    problems = []
    expected = set(val_qids)
    if (config.get("run") or {}).get("max_samples"):
        problems.append(f"the run used --max-samples {config['run']['max_samples']}")
    logged = config.get("sample_qids")
    if logged is None:
        problems.append("the run config has no sample_qids")
    elif len(logged) != len(expected) or set(logged) != expected:
        problems.append(f"the run covered {len(set(logged))} val items, not the full split of {len(expected)} "
                        f"({len(expected - set(logged))} missing, {len(set(logged) - expected)} not in val)")
    for arm in (V1_ARM, T1_ARM):
        got = [s["qid"] for s in samples if s.get("arm") == arm]
        if len(got) != len(expected) or set(got) != expected:
            problems.append(f"arm {arm} logged {len(got)} samples ({len(set(got) & expected)} of the "
                            f"{len(expected)} val items)")
    return problems


def pair_items(samples: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Per-qid rows joining the two arms; returns (classifier-decided rows, n rule-decided)."""
    by = {(s["arm"], s["qid"]): s for s in samples if s.get("arm") in (V1_ARM, T1_ARM)}
    qids = sorted({q for (a, q) in by if a == T1_ARM} | {q for (a, q) in by if a == V1_ARM})
    rows, n_rule = [], 0
    for q in qids:
        t1, v1 = by.get((T1_ARM, q)), by.get((V1_ARM, q))
        if t1 is None or v1 is None:
            raise ValueError(f"{q} is missing from one arm; the val run must cover both arms on every item")
        if t1.get("error") or v1.get("error"):
            raise ValueError(f"{q} errored in the val run; calibrate on a complete, error-free run")
        if t1.get("decided_by") == "rule":
            n_rule += 1
            continue
        p = t1.get("p_diagnose")
        if not isinstance(p, (int, float)):
            raise ValueError(f"{q}: tier1-only sample has no p_diagnose")
        rows.append({"qid": q, "domain": t1.get("domain"), "expected": t1["expected"], "p_diagnose": float(p),
                     "confidence": max(float(p), 1 - float(p)),
                     "tier1_output": t1["output"], "llm_output": v1["output"],
                     "tier1_correct": t1["output"] == t1["expected"], "llm_correct": v1["output"] == v1["expected"]})
    return rows, n_rule


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--val-run", required=True, help="run id of an eval.bench_router --split val run")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--artifact", type=Path, default=None,
                   help="Tier-1 artifact to calibrate (default: src/agents/router_assets/router_tier1_v2.json)")
    p.add_argument("--split-seed", type=int, default=42)
    p.add_argument("--min-accepted", type=int, default=MIN_ACCEPTED)
    p.add_argument("--force", action="store_true", help="replace an existing calibration")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    set_global_seed(args.seed)
    from src.agents import router_v2 as r2

    artifact_path = args.artifact or r2.ARTIFACT_PATH
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    r2.validate_artifact(artifact)
    if artifact.get("calibration") is not None and not args.force and not args.smoke_test:
        print(f"{artifact_path} is already calibrated; pass --force to replace it.", file=sys.stderr)
        return 2

    run_dir = args.artifacts_root / args.val_run
    config, samples = load_val_run(run_dir)
    split = load_router_split(args.split_seed)
    problems = []
    if (config.get("split") or {}).get("name") != "val":
        problems.append("the run is not a val run")
    if (config.get("split") or {}).get("sha256") != split["_sha256"]:
        problems.append("the run used a different router split file")
    if config["run"].get("smoke_test") and not args.smoke_test:
        problems.append("the run is a smoke test")
    if not {V1_ARM, T1_ARM} <= set(config.get("arms") or []):
        problems.append(f"the run must include arms {V1_ARM} and {T1_ARM}")
    trained = ((config.get("tier1_artifact") or {}).get("training_run_id"))
    if trained != artifact["training"]["run_id"]:
        problems.append(f"the run used Tier-1 training run {trained!r}, not this artifact's "
                        f"{artifact['training']['run_id']!r}")
    if not args.smoke_test:
        problems.extend(coverage_problems(config, samples, [it.qid for it in router_items(split, "val")]))
    if problems:
        print("Refusing to calibrate: " + "; ".join(problems), file=sys.stderr)
        return 2

    rows, n_rule = pair_items(samples)
    curve = coverage_curve([r["confidence"] for r in rows], [r["tier1_correct"] for r in rows],
                           [r["llm_correct"] for r in rows])
    tau = choose_tau(curve, args.min_accepted)
    at = next((r for r in curve if r["tau"] == tau), None)

    cfg = make_run_config("router_calibration", args, val_run=args.val_run)
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "val_run": args.val_run, "artifact": str(artifact_path), "tau_grid": list(TAU_GRID),
        "min_accepted": args.min_accepted, "rule": SELECTION_RULE,
    })
    for r in rows:
        logger.log_sample({"sample_id": r["qid"], "input": None, "expected": r["expected"],
                           "output": r["tier1_output"], "domain": r["domain"],
                           "scores": {k: r[k] for k in ("p_diagnose", "confidence", "tier1_correct", "llm_correct")},
                           "llm_output": r["llm_output"]})

    calibration = {
        "rule": r2.CALIBRATION_RULE,
        "tau": tau,
        "tier1_enabled": tau is not None,
        "min_accepted": args.min_accepted,
        "grid": {"start": TAU_GRID[0], "stop": TAU_GRID[-1], "step": 0.01},
        "selection": SELECTION_RULE,
        "val_run_id": args.val_run,
        "val_split_sha256": split["_sha256"],
        "n_val_classifier_items": len(rows),
        "n_val_rule_items": n_rule,
        "val_at_tau": at,
        "calibration_run_id": cfg.run_id,
        "calibrated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    new_artifact = {**artifact, "calibration": calibration}
    r2.validate_artifact(new_artifact)
    logger._write_json("curve.json", curve)
    logger._write_json("calibrated_artifact.json", new_artifact)
    written = None
    if not args.smoke_test:
        artifact_path.write_text(json.dumps(new_artifact, indent=2) + "\n", encoding="utf-8")
        written = str(artifact_path)
        r2.clear_model_cache()
    logger.finalize({"tau": tau, "n_classifier_items": len(rows), "n_rule_items": n_rule, "at_tau": at,
                     "curve": curve, "artifact_written_to": written},
                    notes="smoke test: artifact not written" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    if tau is None:
        print("No tau satisfies LLM parity: Tier 1 is disabled (every non-rule message goes to Tier 2).")
    else:
        print(f"tau = {tau:.2f}: Tier 1 accepts {at['n_accepted']}/{len(rows)} val messages "
              f"(Tier-1 acc {at['tier1_accuracy']:.4f} vs v1 LLM {at['llm_accuracy']:.4f} on them); "
              f"val hybrid accuracy {at['hybrid_accuracy_val']:.4f}")
    print(f"Artifact: {written or '(smoke test: not written)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
