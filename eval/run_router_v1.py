"""
Run the frozen v1 Router (``baseline_v1.api.route``) on a router dataset, with disk-cached
LLM calls and per-sample JSONL artifacts.

Phase 0 uses this as the end-to-end check of the eval infrastructure (config + cache +
logger + baseline_v1 + Neo4j credentials). All metrics are computed from the actual
router outputs in this run. Smoke-test numbers (<= 10 samples) are not benchmark results.

Needs OPENAI_API_KEY (unless every call is cached) and Neo4j (v1 router reads
long-term memory on every call).

Usage:
    uv run python -m eval.run_router_v1 --smoke-test --seed 42
    uv run python -m eval.run_router_v1 --domain dl --seed 42
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter

from dotenv import load_dotenv

from eval.cache import enable_llm_disk_cache
from eval.config import DATASETS_DIR, REPO_ROOT, add_common_args, make_run_config, set_global_seed
from eval.logger import RunLogger

DOMAINS = ("os", "api", "dl", "db", "bio", "net", "qc")
STUDENT_ID = "eval_router_student"  # same student id as tests/eval_router.py
CLASSES = ("diagnose", "retrieve")


def dataset_path(domain: str):
    name = "router_eval_dataset.json" if domain == "os" else f"router_eval_dataset_{domain}.json"
    return DATASETS_DIR / name


def select_samples(n_total: int, limit: int | None, seed: int) -> list[int]:
    """Deterministic subset: a seeded sample of indices (kept in dataset order)."""
    if limit is None or limit >= n_total:
        return list(range(n_total))
    return sorted(random.Random(seed).sample(range(n_total), limit))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--domain", choices=DOMAINS, default="os")
    add_common_args(parser)
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_dotenv(REPO_ROOT / ".env", override=True)
    set_global_seed(args.seed)

    path = dataset_path(args.domain)
    dataset = json.loads(path.read_text(encoding="utf-8"))
    cfg = make_run_config(f"router_v1_{args.domain}", args, domain=args.domain, baseline="baseline_v1")
    indices = select_samples(len(dataset), cfg.sample_limit, cfg.seed)

    llm_cache = enable_llm_disk_cache(enabled=cfg.use_cache)
    logger = RunLogger(cfg, dataset_path=path, extra_config={"sample_indices": indices})

    from baseline_v1 import api as v1  # deferred: pulls in the v1 agent stack

    y_true, y_pred = [], []
    for i in indices:
        case = dataset[i]
        with logger.sample(i, input=case["user_input"], expected=case["expected_route"]) as rec:
            out = v1.route(case["user_input"], STUDENT_ID, [])
            rec["output"] = out.get("route")
            rec["route_reason"] = out.get("route_reason")
            rec["scores"] = {"correct": out.get("route") == case["expected_route"]}
        if rec.get("error") is None and rec.get("output") is not None:
            y_true.append(case["expected_route"])
            y_pred.append(rec["output"])

    n = len(y_true)
    metrics = {
        "n_scored": n,
        "accuracy": (sum(t == p for t, p in zip(y_true, y_pred)) / n) if n else None,
        "confusion": {f"{t}->{p}": c for (t, p), c in sorted(Counter(zip(y_true, y_pred)).items())},
        "label_counts": dict(Counter(y_true)),
    }
    summary = logger.finalize(metrics, cache_stats=llm_cache.stats,
                              notes="smoke test: not a benchmark result" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    print(f"Accuracy on {n} scored samples: {metrics['accuracy']}")
    return 0 if summary["n_errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
