"""
Train the Tier-1 router classifier (Phase 4) on the router TRAIN split only. Offline: no API calls.

Model: L2-regularized logistic regression on standardized features: the normalized
``all-MiniLM-L6-v2`` embedding (384 dims) plus 6 binary lexical features
(``src.agents.router_v2.LEXICAL_FEATURES``). The positive class is ``diagnose``.

Model selection: C in {0.1, 0.3, 1, 3, 10}, by mean log-loss over 5-fold stratified CV on train
(seeded; the scaler is fitted inside each fold). Ties go to the smaller C (stronger
regularization). The chosen model is refit on all of train. Feature scaling, C selection and the
fitted weights therefore come from train only; the MiniLM encoder is pretrained and frozen.

Diagnostic only (never used for any choice, and never written into the artifact): a
leave-one-domain-out accuracy and macro-F1 over **train + val** with the already chosen C, to
show how the classifier transfers to an unseen curriculum. This is the only place val is read
here. The test split is never read. tau is calibrated on val afterwards
(``eval/calibrate_router.py``).

Embeddings are cached on disk (``eval/cache/minilm_router``), keyed by the SHA-256 of
(model, normalize flag, sentence-transformers version, text) (CLAUDE.md rule 5).

Outputs:
* ``eval/artifacts/<run_id>/``: config, per-item ``samples.jsonl`` (train items with in-sample and
  out-of-fold P(diagnose)), ``summary.json``, and a copy of the artifact.
* ``src/agents/router_assets/router_tier1_v2.json``: the artifact with ``calibration: null``. A
  smoke run or a ``--max-samples`` run (trained on part of train) never writes it, and an existing
  artifact is only replaced with ``--force``.

Usage:
    uv run python -m eval.train_router_tier1 --seed 42
    uv run python -m eval.train_router_tier1 --smoke-test --seed 42
"""
from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np

from eval.cache import JSONDiskCache
from eval.config import ARTIFACTS_DIR, CACHE_DIR, add_common_args, make_run_config, set_global_seed
from eval.logger import RunLogger
from eval.router_metrics import classification_report
from eval.router_splits import RouterItem, load_router_split, router_items

C_GRID = (0.1, 0.3, 1.0, 3.0, 10.0)
CV_FOLDS = 5
EMBED_CACHE_NAMESPACE = "minilm_router"
SMOKE_PER_CLASS = 5


def embed_with_cache(texts: Sequence[str], encode: Callable[[Sequence[str]], np.ndarray] | None,
                     cache: JSONDiskCache) -> tuple[np.ndarray, int]:
    """Embeddings for ``texts`` (cached per text). Returns ``(matrix, n_cache_hits)``."""
    from src.agents import router_v2 as r2

    st_version = version("sentence-transformers")
    keys = [{"kind": "router_embedding", "model": r2.EMBEDDING_MODEL, "normalize": True,
             "sentence_transformers": st_version, "text": t} for t in texts]
    from eval.cache import stable_hash

    out: list[list[float] | None] = []
    missing: list[int] = []
    for i, k in enumerate(keys):
        hit = cache.get(stable_hash(k))
        out.append(hit["embedding"] if hit else None)
        if hit is None:
            missing.append(i)
    if missing:
        if encode is None:
            encode = r2.default_encoder()
        vecs = encode([texts[i] for i in missing])
        for i, v in zip(missing, vecs):
            vec = [float(x) for x in v]
            cache.set(stable_hash(keys[i]), {"embedding": vec}, request={"model": r2.EMBEDDING_MODEL, "text_chars": len(texts[i])})
            out[i] = vec
    return np.asarray(out, dtype=np.float64), len(texts) - len(missing)


def make_pipeline(C: float, seed: int):
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline as _mk
    from sklearn.preprocessing import StandardScaler

    return _mk(StandardScaler(), LogisticRegression(C=C, solver="lbfgs", max_iter=10_000, random_state=seed))


def select_C(X: np.ndarray, y: np.ndarray, seed: int, grid: Sequence[float] = C_GRID,
             folds: int = CV_FOLDS) -> tuple[float, dict[str, Any], np.ndarray]:
    """C with the lowest mean CV log-loss (ties -> smaller C); also its out-of-fold P(diagnose)."""
    from sklearn.metrics import log_loss
    from sklearn.model_selection import StratifiedKFold

    skf = StratifiedKFold(n_splits=folds, shuffle=True, random_state=seed)
    splits = list(skf.split(X, y))
    results: dict[str, Any] = {}
    oof_by_C: dict[float, np.ndarray] = {}
    for C in grid:
        oof = np.zeros(len(y))
        losses = []
        for tr, va in splits:
            model = make_pipeline(C, seed).fit(X[tr], y[tr])
            p = model.predict_proba(X[va])[:, 1]
            oof[va] = p
            losses.append(log_loss(y[va], p, labels=[0, 1]))
        results[str(C)] = {"mean_log_loss": float(np.mean(losses)), "fold_log_loss": [float(x) for x in losses],
                           "oof_accuracy": float(np.mean((oof >= 0.5) == y))}
        oof_by_C[C] = oof
    best = min(grid, key=lambda c: (round(results[str(c)]["mean_log_loss"], 12), c))
    return best, results, oof_by_C[best]


def artifact_from_pipeline(pipeline, *, C: float, cv: dict[str, Any], training: dict[str, Any]) -> dict[str, Any]:
    from src.agents import router_v2 as r2

    scaler, lr = pipeline[0], pipeline[-1]
    if list(lr.classes_) != [0, 1]:
        raise ValueError(f"unexpected classes {lr.classes_}")
    return {
        "kind": r2.ARTIFACT_KIND,
        "schema_version": r2.ARTIFACT_SCHEMA_VERSION,
        "feature_spec": r2.FEATURE_SPEC,
        "embedding": {"model": r2.EMBEDDING_MODEL, "dim": r2.EMBEDDING_DIM, "normalize": True},
        "lexical_features": list(r2.LEXICAL_FEATURES),
        "positive_label": "diagnose",
        "C": float(C),
        "coef": [float(x) for x in lr.coef_[0]],
        "intercept": float(lr.intercept_[0]),
        "scaler": {"mean": [float(x) for x in scaler.mean_], "scale": [float(x) for x in scaler.scale_]},
        "cv": cv,
        "training": training,
        "calibration": None,
    }


def lodo_diagnostic(items: Sequence[RouterItem], X: np.ndarray, y: np.ndarray, C: float, seed: int) -> dict[str, Any]:
    """Leave-one-domain-out accuracy/macro-F1 (diagnostic; not used for any choice)."""
    out = {}
    domains = sorted({it.domain for it in items})
    for d in domains:
        held = np.array([it.domain == d for it in items])
        if held.all() or not held.any() or len(set(y[~held])) < 2:
            continue
        model = make_pipeline(C, seed).fit(X[~held], y[~held])
        pred = model.predict_proba(X[held])[:, 1] >= 0.5
        y_true = ["diagnose" if v else "retrieve" for v in y[held]]
        y_pred = ["diagnose" if v else "retrieve" for v in pred]
        rep = classification_report(y_true, y_pred)
        out[d] = {"n": rep["n"], "accuracy": rep["accuracy"], "macro_f1": rep["macro_f1"]}
    return out


def smoke_subset(items: Sequence[RouterItem], seed: int, per_class: int = SMOKE_PER_CLASS) -> list[RouterItem]:
    rng = random.Random(f"router-tier1-smoke:{seed}")
    out = []
    for label in ("diagnose", "retrieve"):
        pool = [it for it in items if it.label == label]
        out.extend(rng.sample(pool, min(per_class, len(pool))))
    return sorted(out, key=lambda it: it.qid)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--split-seed", type=int, default=42, help="which committed router split file to use")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--cache-root", type=Path, default=CACHE_DIR)
    p.add_argument("--output", type=Path, default=None,
                   help="artifact path (default: src/agents/router_assets/router_tier1_v2.json)")
    p.add_argument("--force", action="store_true", help="replace an existing artifact (its calibration is lost)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    set_global_seed(args.seed)
    from src.agents import router_v2 as r2

    output = args.output or r2.ARTIFACT_PATH
    partial = bool(args.smoke_test or args.max_samples)  # trained on part of train: never the production artifact
    if not partial and output.exists() and not args.force:
        print(f"{output} exists; pass --force to replace it (a new artifact starts uncalibrated).", file=sys.stderr)
        return 2

    split = load_router_split(args.split_seed)
    train = router_items(split, "train")
    if args.smoke_test or args.max_samples:
        train = smoke_subset(train, args.seed, per_class=min(SMOKE_PER_CLASS, (args.max_samples or 10) // 2)) \
            if args.smoke_test else train[: args.max_samples]
    cfg = make_run_config("router_tier1_train", args, split="train", split_file=split["_path"],
                          split_sha256=split["_sha256"])
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "split": {"file": split["_path"], "sha256": split["_sha256"], "seed": split["seed"]},
        "n_train": len(train), "c_grid": list(C_GRID), "cv_folds": CV_FOLDS,
        "packages_extra": {"scikit-learn": version("scikit-learn"),
                           "sentence-transformers": version("sentence-transformers")},
    })

    texts = [it.text for it in train]
    y = np.array([1 if it.label == "diagnose" else 0 for it in train])
    cache = JSONDiskCache(EMBED_CACHE_NAMESPACE, root=args.cache_root, enabled=not args.no_cache)
    emb, hits = embed_with_cache(texts, None, cache)
    X = r2.build_features(texts, emb)

    folds = min(CV_FOLDS, int(np.bincount(y, minlength=2).min()))
    C, cv_results, oof = select_C(X, y, args.seed, folds=folds)
    pipeline = make_pipeline(C, args.seed).fit(X, y)
    p_in = pipeline.predict_proba(X)[:, 1]

    for it, pi, po in zip(train, p_in, oof):
        logger.log_sample({
            "sample_id": it.qid, "input": it.text, "expected": it.label,
            "output": "diagnose" if pi >= 0.5 else "retrieve", "domain": it.domain,
            "scores": {"p_diagnose_in_sample": float(pi), "p_diagnose_oof": float(po),
                       "correct_oof": bool((po >= 0.5) == (it.label == "diagnose"))},
        })

    labels = ["diagnose" if v else "retrieve" for v in y]
    oof_pred = ["diagnose" if p >= 0.5 else "retrieve" for p in oof]
    lodo = None
    if not partial:
        both = router_items(split, ("train", "val"))
        emb_b, _ = embed_with_cache([it.text for it in both], None, cache)
        X_b = r2.build_features([it.text for it in both], emb_b)
        y_b = np.array([1 if it.label == "diagnose" else 0 for it in both])
        lodo = lodo_diagnostic(both, X_b, y_b, C, args.seed)

    training = {
        "split_file": "eval/splits/" + Path(split["_path"]).name,
        "split_sha256": split["_sha256"],
        "dataset_sha256": {d: e["sha256"] for d, e in split["domains"].items()},
        "n_train": len(train),
        "n_by_label": dict(Counter(labels)),
        "seed": args.seed,
        "run_id": cfg.run_id,
        "git_sha": cfg.git_sha,
        "git_dirty": cfg.git_dirty,
        "smoke_test": cfg.smoke_test,
        "sklearn_version": version("scikit-learn"),
        "sentence_transformers_version": version("sentence-transformers"),
    }
    cv = {"folds": folds, "grid": list(C_GRID), "selection": "min mean log-loss (ties -> smaller C)",
          "results": cv_results}
    artifact = artifact_from_pipeline(pipeline, C=C, cv=cv, training=training)
    r2.validate_artifact(artifact)  # the router must accept what we write

    # numpy inference (what the router runs) must reproduce scikit-learn's probabilities
    model = r2.validate_artifact(artifact)
    max_abs = float(np.max(np.abs(model.p_diagnose(X) - p_in)))
    if max_abs > 1e-9:
        raise AssertionError(f"numpy inference differs from scikit-learn by {max_abs}")

    logger._write_json("tier1_artifact.json", artifact)
    wrote = None
    if not partial:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")
        wrote = str(output)

    metrics = {
        "C": C,
        "cv": cv_results,
        "oof_report": classification_report(labels, oof_pred),
        "in_sample_accuracy": float(np.mean((p_in >= 0.5) == y)),
        "numpy_vs_sklearn_max_abs_diff": max_abs,
        "embedding_cache_hits": hits,
        "lodo_diagnostic_train_plus_val": lodo,
        "artifact_written_to": wrote,
    }
    note = ("smoke test: not a benchmark result; artifact not written" if cfg.smoke_test else
            f"--max-samples {args.max_samples}: trained on part of train; artifact not written" if partial else None)
    summary = logger.finalize(metrics, notes=note)
    print(f"Artifacts: {logger.dir}")
    print(f"Chosen C={C}  CV log-loss={cv_results[str(C)]['mean_log_loss']:.4f}  "
          f"OOF accuracy={metrics['oof_report']['accuracy']:.4f} (n={len(train)})")
    if lodo:
        print("LODO (train+val, diagnostic): " + ", ".join(f"{d}={v['accuracy']:.3f}" for d, v in lodo.items()))
    print(f"Artifact: {wrote or '(partial run: not written; copy in run dir)'}")
    return 0 if summary["n_errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
