"""
RAG benchmark: dense_only vs bm25_dense_rerank vs chrag_v1 vs adaptive_chrag_v2 (+ dense_only_v1,
and the adaptive_chrag_v2_comp ablation with Step C compression on).

All arms answer the same questions, which are interleaved: question 1 through every arm,
then question 2, and so on. They also share the same generator prompt. See
``eval/rag_configs.py`` for what each arm does and for the latency convention.

Artifacts (``eval/artifacts/<run_id>/``):
- ``config.json``: run config, question ids, per-adaptive-arm thresholds and their source and
  pipeline settings, BM25 corpus hash,
  model load/warm-up times.
- ``samples.jsonl``: one line per (arm, question). Holds contexts, retrieved ids, answer,
  ``latency_breakdown_ms`` (retrieval/rerank/hyde/graph/compression/generation/verification/total),
  cross-encoder calls and ms, the gating fields (``triggered_expansion``, ``trigger_reasons``,
  ``retries_used``, ``insufficient_evidence``, ``ce_top1``, ``ce_top1_post``), and pipeline token
  usage with billed ``cost_usd`` and cache-independent ``equivalent_cost_usd``.
- ``ragas_scores.jsonl``: per-sample faithfulness, context_precision, context_recall and
  answer_relevancy, plus the judge's own token cost.
- ``summary.json``: per arm and role (in_domain / ood, never mixed): macro (over domains),
  micro and per-domain RAGAS; coverage/abstention and expansion rates; latency p50/p95 per
  component; cost per query.

Abstentions (adaptive arms with ``insufficient_evidence``) get no answer metrics. Answer
metrics are therefore reported twice: over answered samples only, and over all samples with
abstentions scored 0.

Usage:
    uv run python -m eval.bench_rag --smoke-test --seed 42
    uv run python -m eval.bench_rag --split test --seed 42            # once, after val tuning
    uv run python -m eval.bench_rag --config bm25_dense_rerank adaptive_chrag_v2 --split val --no-ragas
    uv run python -m eval.bench_rag --config adaptive_chrag_v2 adaptive_chrag_v2_comp --split val
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from dotenv import load_dotenv

from eval.config import EVAL_DIR, REPO_ROOT, SMOKE_TEST_MAX_SAMPLES, add_common_args, make_run_config, set_global_seed
from eval.logger import percentile
from eval.rag_configs import ADAPTIVE_ARMS, CONFIG_NAMES, LATENCY_COMPONENTS
from eval.ragas_scoring import ANSWER_METRICS, CONTEXT_METRICS, METRICS
from eval.splits import IN_DOMAIN, OOD

SMOKE_QUERIES = 5
LOCKS_DIR = EVAL_DIR / "locks"


def build_parser() -> argparse.ArgumentParser:
    from src.retrieval.cross_encoder import DEFAULT_CROSS_ENCODER

    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", nargs="+", default=["all"], choices=[*CONFIG_NAMES, "all"],
                   help="arms to run (default: all)")
    p.add_argument("--split", choices=("val", "test"), default="val",
                   help="question split (default: val). The test split runs once per split-file hash; "
                        "see --allow-retest")
    p.add_argument("--allow-retest", action="store_true",
                   help="allow a repeat run on the test split (recorded in its lock file)")
    p.add_argument("--domain", nargs="+", choices=[*IN_DOMAIN, *OOD], default=None)
    p.add_argument("--no-ood", action="store_true", help="skip the out-of-corpus (os/api) questions")
    p.add_argument("--no-ragas", action="store_true", help="skip RAGAS scoring")
    p.add_argument("--ragas-metrics", choices=("all", "context"), default="all",
                   help="'context' scores only context_precision/context_recall (retrieval-only checks)")
    p.add_argument("--rerank-k", type=int, default=None,
                   help="fused candidates sent to the cross-encoder (default: AdaptiveCHRAGConfig.rerank_k)")
    p.add_argument("--cross-encoder", default=DEFAULT_CROSS_ENCODER)
    p.add_argument("--theta", type=float, default=None, help="manual theta (val split only)")
    p.add_argument("--tau-abstain", type=float, default=None, help="manual tau_abstain (val split only)")
    p.add_argument("--split-seed", type=int, default=42, help="which committed split file to use")
    add_common_args(p)
    return p


def resolve_configs(selected: Sequence[str]) -> list[str]:
    if "all" in selected:
        return list(CONFIG_NAMES)
    return [c for c in CONFIG_NAMES if c in selected]  # canonical order


def select_questions(qs: Sequence[Any], *, smoke_test: bool, max_samples: int | None, seed: int) -> list[Any]:
    """Smoke: one in-domain question per domain (5), seeded. Otherwise all, or a seeded subset."""
    if smoke_test:
        rng = random.Random(seed)
        per_domain = []
        for d in IN_DOMAIN:
            pool = [q for q in qs if q.domain == d and q.role == "in_domain"]
            if pool:
                per_domain.append(rng.choice(pool))
        n = min(max_samples or SMOKE_QUERIES, SMOKE_TEST_MAX_SAMPLES)
        return per_domain[:n]
    if max_samples and max_samples < len(qs):
        keep = set(random.Random(seed).sample(range(len(qs)), max_samples))
        return [q for i, q in enumerate(qs) if i in keep]
    return list(qs)


# --------------------------------------------------------------------------- #
# Test-split one-shot lock and run failure rule
# --------------------------------------------------------------------------- #

def lock_path(split_sha256: str, locks_dir: Path = LOCKS_DIR, scope: str | None = None) -> Path:
    """``test_split_<sha16>.json``, or ``test_split_<sha16>_<scope>.json`` for a scoped lock."""
    if scope is not None and not re.fullmatch(r"[a-z0-9_]+", scope):
        raise ValueError(f"lock scope must match [a-z0-9_]+, got {scope!r}")
    suffix = f"_{scope}" if scope else ""
    return locks_dir / f"test_split_{split_sha256[:16]}{suffix}.json"


def acquire_test_lock(split_sha256: str, *, allow_retest: bool, run_id: str, argv: Sequence[str],
                      git_sha: str | None = None, locks_dir: Path = LOCKS_DIR, scope: str | None = None) -> Path:
    """One test run per split-file hash (CLAUDE.md rule 4). The first run creates the lock atomically;
    a second one raises unless ``allow_retest``, in which case it is appended to the lock's ``retests``.

    ``scope`` gives a separate lock for a different measurement on the same test split (e.g. the
    turn-latency bench), so it neither consumes nor is blocked by the router-accuracy lock."""
    path = lock_path(split_sha256, locks_dir, scope)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    entry = {"run_id": run_id, "at": now, "argv": list(argv), "git_sha": git_sha}
    locks_dir.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as fh:
            json.dump({"split_sha256": split_sha256, "first_run": entry, "retests": []}, fh, indent=2)
            fh.write("\n")
        return path
    except FileExistsError:
        pass
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not allow_retest:
        first = (doc.get("first_run") or {}).get("run_id")
        raise RuntimeError(f"the test split (hash {split_sha256[:16]}) was already used by run {first}; "
                           f"lock file {path}. Pass --allow-retest to run it again (it will be recorded).")
    doc.setdefault("retests", []).append(entry)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return path


def run_failed(n_errors: int, n_ragas_missing: int) -> bool:
    """A bench run fails on any errored sample or any requested RAGAS score that is missing."""
    return n_errors > 0 or n_ragas_missing > 0


# --------------------------------------------------------------------------- #
# Aggregation (pure)
# --------------------------------------------------------------------------- #

def _mean(xs) -> float | None:
    vals = [x for x in xs if x is not None]
    return sum(vals) / len(vals) if vals else None


def _dist(values) -> dict[str, float | None] | None:
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    if not vals:
        return None
    return {"mean": round(sum(vals) / len(vals), 3), "p50": round(percentile(vals, 50), 3),
            "p95": round(percentile(vals, 95), 3), "n": len(vals)}


def _metric_block(rows: list[dict], metric: str, *, abstain_as_zero: bool = False) -> dict[str, Any]:
    by_domain: dict[str, list[float | None]] = {}
    missing = 0
    for r in rows:
        abstained = r.get("insufficient_evidence") is True
        if metric in ANSWER_METRICS and abstained:
            if not abstain_as_zero:
                continue
            value = 0.0
        else:
            value = (r.get("ragas") or {}).get(metric)
            if value is None:
                missing += 1
        by_domain.setdefault(r["domain"], []).append(value)
    per_domain = {d: _mean(v) for d, v in sorted(by_domain.items())}
    flat = [v for vals in by_domain.values() for v in vals]
    return {"macro": _mean(per_domain.values()), "micro": _mean(flat), "per_domain": per_domain,
            "n_scored": sum(v is not None for v in flat), "n_missing": missing}


def aggregate(samples: Sequence[dict[str, Any]], ragas_by_id: dict[str, dict[str, Any]],
              configs: Sequence[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for config in configs:
        out[config] = {}
        for role in ("in_domain", "ood"):
            rows = [dict(r, ragas=(ragas_by_id.get(r["sample_id"]) or {}).get("scores"))
                    for r in samples if r["config"] == config and r["role"] == role]
            if not rows:
                continue
            ok = [r for r in rows if not r.get("error")]
            # LLM disk-cache hits make a sample's latency meaningless (an arm can even hit a prompt another
            # arm just cached), so latency is also reported over samples with zero cache hits.
            uncached = [r for r in ok if not r.get("cache_hits")]
            abst = [r for r in ok if r.get("insufficient_evidence") is True]
            exp = [r["triggered_expansion"] for r in ok if r.get("triggered_expansion") is not None]
            hyde_failed = sum(bool(((r.get("adaptive") or {}).get("expansion") or {}).get("hyde_failed"))
                              for r in ok)
            ragas_missing = 0
            for r in rows:
                if r.get("error"):
                    continue
                scored = ragas_by_id.get(r["sample_id"])
                if scored is None:
                    continue
                ragas_missing += sum(v is None for v in (scored.get("scores") or {}).values())
            costs = [r.get("cost_usd") for r in ok]
            eq = [r.get("equivalent_cost_usd") for r in ok]
            block: dict[str, Any] = {
                "n": len(rows), "n_errors": len(rows) - len(ok),
                "n_ragas_missing": ragas_missing, "hyde_failed": hyde_failed,
                "abstention_rate": (len(abst) / len(ok)) if ok else None,
                "coverage": (1 - len(abst) / len(ok)) if ok else None,
                "expansion_rate": _mean(float(x) for x in exp) if exp else None,
                "latency_ms": {c: _dist((r.get("latency_breakdown_ms") or {}).get(c) for r in ok)
                               for c in LATENCY_COMPONENTS},
                "n_uncached": len(uncached),
                "latency_ms_uncached": {c: _dist((r.get("latency_breakdown_ms") or {}).get(c) for r in uncached)
                                        for c in LATENCY_COMPONENTS},
                "cross_encoder_ms": _dist(r.get("cross_encoder_ms") for r in ok),
                "cost_usd_per_query": None if any(c is None for c in costs) else _mean(costs),
                "equivalent_cost_usd_per_query": None if any(c is None for c in eq) else _mean(eq),
                "tokens_per_query": _mean((r.get("tokens") or {}).get("total") for r in ok),
                "llm_calls_per_query": _mean(r.get("llm_calls") for r in ok),
            }
            if any(r.get("ragas") for r in ok):
                ragas: dict[str, Any] = {}
                for m in METRICS:
                    ragas[m] = _metric_block(ok, m)
                    if m in ANSWER_METRICS:
                        z = _metric_block(ok, m, abstain_as_zero=True)
                        ragas[m]["macro_abstain_as_zero"] = z["macro"]
                        ragas[m]["micro_abstain_as_zero"] = z["micro"]
                block["ragas"] = ragas
            out[config][role] = block
    return out


def format_table(metrics: dict[str, Any], role: str = "in_domain") -> str:
    def f(x, nd=4):
        return "-" if x is None else f"{x:.{nd}f}"

    head = (f"  {'config':<26}{'faith':>8}{'ans_rel':>9}{'ctx_P':>8}{'ctx_R':>8}{'cover':>7}{'expand':>8}"
            f"{'p50_ms':>9}{'p95_ms':>9}{'n_unc':>6}{'eq$/q':>11}{'n_err':>6}{'miss':>6}{'hyde_f':>7}")
    lines = [f"[{role}] macro over domains (answer metrics: answered samples only; "
             f"latency over samples with no LLM cache hit, n_unc)", head]
    for config, roles in metrics.items():
        b = roles.get(role)
        if not b:
            continue
        rg = b.get("ragas") or {}
        lat = b["latency_ms_uncached"].get("total") or {}
        lines.append(
            f"  {config:<26}{f((rg.get('faithfulness') or {}).get('macro')):>8}"
            f"{f((rg.get('answer_relevancy') or {}).get('macro')):>9}"
            f"{f((rg.get('context_precision') or {}).get('macro')):>8}"
            f"{f((rg.get('context_recall') or {}).get('macro')):>8}"
            f"{f(b['coverage'], 2):>7}{f(b['expansion_rate'], 2):>8}"
            f"{f(lat.get('p50'), 0):>9}{f(lat.get('p95'), 0):>9}{b['n_uncached']:>6}"
            f"{f(b['equivalent_cost_usd_per_query'], 6):>11}"
            f"{b['n_errors']:>6}{b['n_ragas_missing']:>6}{b['hyde_failed']:>7}"
        )
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv(REPO_ROOT / ".env", override=True)
    set_global_seed(args.seed)

    from eval.cache import enable_llm_disk_cache
    from eval.logger import RunLogger
    from eval.rag_configs import arm_config, build_resources, run_arm
    from eval.splits import load_split, questions
    from eval.tune_adaptive import resolve_thresholds
    from src.retrieval.adaptive_chrag import AdaptiveCHRAGConfig

    configs = resolve_configs(args.config)
    split = args.split
    if args.allow_retest and split != "test":
        print("--allow-retest only applies to --split test")
        return 2
    split_doc = load_split(args.split_seed)
    roles = ("in_domain",) if (args.no_ood or args.smoke_test) else ("in_domain", "ood")
    qs = select_questions(questions(split_doc, split, roles=roles, domains=args.domain),
                          smoke_test=args.smoke_test, max_samples=args.max_samples, seed=args.seed)
    if not qs:
        print("No questions selected.")
        return 1

    overrides: dict[str, Any] = {"cross_encoder_model": args.cross_encoder}
    if args.rerank_k is not None:
        overrides["rerank_k"] = args.rerank_k
    adaptive_cfg = AdaptiveCHRAGConfig(**overrides)            # settings shared by the chunk arms
    thresholds: dict[str, dict[str, Any]] = {}
    arm_cfgs: dict[str, AdaptiveCHRAGConfig] = {}
    for arm in (c for c in configs if c in ADAPTIVE_ARMS):     # each adaptive arm has its own thresholds
        acfg = arm_config(adaptive_cfg, arm)
        th = resolve_thresholds(split=split, smoke_test=args.smoke_test, model_name=args.cross_encoder,
                                split_sha256=split_doc["_sha256"], theta=args.theta,
                                tau_abstain=args.tau_abstain, adaptive_config=acfg, arm=arm)
        if th.get("config_mismatch"):
            print(f"WARNING: {arm} thresholds were tuned with different settings: {th['config_mismatch']}")
        thresholds[arm] = th
        arm_cfgs[arm] = AdaptiveCHRAGConfig(**{**acfg.model_dump(), "theta": th["theta"],
                                               "tau_abstain": th["tau_abstain"]})

    cfg = make_run_config("bench_rag", args, configs=configs, split=split, split_file=split_doc["_path"],
                          split_sha256=split_doc["_sha256"], cross_encoder=args.cross_encoder)
    if split == "test" and not cfg.smoke_test:
        try:                                    # after thresholds resolve: a config error must not burn the lock
            lock = acquire_test_lock(split_doc["_sha256"], allow_retest=args.allow_retest, run_id=cfg.run_id,
                                     argv=sys.argv[1:] if argv is None else list(argv), git_sha=cfg.git_sha)
        except RuntimeError as exc:
            print(f"REFUSED: {exc}")
            return 2
        print(f"Test-split lock: {lock}")
    llm_cache = enable_llm_disk_cache(enabled=cfg.use_cache)
    print(f"bench_rag: {len(qs)} questions x {len(configs)} arms on split={split} ({', '.join(configs)})")
    res = build_resources(adaptive_cfg, configs=configs, arm_configs=arm_cfgs)
    logger = RunLogger(cfg, dataset_path=Path(split_doc["_path"]), extra_config={
        "qids": [q.qid for q in qs], "thresholds": thresholds or None, "adaptive_config": adaptive_cfg.model_dump(),
        "adaptive_arm_configs": {arm: c.model_dump() for arm, c in arm_cfgs.items()},
        "setup": res.setup, "generator": "baseline_v1.api.generate_answer (v1 RAGAS-ablation prompt, temperature 0)",
    })

    samples: list[dict[str, Any]] = []
    for qi, q in enumerate(qs, 1):
        for config in configs:
            print(f"  [{qi}/{len(qs)}] {config:<24} {q.qid:<7} {q.question[:55]}")
            with logger.sample(f"{config}|{q.qid}", config=config, qid=q.qid, domain=q.domain, role=q.role,
                               split=q.split, input=q.question, expected=q.ground_truth) as rec:
                rec.update(run_arm(res, config, q.question))
            samples.append(rec)

    ragas_by_id: dict[str, dict[str, Any]] = {}
    judge_usage = None
    if not args.no_ragas:
        from eval.ragas_scoring import RagasScorer

        print("Scoring with RAGAS ...")
        scorer = RagasScorer(judge_model=cfg.judge_model, cache_enabled=cfg.use_cache)
        with open(logger.dir / "ragas_scores.jsonl", "w", encoding="utf-8") as fh:
            for rec in samples:
                if rec.get("error"):
                    continue
                abstained = rec.get("insufficient_evidence") is True
                metrics = CONTEXT_METRICS if (abstained or args.ragas_metrics == "context") else METRICS
                scored = scorer.score({"question": rec["input"], "answer": rec["output"], "contexts": rec["contexts"],
                                       "ground_truth": rec["expected"]}, metrics)
                row = {"sample_id": rec["sample_id"], "config": rec["config"], "qid": rec["qid"],
                       "domain": rec["domain"], "role": rec["role"], **scored}
                if rec.get("insufficient_evidence") is True:
                    row["notes"] = {**row["notes"], **{m: "abstained: answer metric not scored" for m in ANSWER_METRICS}}
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                fh.flush()
                ragas_by_id[rec["sample_id"]] = row
        judge_usage = scorer.usage

    metrics = aggregate(samples, ragas_by_id, configs)
    blocks = [b for c in configs for b in metrics[c].values()]
    integrity = {"n_errors": sum(b["n_errors"] for b in blocks),
                 "n_ragas_missing": sum(b["n_ragas_missing"] for b in blocks),
                 "hyde_failed": sum(b["hyde_failed"] for b in blocks)}
    metrics["_integrity"] = integrity
    metrics["_judge_usage"] = judge_usage
    notes = "smoke test: not a benchmark result" if cfg.smoke_test else None
    summary = logger.finalize(metrics, cache_stats=llm_cache.stats, notes=notes)

    for role in ("in_domain", "ood"):
        if any(role in metrics[c] for c in configs):
            print(format_table({c: metrics[c] for c in configs}, role))
    if judge_usage:
        print(f"RAGAS judge: calls={judge_usage['llm_calls']} cache_hits={judge_usage['cache_hits']} "
              f"cost_usd={judge_usage['cost_usd']} equivalent_cost_usd={judge_usage['equivalent_cost_usd']}")
    for arm, th in thresholds.items():
        print(f"Thresholds[{arm}]: theta={th['theta']} tau_abstain={th['tau_abstain']} source={th['source']}")
    print(f"INTEGRITY: n_errors={integrity['n_errors']} n_ragas_missing={integrity['n_ragas_missing']} "
          f"hyde_failed={integrity['hyde_failed']}")
    print(f"Artifacts: {logger.dir}")
    res.conn.close()
    failed = run_failed(max(integrity["n_errors"], summary["n_errors"]), integrity["n_ragas_missing"])
    if failed:
        print("FAILED RUN: errored samples or missing RAGAS scores; do not report these numbers.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
