"""
Router benchmark (Phase 4): v1 LLM-only routing vs the hybrid two-tier router.

Arms (run interleaved per item, in an order that rotates from item to item):

* ``router_v1_llm``: the frozen v1 router (``baseline_v1.api.route``). It recalls memory from
  Neo4j and calls the LLM unless v1's definition shortcut fires.
* ``router_v2_hybrid``: ``src.agents.router_v2.hybrid_route`` with the calibrated artifact (Tier-1
  rules and classifier, the v1 prompt as a Tier-2 fallback below tau).
* ``router_v2_tier1_only``: the ablation where Tier 1 decides everything, with no LLM call. It runs
  on an uncalibrated artifact too, which is how the val run that calibrates tau is produced.

Each arm has its own LLM disk-cache namespace (``llm_router_<arm>``), so a v2 fallback never
reuses a response cached by v1, or the other way round.

Splits (``eval/splits/router_split_s42.json``): ``--split val`` (default) for calibration and
development, ``--split test`` for the single locked evaluation. A test run needs a calibrated
artifact, takes the one-shot lock ``eval/locks/test_split_<sha16>.json`` (``--allow-retest`` to
override, recorded), and must be complete: no ``--smoke-test``, no ``--max-samples``, every arm,
and a clean git tree (``--allow-dirty`` to override, recorded). These checks run before the lock
is taken, so a partial run can never consume it. ``--smoke-test`` runs <= 10 val items.

Per-sample JSONL (one line per arm and item): input, expected, output, correct, tier, decided_by,
rule, confidence, p_diagnose, llm_confidence, tau, fallback_reason, error, tier1_ms, recall_ms,
tier2_ms, latency_ms, tokens, cost_usd, equivalent_cost_usd, llm_calls, cache_hits.

Scoring: every sample counts. A sample that raised, or returned something other than
``diagnose``/``retrieve``, is scored as an incorrect ``invalid`` prediction (``n_errors`` and
``n_invalid`` are reported), and either makes the run exit 1.

Summary per arm: accuracy (Wilson 95% CI), macro-F1, per-class P/R/F1, Cohen's kappa, confusion
matrix, the same accuracy/macro-F1/fallback for the 7 domains and for the 5 STEM domains only
(``slices.stem5``: dl, db, bio, net, qc; OS/API share v1's cue lists, KNOWN_DATA_ISSUES R4),
fallback rate (Wilson 95% CI), latency mean/p50/p95 over samples with no LLM cache hit
(n reported), Tier-1 p50/p95 (the < 50 ms target is reported, not asserted), mean equivalent cost
per query, and a per-domain table. Each v2 arm is compared with v1 on the same items: exact
McNemar (Holm over the v2 arms), Wilcoxon on per-item latency (uncached pairs only), and paired
bootstrap 95% CIs (B = 10,000, seed 42) for the differences in accuracy, macro-F1 and p50/p95
latency.

Needs Neo4j (memory recall) and OPENAI_API_KEY for the v1 and hybrid arms, unless every call is
cached. The tier1-only arm runs offline.

Usage:
    uv run python -m eval.bench_router --smoke-test --seed 42 --arms router_v2_tier1_only
    uv run python -m eval.bench_router --split val --arms router_v1_llm router_v2_tier1_only --seed 42
    uv run python -m eval.bench_router --split test --seed 42
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Sequence

from dotenv import load_dotenv

from eval.bench_rag import LOCKS_DIR, acquire_test_lock
from eval.cache import LangChainDiskCache
from eval.config import (ARTIFACTS_DIR, CACHE_DIR, REPO_ROOT, SMOKE_TEST_MAX_SAMPLES, add_common_args,
                         make_run_config, set_global_seed)
from eval.logger import RunLogger, percentile
from eval.router_metrics import (INVALID, LABELS, classification_report, holm, mcnemar_exact, paired_bootstrap,
                                 wilcoxon_paired, wilson_ci)
from eval.router_splits import STEM_DOMAINS, RouterItem, load_router_split, router_items

ARMS = ("router_v1_llm", "router_v2_hybrid", "router_v2_tier1_only")
V1_ARM = "router_v1_llm"
STUDENT_ID = "eval_router_student"  # same student as eval/run_router_v1.py and tests/eval_router.py
TIER1_TARGET_MS = 50.0
META_FIELDS = ("tier", "decided_by", "rule", "confidence", "p_diagnose", "llm_confidence", "tau",
               "fallback_reason", "error", "tier1_ms", "recall_ms", "tier2_ms")


# --------------------------------------------------------------------------- #
# Item selection
# --------------------------------------------------------------------------- #

def select_items(items: Sequence[RouterItem], *, smoke: bool, max_samples: int | None, seed: int) -> list[RouterItem]:
    """All items, or a seeded subset: the smoke subset alternates labels and spreads over domains."""
    if smoke:
        n = min(max_samples or SMOKE_TEST_MAX_SAMPLES, SMOKE_TEST_MAX_SAMPLES)
        rng = random.Random(f"router-bench-smoke:{seed}")
        by_label = {lab: [it for it in items if it.label == lab] for lab in ("diagnose", "retrieve")}
        for pool in by_label.values():
            rng.shuffle(pool)
        out: list[RouterItem] = []
        while len(out) < n and any(by_label.values()):
            for lab in ("diagnose", "retrieve"):
                if by_label[lab] and len(out) < n:
                    out.append(by_label[lab].pop())
        return sorted(out, key=lambda it: it.qid)
    if max_samples and max_samples < len(items):
        keep = set(random.Random(seed).sample(range(len(items)), max_samples))
        return [it for i, it in enumerate(items) if i in keep]
    return list(items)


def arm_order(arms: Sequence[str], k: int) -> list[str]:
    """Rotate the arm order per item so no arm always runs first (warm caches, network drift)."""
    r = k % len(arms)
    return list(arms[r:]) + list(arms[:r])


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #

def make_arm_runners(arms: Sequence[str], *, model, encode) -> dict[str, Callable[[str], dict]]:
    runners: dict[str, Callable[[str], dict]] = {}
    if V1_ARM in arms:
        from baseline_v1 import api as v1

        def run_v1(text: str) -> dict:
            # v1 returns no routing metadata; its only non-LLM path is the definition shortcut,
            # recognisable by its fixed reason string. Everything else made one LLM call.
            out = v1.route(text, STUDENT_ID, [])
            shortcut = out.get("route_reason") == "User asked a direct, short factual definition."
            return {"route": out.get("route"), "route_reason": out.get("route_reason"),
                    "route_meta": {"tier": 1 if shortcut else 2, "decided_by": "rule" if shortcut else "llm",
                                   "rule": "definition_shortcut" if shortcut else None}}

        runners[V1_ARM] = run_v1
    if "router_v2_hybrid" in arms or "router_v2_tier1_only" in arms:
        from src.agents.router_v2 import hybrid_route

        if "router_v2_hybrid" in arms:
            runners["router_v2_hybrid"] = lambda text: hybrid_route(text, STUDENT_ID, [], model=model, encode=encode)
        if "router_v2_tier1_only" in arms:
            runners["router_v2_tier1_only"] = lambda text: hybrid_route(text, STUDENT_ID, [], model=model,
                                                                          encode=encode, tier1_only=True)
    return runners


# --------------------------------------------------------------------------- #
# Aggregation (pure)
# --------------------------------------------------------------------------- #

def _dist(values: Sequence[float]) -> dict[str, Any]:
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    if not vals:
        return {"n": 0, "mean": None, "p50": None, "p95": None}
    return {"n": len(vals), "mean": sum(vals) / len(vals), "p50": percentile(vals, 50), "p95": percentile(vals, 95)}


def scored_prediction(record: dict[str, Any]) -> str:
    """The prediction a sample is scored with: its route, or ``INVALID`` when the sample raised or
    returned something that is not a label. Such samples stay in every denominator."""
    if record.get("error") or record.get("output") not in LABELS:
        return INVALID
    return record["output"]


def slice_metrics(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Accuracy (Wilson 95% CI), macro-F1 and fallback rate over ``records`` (all of them scored)."""
    if not records:
        return {"n": 0, "accuracy": None, "accuracy_wilson_95": [None, None], "macro_f1": None,
                "n_invalid_predictions": 0, "fallback_rate": None, "n_fallback": 0}
    rep = classification_report([r["expected"] for r in records], [scored_prediction(r) for r in records])
    n_fallback = sum(1 for r in records if r.get("tier") == 2)
    return {"n": rep["n"], "accuracy": rep["accuracy"], "accuracy_wilson_95": rep["accuracy_wilson_95"],
            "macro_f1": rep["macro_f1"], "n_invalid_predictions": rep["n_invalid_predictions"],
            "fallback_rate": n_fallback / len(records), "n_fallback": n_fallback}


def domain_slices(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The full 7-domain numbers and the STEM-5 slice that leaves out OS/API (KNOWN_DATA_ISSUES R4)."""
    return {"all7": slice_metrics(records),
            "stem5": slice_metrics([r for r in records if r["domain"] in STEM_DOMAINS])}


def summarize_arm(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Metrics for one arm. Every sample is scored: an errored sample or an output that is not a
    label counts as an incorrect ``INVALID`` prediction (never dropped from a denominator).
    Latency uses the samples that did not raise and made no LLM cache hit."""
    records = list(records)
    y_true = [r["expected"] for r in records]
    y_pred = [scored_prediction(r) for r in records]
    report = classification_report(y_true, y_pred)
    n_errors = sum(1 for r in records if r.get("error"))
    n_invalid = sum(1 for r in records if not r.get("error") and r.get("output") not in LABELS)
    n_fallback = sum(1 for r in records if r.get("tier") == 2)
    fb_lo, fb_hi = wilson_ci(n_fallback, len(records))
    ok = [r for r in records if not r.get("error")]
    uncached = [r["latency_ms"] for r in ok if not r.get("cache_hits")]
    tier1 = [r["tier1_ms"] for r in ok if r.get("p_diagnose") is not None and r.get("tier1_ms") is not None]
    eq = [r.get("equivalent_cost_usd") for r in records]
    eq_known = [c for c in eq if isinstance(c, (int, float))]
    per_domain: dict[str, Any] = {}
    for d in sorted({r["domain"] for r in records}):
        m = slice_metrics([r for r in records if r["domain"] == d])
        per_domain[d] = {k: m[k] for k in ("n", "accuracy", "macro_f1", "fallback_rate", "n_invalid_predictions")}
    return {
        **report,                      # over every sample; INVALID predictions count as wrong
        "n_samples": len(records),
        "n_errors": n_errors,          # samples that raised
        "n_invalid": n_invalid,        # samples that returned a non-label output
        "fallback_rate": (n_fallback / len(records)) if records else None,
        "fallback_wilson_95": [fb_lo, fb_hi],
        "n_fallback": n_fallback,
        "decided_by": dict(sorted(_count(r.get("decided_by") for r in records).items())),
        "tier2_output_errors": sum(1 for r in records if r.get("error_meta")),
        "latency_ms_uncached": _dist(uncached),
        "n_cached_samples_excluded_from_latency": len(ok) - len(uncached),
        "tier1_ms": {**_dist(tier1), "target_ms": TIER1_TARGET_MS,
                     "p95_within_target": (percentile(tier1, 95) < TIER1_TARGET_MS) if tier1 else None},
        "equivalent_cost_usd_per_query": (sum(eq_known) / len(eq_known)) if eq_known and len(eq_known) == len(eq) else None,
        "equivalent_cost_usd_total": sum(eq_known) if eq_known and len(eq_known) == len(eq) else None,
        "llm_calls": sum(int(r.get("llm_calls") or 0) for r in records),
        "slices": domain_slices(records),
        "per_domain": per_domain,
    }


def _count(values) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        out[str(v)] += 1
    return dict(out)


def compare_to_v1(by_arm: dict[str, list[dict[str, Any]]], *, seed: int, B: int = 10_000) -> dict[str, Any]:
    """Paired comparisons of every v2 arm with v1 on the items both arms ran. Errored or invalid
    samples are scored as incorrect (``INVALID``), not dropped. Latency pairs use samples that did
    not raise and made no cache hit in either arm."""
    if V1_ARM not in by_arm:
        return {}
    v1 = {r["qid"]: r for r in by_arm[V1_ARM]}
    out: dict[str, Any] = {}
    for arm, recs in by_arm.items():
        if arm == V1_ARM:
            continue
        mine = {r["qid"]: r for r in recs}
        qids = sorted(set(v1) & set(mine))
        if not qids:
            continue
        y = [v1[q]["expected"] for q in qids]
        pa = [scored_prediction(v1[q]) for q in qids]
        pb = [scored_prediction(mine[q]) for q in qids]
        stem = [i for i, q in enumerate(qids) if v1[q]["domain"] in STEM_DOMAINS]
        unc = [q for q in qids if not v1[q].get("error") and not mine[q].get("error")
               and not v1[q].get("cache_hits") and not mine[q].get("cache_hits")]
        res: dict[str, Any] = {
            "n_paired": len(qids),
            "mcnemar": mcnemar_exact([a == t for a, t in zip(pa, y)], [b == t for b, t in zip(pb, y)]),
            "bootstrap": paired_bootstrap(y, pa, pb, seed=seed, B=B),
            "stem5_bootstrap": (paired_bootstrap([y[i] for i in stem], [pa[i] for i in stem], [pb[i] for i in stem],
                                                 seed=seed, B=B) if stem else None),
            "n_uncached_pairs": len(unc),
            "latency_wilcoxon": None,
            "latency_bootstrap": None,
        }
        if unc:
            la = [v1[q]["latency_ms"] for q in unc]
            lb = [mine[q]["latency_ms"] for q in unc]
            res["latency_wilcoxon"] = wilcoxon_paired(lb, la)
            boot = paired_bootstrap([v1[q]["expected"] for q in unc], [scored_prediction(v1[q]) for q in unc],
                                    [scored_prediction(mine[q]) for q in unc], latency_a=la, latency_b=lb,
                                    seed=seed, B=B)
            res["latency_bootstrap"] = {k: boot[k] for k in ("n", "latency_p50_ms", "latency_p95_ms")}
        out[arm] = res
    arms = list(out)
    for arm, adj in zip(arms, holm([out[a]["mcnemar"]["p_value"] for a in arms])):
        out[arm]["mcnemar"]["p_holm"] = adj
        out[arm]["mcnemar"]["holm_family_size"] = len(arms)
    return out


def test_split_refusal(args: argparse.Namespace) -> str | None:
    """Why a ``--split test`` request must not run (checked before anything is loaded), or None.
    A partial test run would consume the one-shot lock without producing the full evaluation."""
    if args.split != "test":
        return None
    if args.smoke_test:
        return "--smoke-test runs on val only; the test split is evaluated once, in full."
    if args.max_samples:
        return "--max-samples is not allowed on the test split: it is evaluated once, on every item."
    if set(args.arms) != set(ARMS):
        return f"the test split is evaluated once with every arm {list(ARMS)}; got {list(args.arms)}."
    return None


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--split", choices=("val", "test"), default="val")
    p.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    p.add_argument("--split-seed", type=int, default=42, help="which committed router split file to use")
    p.add_argument("--allow-retest", action="store_true", help="run the test split again (recorded in the lock)")
    p.add_argument("--allow-dirty", action="store_true",
                   help="allow a test run from a git tree with uncommitted changes (recorded in the run config)")
    p.add_argument("--artifact", type=Path, default=None,
                   help="Tier-1 artifact (default: src/agents/router_assets/router_tier1_v2.json)")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--locks-dir", type=Path, default=LOCKS_DIR,
                   help="test-split locks (point at the main checkout when running from a worktree)")
    p.add_argument("--cache-root", type=Path, default=CACHE_DIR)
    p.add_argument("--bootstrap-b", type=int, default=10_000)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    refusal = test_split_refusal(args)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    load_dotenv(REPO_ROOT / ".env", override=True)
    set_global_seed(args.seed)
    arms = [a for a in ARMS if a in args.arms]

    from langchain_core.globals import set_llm_cache

    from src.agents import router_v2 as r2

    split = load_router_split(args.split_seed)
    items = select_items(router_items(split, args.split), smoke=args.smoke_test,
                         max_samples=args.max_samples, seed=args.seed)

    model = None
    if any(a != V1_ARM for a in arms):
        model = r2.load_tier1_model(args.artifact or r2.ARTIFACT_PATH)
        if "router_v2_hybrid" in arms:
            r2.require_calibrated(model)
    if args.split == "test" and (model is None or not model.calibrated):
        print("The test split needs the calibrated Tier-1 artifact (run the val calibration first).", file=sys.stderr)
        return 2

    cfg = make_run_config(f"router_bench_{args.split}", args, split=args.split, arms=arms)
    if args.split == "test" and cfg.git_dirty is not False and not args.allow_dirty:
        print(f"The test split must run from a clean git tree (git_dirty={cfg.git_dirty}); commit first or pass "
              "--allow-dirty (recorded).", file=sys.stderr)
        return 2
    lock = None
    if args.split == "test":
        lock = acquire_test_lock(split["_sha256"], allow_retest=args.allow_retest, run_id=cfg.run_id,
                                 argv=sys.argv, git_sha=cfg.git_sha, locks_dir=args.locks_dir)
    caches = {arm: LangChainDiskCache(root=args.cache_root, enabled=cfg.use_cache, namespace=f"llm_router_{arm}")
              for arm in arms}
    artifact_meta = None
    if model is not None:
        artifact_meta = {"path": str(args.artifact or r2.ARTIFACT_PATH), "sha256": model.meta.get("artifact_sha256"),
                         "training_run_id": model.meta["training"].get("run_id"),
                         "calibration": model.calibration}
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "split": {"name": args.split, "file": split["_path"], "sha256": split["_sha256"], "seed": split["seed"]},
        "sample_qids": [it.qid for it in items],
        "arms": arms,
        "student_id": STUDENT_ID,
        "tier1_artifact": artifact_meta,
        "test_lock": str(lock) if lock else None,
        "cache_namespaces": {arm: f"llm_router_{arm}" for arm in arms},
        "interleaving": "arm order rotates by one position per item",
        "allow_dirty": bool(args.allow_dirty),
        "scoring": "errored or non-label outputs are scored as incorrect 'invalid' predictions",
    })

    encode = r2.default_encoder() if model is not None else None
    warmup = {}
    if encode is not None:  # load MiniLM before timing anything
        t0 = time.perf_counter()
        encode(["warm-up"])
        warmup["encoder_load_ms"] = (time.perf_counter() - t0) * 1000.0
    runners = make_arm_runners(arms, model=model, encode=encode)
    if V1_ARM in arms:
        import baseline_v1.agents.router_agent  # noqa: F401  (import before timing)

    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for k, it in enumerate(items):
        for arm in arm_order(arms, k):
            set_llm_cache(caches[arm])
            with logger.sample(f"{arm}:{it.qid}", arm=arm, qid=it.qid, domain=it.domain, input=it.text,
                               expected=it.label) as rec:
                out = runners[arm](it.text)
                meta = out.get("route_meta") or {}
                rec["output"] = out.get("route")
                rec["route_reason"] = out.get("route_reason")
                for f in META_FIELDS:
                    rec[f if f != "error" else "error_meta"] = meta.get(f)
                rec["scores"] = {"correct": out.get("route") == it.label}
            by_arm[arm].append(dict(rec))
        if (k + 1) % 25 == 0:
            print(f"  {k + 1}/{len(items)} items")
    set_llm_cache(None)

    metrics = {
        "split": args.split,
        "n_items": len(items),
        "warmup": warmup,
        "arms": {arm: summarize_arm(by_arm[arm]) for arm in arms},
        "vs_v1": compare_to_v1(by_arm, seed=args.seed, B=args.bootstrap_b),
    }
    cache_stats = {arm: caches[arm].stats for arm in arms}
    summary = logger.finalize(metrics, cache_stats=cache_stats,
                              notes="smoke test: not a benchmark result" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    for arm in arms:
        m = metrics["arms"][arm]
        lat = m["latency_ms_uncached"]
        print(f"{arm:<22} n={m['n_samples']:<4} acc={_f(m['accuracy'])} macroF1={_f(m['macro_f1'])} "
              f"fallback={_f(m['fallback_rate'])} p50={_f(lat['p50'], 1)}ms p95={_f(lat['p95'], 1)}ms "
              f"(uncached n={lat['n']}) errors={m['n_errors']} invalid={m['n_invalid']}")
        st = m["slices"]["stem5"]
        print(f"{'':<22} STEM-5 n={st['n']:<4} acc={_f(st['accuracy'])} macroF1={_f(st['macro_f1'])} "
              f"fallback={_f(st['fallback_rate'])}")
    return run_exit_code(summary["n_errors"], metrics["arms"])


def run_exit_code(n_logged_errors: int, arm_metrics: dict[str, Any]) -> int:
    """1 if any sample raised or any arm returned a non-label output, else 0."""
    if n_logged_errors or any(m["n_errors"] or m["n_invalid"] for m in arm_metrics.values()):
        return 1
    return 0


def _f(x, nd: int = 4) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


if __name__ == "__main__":
    sys.exit(main())
