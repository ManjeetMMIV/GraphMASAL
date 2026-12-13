"""
Tune Adaptive CH-RAG thresholds (theta, tau_abstain) on the VAL split only (CLAUDE.md rule 4).

For every val question we run Step A once and compute both branches with
``AdaptiveCHRAG.explore``: *plain* (no expansion) and *expanded* (one HyDE + 1-hop graph
round). Neither branch depends on the thresholds, so any (theta, tau) can be evaluated
offline from these records.

theta
    Expand iff plain top-1 cross-encoder score < theta. The objective is the mean over
    in-domain val questions of (context_precision + context_recall) / 2, using retrieval-only
    RAGAS with no answer needed. Each question uses whichever branch theta selects.
    Candidates are 0, the midpoints between observed scores, and 1. theta=0 means never
    expand. A theta > 0 is only eligible if its objective beats theta=0 by at least
    ``--min-expand-gain`` (default 0.01); otherwise theta stays 0. Among eligible values, ties
    go to the lower expansion rate, then the lower theta.
tau_abstain (independent of theta)
    Abstain iff the *final* top-1 (after expansion if theta selects it, else plain) < tau.
    tau is chosen over the final scores themselves, so it works when theta=0. The label is
    fixed in advance, not tuned: a question is
    "insufficient" if it is OOD (its curriculum is not in Neo4j), or if it is in-domain and
    its final contexts have context_recall < 0.5. The objective is balanced accuracy. Ties go
    to the lower tau, i.e. fewer abstentions.

Each adaptive arm (``--arm``; see ``eval.rag_configs.ADAPTIVE_ARMS``) is tuned separately,
because its pipeline settings change the contexts the labels are computed from (e.g.
``adaptive_chrag_v2_comp`` turns compression on; the default arm has it off).

Writes ``eval/thresholds/<arm>.<model-slug>.json`` (``.smoke.json`` for smoke runs, which
``eval.bench_rag`` refuses on the test split) and the full sweep tables to the run's artifact
directory.

Usage:
    uv run python -m eval.tune_adaptive --smoke-test --seed 42
    uv run python -m eval.tune_adaptive --seed 42
    uv run python -m eval.tune_adaptive --arm adaptive_chrag_v2_comp --seed 42
    uv run python -m eval.tune_adaptive --seed 42 --min-expand-gain 0.01
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from dotenv import load_dotenv

from eval.config import EVAL_DIR, REPO_ROOT, add_common_args, make_run_config, set_global_seed

DEFAULT_ARM = "adaptive_chrag_v2"
DEFAULT_MIN_EXPAND_GAIN = 0.01

THRESHOLDS_DIR = EVAL_DIR / "thresholds"
INSUFFICIENT_RECALL = 0.5          # fixed labelling rule for tau (not tuned)
SMOKE_IN_DOMAIN = 5
SMOKE_OOD = 5


# --------------------------------------------------------------------------- #
# Thresholds file
# --------------------------------------------------------------------------- #

def model_slug(model_name: str) -> str:
    return model_name.replace("/", "__")


def thresholds_path(model_name: str, *, smoke: bool, arm: str = DEFAULT_ARM, root: Path = THRESHOLDS_DIR) -> Path:
    return root / f"{arm}.{model_slug(model_name)}{'.smoke' if smoke else ''}.json"


def pipeline_settings(adaptive_config: Any) -> dict[str, Any]:
    """The AdaptiveCHRAGConfig fields thresholds depend on (everything except the thresholds)."""
    data = adaptive_config.model_dump() if hasattr(adaptive_config, "model_dump") else dict(adaptive_config)
    return {k: v for k, v in data.items() if k not in ("theta", "tau_abstain")}


def resolve_thresholds(*, split: str, smoke_test: bool, model_name: str, split_sha256: str,
                       theta: float | None = None, tau_abstain: float | None = None,
                       adaptive_config: Any = None, arm: str = DEFAULT_ARM,
                       root: Path = THRESHOLDS_DIR) -> dict[str, Any]:
    """Thresholds of one adaptive arm for a bench run. Manual overrides are allowed on val only.
    The test split needs a non-smoke, val-tuned file for this arm that matches this split file,
    cross-encoder model and pipeline settings (``rerank_k``, ``compress``, ...). On val a settings
    mismatch is reported in ``config_mismatch`` rather than refused, so ablations stay possible."""
    if theta is not None or tau_abstain is not None:
        if theta is None or tau_abstain is None:
            raise ValueError("pass both --theta and --tau-abstain, or neither")
        if split == "test":
            raise ValueError("manual thresholds are not allowed on the test split; tune them on val")
        return {"theta": theta, "tau_abstain": tau_abstain, "source": "manual (untuned)", "smoke_test": None}

    candidates = [thresholds_path(model_name, smoke=False, arm=arm, root=root)]
    if smoke_test:
        candidates.append(thresholds_path(model_name, smoke=True, arm=arm, root=root))
    path = next((p for p in candidates if p.exists()), None)
    if path is None:
        flags = (f" --arm {arm}" if arm != DEFAULT_ARM else "") + (" --smoke-test" if smoke_test else "")
        raise FileNotFoundError(f"no tuned thresholds for {arm} / {model_name} (looked for "
                                f"{[str(p) for p in candidates]}); run `python -m eval.tune_adaptive{flags}` first")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("arm", DEFAULT_ARM) != arm:
        raise ValueError(f"{path} was tuned for arm {doc.get('arm')}, not {arm}")
    if doc.get("cross_encoder_model") != model_name:
        raise ValueError(f"{path} was tuned for {doc.get('cross_encoder_model')}, not {model_name}")
    if doc.get("split", {}).get("sha256") != split_sha256:
        raise ValueError(f"{path} was tuned on a different split file; retune on the current val split")
    if doc.get("tuned_on") != "val":
        raise ValueError(f"{path} was not tuned on val")
    if split == "test" and doc.get("smoke_test"):
        raise ValueError(f"{path} comes from a smoke run; the test split needs full val tuning")
    mismatch: list[str] = []
    if adaptive_config is not None:
        tuned = doc.get("adaptive_config")
        if tuned is None:
            if split == "test":
                raise ValueError(f"{path} does not record its pipeline settings; retune before using it on test")
        else:
            current = pipeline_settings(adaptive_config)
            mismatch = sorted(k for k in set(tuned) | set(current) if tuned.get(k) != current.get(k))
            if mismatch and split == "test":
                raise ValueError(f"{path} was tuned with different pipeline settings {mismatch}; retune on val")
    return {"theta": doc["theta"], "tau_abstain": doc["tau_abstain"], "source": str(path),
            "smoke_test": doc.get("smoke_test"), "tuning_run_id": doc.get("run_id"), "config_mismatch": mismatch}


# --------------------------------------------------------------------------- #
# Threshold selection (pure functions)
# --------------------------------------------------------------------------- #

def _mean(xs: Iterable[float | None]) -> float | None:
    vals = [x for x in xs if x is not None]
    return sum(vals) / len(vals) if vals else None


def retrieval_quality(scores: dict[str, float | None]) -> float | None:
    p, r = scores.get("context_precision"), scores.get("context_recall")
    return None if p is None or r is None else (p + r) / 2


def tuning_failures(sample_errors: Sequence[tuple[str, str]], ragas_rows: Sequence[dict[str, Any]]) -> list[str]:
    """Reasons a tuning run must not produce thresholds: errored samples (qid, error) and RAGAS rows that
    carry an error or a ``None`` score. Dropping them would tune on a silently smaller, biased val set."""
    out = [f"sample {qid} failed: {err}" for qid, err in sample_errors]
    for row in ragas_rows:
        sid = row.get("sample_id")
        for metric, msg in (row.get("errors") or {}).items():
            out.append(f"RAGAS {metric} failed for {sid}: {msg}")
        for metric, value in (row.get("scores") or {}).items():
            if value is None and metric not in (row.get("errors") or {}):
                out.append(f"RAGAS {metric} is None for {sid}: {(row.get('notes') or {}).get(metric, 'no score')}")
    return out


def candidate_thresholds(values: Iterable[float]) -> list[float]:
    """0, the midpoints between consecutive distinct values, and 1 (each distinct decision once)."""
    u = sorted(set(float(v) for v in values))
    mids = [(a + b) / 2 for a, b in zip(u, u[1:])]
    return sorted({0.0, 1.0, *[m for m in mids if 0.0 <= m <= 1.0]})


def select_theta(records: Sequence[dict[str, Any]], min_gain: float = 0.0) -> tuple[float, list[dict[str, Any]]]:
    """records: ``{role, plain_top1, plain_quality, expanded_quality}``. Returns (theta, sweep table).
    A theta > 0 is eligible only if its objective is at least ``min_gain`` above the
    no-expansion objective (theta = 0); if none is, theta = 0."""
    scored = [r for r in records if r["role"] == "in_domain"
              and r.get("plain_quality") is not None and r.get("expanded_quality") is not None]
    if not scored:
        raise ValueError("no in-domain val question has retrieval-quality scores for both branches")
    baseline = _mean(r["plain_quality"] for r in scored)            # theta = 0: never expand
    table = []
    for theta in candidate_thresholds(r["plain_top1"] for r in records):
        quality = _mean(r["expanded_quality"] if r["plain_top1"] < theta else r["plain_quality"] for r in scored)
        table.append({
            "theta": theta, "objective": quality, "gain_vs_no_expansion": quality - baseline,
            "eligible": theta == 0.0 or quality - baseline >= min_gain - 1e-9,
            "expansion_rate_in_domain": _mean(float(r["plain_top1"] < theta) for r in records if r["role"] == "in_domain"),
            "expansion_rate_all": _mean(float(r["plain_top1"] < theta) for r in records),
        })
    best = max((t for t in table if t["eligible"]),
               key=lambda t: (round(t["objective"], 10), -t["expansion_rate_all"], -t["theta"]))
    return best["theta"], table


def _final(r: dict[str, Any], theta: float) -> tuple[float, float | None]:
    expanded = r["plain_top1"] < theta
    top1 = r["expanded_top1"] if expanded else r["plain_top1"]
    recall = r.get("expanded_recall") if expanded else r.get("plain_recall")
    return top1, recall


def insufficient_label(r: dict[str, Any], theta: float) -> bool | None:
    if r["role"] == "ood":
        return True
    _, recall = _final(r, theta)
    return None if recall is None else recall < INSUFFICIENT_RECALL


def select_tau(records: Sequence[dict[str, Any]], theta: float) -> tuple[float, list[dict[str, Any]]]:
    """records also need ``expanded_top1``, ``plain_recall`` and ``expanded_recall``. Returns (tau, table). tau is not bounded by theta."""
    rows = []
    for r in records:
        label = insufficient_label(r, theta)
        if label is not None:
            rows.append((_final(r, theta)[0], label, r["role"]))
    if not rows:
        raise ValueError("no labelled val question for tau_abstain")
    cands = candidate_thresholds(t for t, _, _ in rows)
    table = []
    for tau in cands:
        tp = sum(1 for t, y, _ in rows if y and t < tau)
        fn = sum(1 for t, y, _ in rows if y and t >= tau)
        tn = sum(1 for t, y, _ in rows if not y and t >= tau)
        fp = sum(1 for t, y, _ in rows if not y and t < tau)
        tpr = tp / (tp + fn) if tp + fn else None
        tnr = tn / (tn + fp) if tn + fp else None
        table.append({
            "tau_abstain": tau, "balanced_accuracy": _mean([tpr, tnr]), "tpr": tpr, "tnr": tnr,
            "tp": tp, "fn": fn, "tn": tn, "fp": fp,
            "abstain_rate_in_domain": _mean(float(t < tau) for t, _, role in rows if role == "in_domain"),
            "abstain_rate_ood": _mean(float(t < tau) for t, _, role in rows if role == "ood"),
        })
    best = max(table, key=lambda t: (round(t["balanced_accuracy"] or 0.0, 10), -t["tau_abstain"]))
    return best["tau_abstain"], table


# --------------------------------------------------------------------------- #
# Sample selection
# --------------------------------------------------------------------------- #

def smoke_subset(qs: Sequence[Any], seed: int, n_in: int = SMOKE_IN_DOMAIN, n_ood: int = SMOKE_OOD) -> list[Any]:
    """Deterministic small subset: round-robin over domains, seeded within each domain."""
    rng = random.Random(seed)
    picked = []
    for role, n in (("in_domain", n_in), ("ood", n_ood)):
        by_domain: dict[str, list] = {}
        for q in qs:
            if q.role == role:
                by_domain.setdefault(q.domain, []).append(q)
        pools = {d: rng.sample(v, len(v)) for d, v in by_domain.items()}
        domains = list(by_domain)
        i = 0
        while len([p for p in picked if p.role == role]) < n and any(pools.values()):
            d = domains[i % len(domains)]
            if pools[d]:
                picked.append(pools[d].pop())
            i += 1
    order = {q.qid: k for k, q in enumerate(qs)}
    return sorted(picked, key=lambda q: order[q.qid])


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    from eval.rag_configs import ADAPTIVE_ARMS
    from src.retrieval.cross_encoder import DEFAULT_CROSS_ENCODER

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--arm", choices=list(ADAPTIVE_ARMS), default=DEFAULT_ARM,
                        help="adaptive arm to tune (its own thresholds file)")
    parser.add_argument("--cross-encoder", default=DEFAULT_CROSS_ENCODER)
    parser.add_argument("--min-expand-gain", type=float, default=DEFAULT_MIN_EXPAND_GAIN,
                        help="theta rises above 0 only if expansion beats no-expansion by at least this much "
                             "in the (precision + recall)/2 objective (default 0.01)")
    parser.add_argument("--split-seed", type=int, default=42, help="which committed split file to use")
    add_common_args(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    from eval.cache import enable_llm_disk_cache
    from eval.logger import RunLogger
    from eval.splits import load_split, questions
    from src.retrieval.adaptive_chrag import AdaptiveCHRAGConfig

    args = build_parser().parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv(REPO_ROOT / ".env", override=True)
    set_global_seed(args.seed)

    split_doc = load_split(args.split_seed)
    val = questions(split_doc, "val")
    if args.smoke_test:
        chosen = smoke_subset(val, args.seed)
        if args.max_samples:
            chosen = chosen[: min(args.max_samples, 10)]
    elif args.max_samples:
        chosen = smoke_subset(val, args.seed, n_in=args.max_samples, n_ood=0)
    else:
        chosen = val

    cfg = make_run_config(f"tune_{args.arm}", args, arm=args.arm, cross_encoder=args.cross_encoder, split="val",
                          split_file=split_doc["_path"], split_sha256=split_doc["_sha256"])
    llm_cache = enable_llm_disk_cache(enabled=cfg.use_cache)

    from eval.rag_configs import arm_config, build_resources
    from eval.ragas_scoring import CONTEXT_METRICS, RagasScorer

    adaptive_cfg = arm_config(AdaptiveCHRAGConfig(cross_encoder_model=args.cross_encoder), args.arm)
    res = build_resources(adaptive_cfg, configs=(args.arm,), with_generator=False,
                          arm_configs={args.arm: adaptive_cfg})
    pipeline = res.adaptive[args.arm]
    logger = RunLogger(cfg, dataset_path=Path(split_doc["_path"]), extra_config={
        "qids": [q.qid for q in chosen], "adaptive_config": adaptive_cfg.model_dump(), "setup": res.setup,
        "insufficient_rule": f"ood OR (in_domain AND final context_recall < {INSUFFICIENT_RECALL})",
    })
    ragas = RagasScorer(judge_model=cfg.judge_model, cache_enabled=cfg.use_cache)
    ragas_path = logger.dir / "ragas_scores.jsonl"

    records: list[dict[str, Any]] = []
    sample_errors: list[tuple[str, str]] = []
    ragas_rows: list[dict[str, Any]] = []
    with open(ragas_path, "w", encoding="utf-8") as rfh:
        for q in chosen:
            print(f"[tune] {q.qid} ({q.role}) {q.question[:60]}")
            with logger.sample(q.qid, input=q.question, expected=q.ground_truth, domain=q.domain, role=q.role) as rec:
                ex = pipeline.explore(q.question)
                rec["branches"] = {name: {**r.to_dict(), "contexts": r.contexts} for name, r in ex.items()}
                rec["retrieved_ids"] = ex["plain"].chunk_ids
            if rec.get("error"):
                sample_errors.append((q.qid, rec["error"]))
                continue
            row = {"qid": q.qid, "role": q.role, "domain": q.domain,
                   "plain_top1": ex["plain"].ce_top1, "expanded_top1": ex["expanded"].ce_top1_post}
            if q.role == "in_domain":
                for branch in ("plain", "expanded"):
                    sample = {"question": q.question, "answer": None, "contexts": ex[branch].contexts,
                              "ground_truth": q.ground_truth}
                    scored = ragas.score(sample, CONTEXT_METRICS)
                    ragas_rows.append({"sample_id": f"{q.qid}|{branch}", **scored})
                    rfh.write(json.dumps({"sample_id": f"{q.qid}|{branch}", "branch": branch, **scored},
                                         ensure_ascii=False) + "\n")
                    rfh.flush()
                    row[f"{branch}_quality"] = retrieval_quality(scored["scores"])
                    row[f"{branch}_recall"] = scored["scores"].get("context_recall")
                    row[f"{branch}_precision"] = scored["scores"].get("context_precision")
            records.append(row)

    failures = tuning_failures(sample_errors, ragas_rows)
    if failures:                                  # fail loud: no thresholds, no sweep file, non-zero exit
        print(f"REFUSED: {len(failures)} error(s) during tuning; no thresholds written.")
        for line in failures[:20]:
            print(f"  - {line}")
        logger.finalize({"refused": True, "n_failures": len(failures), "failures": failures[:50],
                         "judge_usage": ragas.usage}, cache_stats=llm_cache.stats,
                        notes="REFUSED: errors during tuning; no thresholds written")
        if res.conn is not None:
            res.conn.close()
        return 1

    theta, theta_table = select_theta(records, min_gain=args.min_expand_gain)
    tau, tau_table = select_tau(records, theta)
    sweep = {"records": records, "theta_table": theta_table, "tau_table": tau_table}
    (logger.dir / "tune_sweep.json").write_text(json.dumps(sweep, indent=2), encoding="utf-8")

    best_theta = next(t for t in theta_table if t["theta"] == theta)
    best_tau = next(t for t in tau_table if t["tau_abstain"] == tau)
    out_path = thresholds_path(args.cross_encoder, smoke=cfg.smoke_test or bool(args.max_samples), arm=args.arm)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "arm": args.arm, "theta": theta, "tau_abstain": tau, "cross_encoder_model": args.cross_encoder,
        "adaptive_config": pipeline_settings(adaptive_cfg),
        "tuned_on": "val", "smoke_test": cfg.smoke_test or bool(args.max_samples),
        "seed": cfg.seed, "run_id": cfg.run_id, "git_sha": cfg.git_sha, "git_dirty": cfg.git_dirty,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "split": {"path": Path(split_doc["_path"]).resolve().relative_to(REPO_ROOT).as_posix(),
                  "sha256": split_doc["_sha256"]},
        "val_qids": [r["qid"] for r in records],
        "n_val_in_domain": sum(r["role"] == "in_domain" for r in records),
        "n_val_ood": sum(r["role"] == "ood" for r in records),
        "min_expand_gain": args.min_expand_gain,
        "theta_objective": "mean in-domain (context_precision + context_recall)/2 of the selected branch",
        "theta_best": best_theta,
        "tau_objective": f"balanced accuracy predicting insufficient = ood OR context_recall < {INSUFFICIENT_RECALL}",
        "tau_best": best_tau,
        "sweep_artifact": (logger.dir / "tune_sweep.json").relative_to(REPO_ROOT).as_posix(),
    }
    out_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    metrics = {"theta": theta, "tau_abstain": tau, "theta_best": best_theta, "tau_best": best_tau,
               "n_records": len(records), "judge_usage": ragas.usage, "ragas_cache": ragas.cache.stats}
    summary = logger.finalize(metrics, cache_stats=llm_cache.stats,
                              notes="smoke test: thresholds not valid for the test split" if doc["smoke_test"] else None)
    print(f"theta={theta:.6f} (objective={best_theta['objective']:.4f}, "
          f"expansion_rate_all={best_theta['expansion_rate_all']:.3f})")
    print(f"tau_abstain={tau:.6f} (balanced_accuracy={best_tau['balanced_accuracy']}, "
          f"abstain_in_domain={best_tau['abstain_rate_in_domain']}, abstain_ood={best_tau['abstain_rate_ood']})")
    ju = ragas.usage or {}
    print(f"RAGAS judge: calls={ju.get('llm_calls')} cache_hits={ju.get('cache_hits')} "
          f"cost_usd={ju.get('cost_usd')} equivalent_cost_usd={ju.get('equivalent_cost_usd')}")
    print(f"Thresholds: {out_path}")
    print(f"Artifacts: {logger.dir}")
    if res.conn is not None:
        res.conn.close()
    return 0 if summary["n_errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
