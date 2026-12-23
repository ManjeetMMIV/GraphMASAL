"""
ONNX vs torch parity for the two runtime models
===============================================
The Render deployment runs ``GRAPHMASAL_MODEL_BACKEND=onnx`` (src/retrieval/onnx_models.py) to fit
in 512 MB. This script measures how far its outputs are from the torch path every eval and paper
number uses, on real corpus text (data_md/ paragraphs):

* bi-encoder (``all-MiniLM-L6-v2``): per text, cosine and max |diff| between the two 384-d
  embeddings (str path), plus the list path over all texts at once (the router's call).
* cross-encoder (``ms-marco-MiniLM-L-6-v2``): per query, raw logits of both backends through the app's
  ``CrossEncoderScorer.logits`` over the same candidate passages, max |diff|, and whether the
  ranking of the candidates is identical.

Long inputs are included on purpose (paragraphs above the 256 / 512 token limits) so truncation is
compared too. Nothing is tuned here; the numbers are only measured.

    python -m eval.onnx_parity --smoke-test --seed 42
    python -m eval.onnx_parity --seed 42
"""
from __future__ import annotations

import argparse
import hashlib
import random
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402

from eval.config import add_common_args, make_run_config, set_global_seed  # noqa: E402
from eval.logger import RunLogger  # noqa: E402

CORPUS_DIR = REPO_ROOT / "data_md"
N_TEXTS = 200
N_CANDIDATES = 10
MIN_CHARS = 40
QUERIES = (
    "What is a page table and why is it needed?",
    "How does a translation lookaside buffer speed up address translation?",
    "What are the four conditions necessary for deadlock?",
    "How does the multi-level feedback queue scheduler work?",
    "What is the difference between a mutex and a semaphore?",
    "Why do condition variables need a while loop around wait?",
    "How does a file system keep track of free blocks?",
    "What happens during a context switch?",
    "What is TCP congestion control?",                 # out of domain for this corpus
    "Explain how a binary search tree is balanced.",   # out of domain for this corpus
)


def corpus_paragraphs(corpus_dir: Path = CORPUS_DIR) -> list[str]:
    paras: list[str] = []
    for f in sorted(corpus_dir.rglob("*.md")):
        paras += [p.strip() for p in f.read_text(encoding="utf-8", errors="ignore").split("\n\n")
                  if len(p.strip()) >= MIN_CHARS]
    return paras


def plan_samples(paras: list[str], seed: int, limit: int | None) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """(embedding texts, [(query, candidates)]): seeded, and with at most ``limit`` samples in total."""
    rng = random.Random(seed)
    longest = sorted(paras, key=len, reverse=True)[:5]          # above the token limits
    texts = longest + rng.sample(paras, min(N_TEXTS - len(longest), len(paras)))
    ce = [(q, rng.sample(paras, N_CANDIDATES - 1) + [longest[i % len(longest)]]) for i, q in enumerate(QUERIES)]
    if limit is not None:
        n_ce = min(3, len(ce), max(limit - 1, 0))
        texts, ce = texts[: max(limit - n_ce, 1)], ce[:n_ce]
    return texts, ce


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def main(argv: list[str] | None = None) -> dict:
    parser = add_common_args(argparse.ArgumentParser(description="ONNX vs torch model parity"))
    args = parser.parse_args(argv)
    set_global_seed(args.seed)
    cfg = make_run_config("onnx_parity", args)

    from src.retrieval.cross_encoder import DEFAULT_CROSS_ENCODER, CrossEncoderScorer, _load_torch_cross_encoder
    from src.retrieval.onnx_models import DEFAULT_ENCODER, OnnxCrossEncoder, OnnxSentenceEncoder
    from src.retrieval.search import _get_torch_sentence_transformer

    paras = corpus_paragraphs()
    texts, ce_samples = plan_samples(paras, args.seed, cfg.sample_limit)

    torch_enc = _get_torch_sentence_transformer(DEFAULT_ENCODER)
    onnx_enc = OnnxSentenceEncoder(DEFAULT_ENCODER)
    torch_ce = CrossEncoderScorer(DEFAULT_CROSS_ENCODER, model=_load_torch_cross_encoder(DEFAULT_CROSS_ENCODER, 512))
    onnx_ce = CrossEncoderScorer(DEFAULT_CROSS_ENCODER, model=OnnxCrossEncoder(DEFAULT_CROSS_ENCODER, max_length=512))

    logger = RunLogger(cfg, extra_config={
        "corpus_dir": str(CORPUS_DIR.relative_to(REPO_ROOT)), "n_corpus_paragraphs": len(paras),
        "encoder": DEFAULT_ENCODER, "cross_encoder": DEFAULT_CROSS_ENCODER,
        "onnx_file": "onnx/model.onnx", "queries": list(QUERIES)})

    cosines, emb_diffs, ce_diffs, rank_same = [], [], [], []
    for i, text in enumerate(texts):
        with logger.sample(f"embed-{i:03d}", reraise=True, input={"kind": "embed", "text_sha": _sha(text),
                                                                   "chars": len(text), "preview": text[:120]}) as rec:
            a = np.asarray(torch_enc.encode(text), dtype=np.float64)
            b = np.asarray(onnx_enc.encode(text), dtype=np.float64)
            cos = float(a @ b / (np.linalg.norm(a) * np.linalg.norm(b)))
            diff = float(np.abs(a - b).max())
            rec["scores"] = {"cosine": cos, "max_abs_diff": diff, "norm_torch": float(np.linalg.norm(a)),
                             "norm_onnx": float(np.linalg.norm(b))}
            cosines.append(cos)
            emb_diffs.append(diff)

    for j, (query, cands) in enumerate(ce_samples):
        with logger.sample(f"cross-{j:02d}", reraise=True, input={"kind": "cross", "query": query,
                                                                   "candidate_shas": [_sha(c) for c in cands]}) as rec:
            lt = np.asarray(torch_ce.logits(query, cands))
            lo = np.asarray(onnx_ce.logits(query, cands))
            same = bool((np.argsort(-lt, kind="stable") == np.argsort(-lo, kind="stable")).all())
            rec["output"] = {"logits_torch": lt.tolist(), "logits_onnx": lo.tolist()}
            rec["scores"] = {"max_abs_diff": float(np.abs(lt - lo).max()), "ranking_identical": same}
            ce_diffs.append(float(np.abs(lt - lo).max()))
            rank_same.append(same)

    batch_diff = float(np.abs(np.asarray(torch_enc.encode(texts, normalize_embeddings=True), dtype=np.float64)
                              - np.asarray(onnx_enc.encode(texts, normalize_embeddings=True), dtype=np.float64)).max())
    metrics = {
        "n_embed": len(texts), "n_cross_queries": len(ce_samples),
        "embed_min_cosine": min(cosines), "embed_mean_cosine": float(np.mean(cosines)),
        "embed_max_abs_diff": max(emb_diffs), "embed_batch_max_abs_diff": batch_diff,
        "cross_max_abs_logit_diff": max(ce_diffs) if ce_diffs else None,
        "cross_rankings_identical": f"{sum(rank_same)}/{len(rank_same)}",
    }
    summary = logger.finalize(metrics, quiet=True)
    print(f"run {cfg.run_id} -> {logger.dir}")
    for k, v in metrics.items():
        print(f"  {k}: {v}")
    return summary


if __name__ == "__main__":
    main()
