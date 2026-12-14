"""
Offline retrieval coverage of one domain's corpus (Phase 5, harness layer 2; zero API cost, no Neo4j).

Compares corpora written by ``scripts/ingest_domain_corpus.py`` (dry-run ``corpus_<key>.jsonl`` files,
each line a chunk with its MiniLM embedding) on the same dev questions:

* questions: the domain's router items from ``train`` + ``val`` and its RAGAS ``val`` items. The
  Phase 4 router ``test`` items are never used (they were read during the Phase 5 audit), and the
  RAGAS ``test`` items stay untouched;
* retrieval: MiniLM cosine top-``k`` over the corpus, then the ms-marco cross-encoder
  (``src.retrieval.cross_encoder``, sigmoid-calibrated) on those candidates;
* per question: retrieved chunk ids, cosine and cross-encoder scores, and whether the best
  cross-encoder score reaches ``tau_abstain`` from the Phase 1 thresholds file (that threshold was
  tuned on the old corpus; it is a fixed yardstick here, not a decision rule);
* summary per corpus: chunk count, mean/median/p90 best cross-encoder score, share >= tau_abstain, mean best cosine.

Usage:
    uv run python -m eval.bench_net_coverage --corpus toc=<ingest run id> --corpus pd=<ingest run id> --seed 42
    uv run python -m eval.bench_net_coverage --corpus toc=<ingest run id> --smoke-test --seed 42
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from eval.config import ARTIFACTS_DIR, REPO_ROOT, add_common_args, make_run_config, set_global_seed
from eval.logger import RunLogger

THRESHOLDS = REPO_ROOT / "eval" / "thresholds" / "adaptive_chrag_v2.cross-encoder__ms-marco-MiniLM-L-6-v2.json"
RAGAS_SPLIT = REPO_ROOT / "eval" / "splits" / "ragas_split_s42.json"


def dev_questions(domain_key: str) -> list[dict[str, str]]:
    """The domain's dev questions: router train+val, RAGAS val. Never a test item."""
    from eval.router_splits import load_router_split, router_items

    out = [{"qid": f"router:{it.qid}", "split": it.split, "text": it.text}
           for it in router_items(load_router_split(42), ("train", "val")) if it.domain == domain_key]
    split = json.loads(RAGAS_SPLIT.read_text(encoding="utf-8"))["domains"].get(domain_key)
    if split:
        data = json.loads((REPO_ROOT / split["path"]).read_text(encoding="utf-8"))
        out += [{"qid": f"ragas:{domain_key}:{i}", "split": "val", "text": data[i]["question"]} for i in split["val"]]
    return out


def load_corpus(path: Path) -> tuple[list[dict[str, Any]], np.ndarray]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    emb = np.asarray([r.pop("embedding") for r in rows], dtype=float)
    emb /= np.linalg.norm(emb, axis=1, keepdims=True).clip(min=1e-12)
    return rows, emb


def retrieve(q_emb: np.ndarray, rows: Sequence[dict], emb: np.ndarray, k: int) -> list[tuple[dict, float]]:
    q = q_emb / max(float(np.linalg.norm(q_emb)), 1e-12)
    sims = emb @ q
    order = sorted(range(len(rows)), key=lambda i: (-sims[i], rows[i]["id"]))[:k]
    return [(rows[i], float(sims[i])) for i in order]


def summarize(records: Sequence[dict[str, Any]], tau: float) -> dict[str, Any]:
    best = [r["best_ce"] for r in records]
    return {"n": len(records), "best_ce_mean": statistics.fmean(best) if best else None,
            "best_ce_median": statistics.median(best) if best else None,
            # p90 by linear interpolation between order statistics (statistics.quantiles, inclusive).
            "best_ce_p90": (statistics.quantiles(best, n=10, method="inclusive")[8] if len(best) > 1
                            else (best[0] if best else None)),
            "share_ge_tau_abstain": (sum(b >= tau for b in best) / len(best)) if best else None,
            "best_cosine_mean": statistics.fmean(r["best_cosine"] for r in records) if records else None}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--corpus", action="append", required=True, metavar="LABEL=INGEST_RUN_ID",
                   help="a dry-run ingest run under --artifacts-root (repeatable)")
    p.add_argument("--domain-key", default="net")
    p.add_argument("--k", type=int, default=20, help="MiniLM candidates per question before the cross-encoder")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    set_global_seed(args.seed)
    corpora = {}
    for spec in args.corpus:
        label, run_id = spec.split("=", 1)
        corpora[label] = (run_id, args.artifacts_root / run_id / f"corpus_{args.domain_key}.jsonl")
    questions = dev_questions(args.domain_key)
    if args.smoke_test:
        questions = questions[:10]
    elif args.max_samples:
        questions = questions[: args.max_samples]
    tau = float(json.loads(THRESHOLDS.read_text(encoding="utf-8"))["tau_abstain"])

    from sentence_transformers import SentenceTransformer
    from src.retrieval.cross_encoder import CrossEncoderScorer

    model = SentenceTransformer("all-MiniLM-L6-v2")
    scorer = CrossEncoderScorer()
    q_embs = model.encode([q["text"] for q in questions])

    cfg = make_run_config("net_coverage", args, domain_key=args.domain_key, corpora={k: v[0] for k, v in corpora.items()},
                          k=args.k, tau_abstain=tau)
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "questions": [q["qid"] for q in questions], "corpora": {k: str(v[1]) for k, v in corpora.items()},
        "tau_abstain_source": str(THRESHOLDS)})
    per_corpus: dict[str, list[dict]] = {}
    n_chunks: dict[str, int] = {}
    for label, (run_id, path) in corpora.items():
        rows, emb = load_corpus(path)
        recs = []
        for q, q_emb in zip(questions, q_embs):
            with logger.sample(f"{label}:{q['qid']}", reraise=True, input=q["text"], corpus=label,
                               ingest_run=run_id, qid=q["qid"], split=q["split"]) as rec:
                cands = retrieve(np.asarray(q_emb), rows, emb, args.k)
                ce = scorer.score(q["text"], [c["content"] for c, _ in cands], purpose="coverage")
                ranked = sorted(zip(cands, ce), key=lambda p: -p[1])
                rec["retrieved_ids"] = [c["id"] for (c, _), _ in ranked[:5]]
                rec["scores"] = {c["id"]: {"cosine": round(s, 6), "ce": round(x, 6)} for (c, s), x in ranked[:5]}
                rec["best_ce"] = max(ce) if ce else 0.0
                rec["best_cosine"] = max(s for _, s in cands) if cands else 0.0
                rec["output"] = rec["best_ce"] >= tau
                recs.append(dict(rec))
        per_corpus[label] = recs
        n_chunks[label] = len(rows)
    metrics = {"tau_abstain": tau, "n_questions": len(questions),
               "by_corpus": {label: {"n_chunks": n_chunks[label], **summarize(recs, tau)}
                             for label, recs in per_corpus.items()}}
    logger.finalize(metrics, notes="smoke test" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    print(json.dumps(metrics, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
