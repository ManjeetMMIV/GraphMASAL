"""
Pure metrics for the router benchmark (Phase 4). No I/O, no model calls.

Classification: accuracy, per-class precision/recall/F1, macro-F1, Cohen's kappa, confusion
matrix, Wilson score interval for a proportion.

Paired comparison of two arms on the same items:

* exact McNemar test on the discordant pairs (two-sided binomial, p = 0.5);
* Wilcoxon signed-rank test on per-item latency differences;
* paired bootstrap (resample items with replacement; B = 10,000, seeded) for the difference in
  accuracy, macro-F1 and p50/p95 latency, with percentile 95% intervals.

Percentiles use linear interpolation between closest ranks (``numpy.percentile`` default and
``eval.logger.percentile``), so bootstrap and point estimates agree.

Invalid predictions: a router output that is not a label, or a sample that raised, is scored as
the prediction ``INVALID``. It is wrong for every item: a false negative for the item's true
class and a false positive for no class (an extra predicted column in the confusion matrix, which
contributes nothing to kappa's chance agreement). Gold labels must be in ``LABELS``.
"""
from __future__ import annotations

import math
from typing import Any, Sequence

import numpy as np

from eval.graph_metrics import holm_adjust

LABELS = ("diagnose", "retrieve")
INVALID = "invalid"
BOOTSTRAP_B = 10_000


def accuracy(y_true: Sequence[str], y_pred: Sequence[str]) -> float | None:
    _check(y_true, y_pred)
    return (sum(t == p for t, p in zip(y_true, y_pred)) / len(y_true)) if y_true else None


def confusion(y_true: Sequence[str], y_pred: Sequence[str], labels: Sequence[str] = LABELS) -> dict[str, dict[str, int]]:
    """``confusion[true][pred]`` counts. Predictions may also be ``INVALID`` (an extra column)."""
    _check(y_true, y_pred)
    out = {t: {**{p: 0 for p in labels}, INVALID: 0} for t in labels}
    for t, p in zip(y_true, y_pred):
        if t not in out or p not in out[t]:
            raise ValueError(f"label outside {tuple(labels)}: true={t!r} pred={p!r}")
        out[t][p] += 1
    return out


def per_class(y_true: Sequence[str], y_pred: Sequence[str], labels: Sequence[str] = LABELS) -> dict[str, dict[str, Any]]:
    """Precision/recall/F1/support per class. An undefined ratio (0/0) is reported as 0.0, as
    scikit-learn does with ``zero_division=0``."""
    cm = confusion(y_true, y_pred, labels)
    out = {}
    for c in labels:
        tp = cm[c][c]
        fp = sum(cm[t][c] for t in labels if t != c)
        fn = sum(n for p, n in cm[c].items() if p != c)  # INVALID predictions included
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        out[c] = {"precision": prec, "recall": rec, "f1": f1, "support": tp + fn}
    return out


def macro_f1(y_true: Sequence[str], y_pred: Sequence[str], labels: Sequence[str] = LABELS) -> float | None:
    if not y_true:
        return None
    pc = per_class(y_true, y_pred, labels)
    return sum(pc[c]["f1"] for c in labels) / len(labels)


def n_invalid(y_pred: Sequence[str]) -> int:
    return sum(1 for p in y_pred if p == INVALID)


def cohen_kappa(y_true: Sequence[str], y_pred: Sequence[str], labels: Sequence[str] = LABELS) -> float | None:
    if not y_true:
        return None
    cm = confusion(y_true, y_pred, labels)
    n = len(y_true)
    po = sum(cm[c][c] for c in labels) / n
    pe = sum((sum(cm[c].values()) / n) * (sum(cm[t][c] for t in labels) / n) for c in labels)
    return 1.0 if pe == 1.0 else (po - pe) / (1.0 - pe)


def wilson_ci(k: int, n: int, z: float = 1.959963984540054) -> tuple[float | None, float | None]:
    """Wilson score 95% interval for k successes out of n."""
    if n <= 0:
        return None, None
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def classification_report(y_true: Sequence[str], y_pred: Sequence[str], labels: Sequence[str] = LABELS) -> dict[str, Any]:
    n = len(y_true)
    k = sum(t == p for t, p in zip(y_true, y_pred))
    lo, hi = wilson_ci(k, n)
    return {
        "n": n,
        "accuracy": accuracy(y_true, y_pred),
        "accuracy_wilson_95": [lo, hi],
        "macro_f1": macro_f1(y_true, y_pred, labels),
        "cohen_kappa": cohen_kappa(y_true, y_pred, labels),
        "per_class": per_class(y_true, y_pred, labels) if n else {},
        "confusion": confusion(y_true, y_pred, labels),
        "n_invalid_predictions": n_invalid(y_pred),
    }


def mcnemar_exact(a_correct: Sequence[bool], b_correct: Sequence[bool]) -> dict[str, Any]:
    """Exact McNemar test of arm A vs arm B on the same items.

    ``b01`` = items only B got right, ``b10`` = items only A got right. The two-sided p-value is
    ``min(1, 2 * P[X <= min(b01, b10)])`` with ``X ~ Binomial(b01 + b10, 0.5)``; it is 1.0 when
    there are no discordant pairs.
    """
    if len(a_correct) != len(b_correct):
        raise ValueError("paired samples must have equal length")
    b10 = sum(bool(a) and not bool(b) for a, b in zip(a_correct, b_correct))
    b01 = sum(bool(b) and not bool(a) for a, b in zip(a_correct, b_correct))
    n = b01 + b10
    if n == 0:
        p = 1.0
    else:
        tail = sum(math.comb(n, i) for i in range(min(b01, b10) + 1)) / 2 ** n
        p = min(1.0, 2 * tail)
    return {"n": len(a_correct), "only_a_correct": b10, "only_b_correct": b01, "p_value": p}


def wilcoxon_paired(a: Sequence[float], b: Sequence[float], tol: float = 0.0) -> dict[str, Any]:
    """Two-sided Wilcoxon signed-rank test on ``a - b`` (zero differences dropped)."""
    from scipy import stats

    if len(a) != len(b):
        raise ValueError("paired samples must have equal length")
    diffs = [float(x) - float(y) for x, y in zip(a, b)]
    nonzero = [d for d in diffs if abs(d) > tol]
    p = float(stats.wilcoxon(nonzero, zero_method="wilcox", alternative="two-sided").pvalue) if nonzero else None
    return {"n": len(diffs), "n_nonzero": len(nonzero),
            "median_diff": float(np.median(diffs)) if diffs else None, "p_value": p}


def _macro_f1_rows(y_true: np.ndarray, y_pred: np.ndarray, classes: Sequence[int] = (0, 1)) -> np.ndarray:
    """Macro-F1 over ``classes`` for each row of integer-coded arrays. A prediction code outside
    ``classes`` (``INVALID``) is a false negative for the true class and a false positive for none."""
    f1s = []
    for c in classes:
        pos_true, pos_pred = y_true == c, y_pred == c
        tp = np.sum(pos_true & pos_pred, axis=1)
        fp = np.sum(~pos_true & pos_pred, axis=1)
        fn = np.sum(pos_true & ~pos_pred, axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            prec = np.where(tp + fp > 0, tp / np.maximum(tp + fp, 1), 0.0)
            rec = np.where(tp + fn > 0, tp / np.maximum(tp + fn, 1), 0.0)
            f1 = np.where(prec + rec > 0, 2 * prec * rec / np.where(prec + rec > 0, prec + rec, 1), 0.0)
        f1s.append(f1)
    return sum(f1s) / len(f1s)


def _codes(values: Sequence[str], labels: Sequence[str] = LABELS) -> np.ndarray:
    """Integer codes: the label's index in ``labels``; anything else (``INVALID``) -> len(labels)."""
    index = {lab: i for i, lab in enumerate(labels)}
    return np.asarray([index.get(v, len(labels)) for v in values], dtype=np.int64)


def paired_bootstrap(y_true: Sequence[str], pred_a: Sequence[str], pred_b: Sequence[str], *,
                     latency_a: Sequence[float] | None = None, latency_b: Sequence[float] | None = None,
                     B: int = BOOTSTRAP_B, seed: int = 42, positive: str = "diagnose") -> dict[str, Any]:
    """Percentile 95% CIs of (B - A) for accuracy, macro-F1 and (if given) p50/p95 latency.

    Every replicate resamples the same item indices for both arms, so the pairing is kept.
    """
    n = len(y_true)
    if not (len(pred_a) == len(pred_b) == n) or n == 0:
        raise ValueError("paired samples must be non-empty and of equal length")
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, n, size=(B, n))
    # Integer codes, so an INVALID prediction is never mistaken for the negative class.
    labels = (positive, *[lab for lab in LABELS if lab != positive])
    t, a, b = _codes(y_true, labels), _codes(pred_a, labels), _codes(pred_b, labels)
    if np.any(t == len(labels)):
        raise ValueError(f"gold labels must be in {LABELS}")
    ta, aa, bb = t[idx], a[idx], b[idx]
    classes = tuple(range(len(labels)))
    d_acc = np.mean(bb == ta, axis=1) - np.mean(aa == ta, axis=1)
    d_f1 = _macro_f1_rows(ta, bb, classes) - _macro_f1_rows(ta, aa, classes)

    def summary(point: float, dist: np.ndarray) -> dict[str, float]:
        lo, hi = np.percentile(dist, [2.5, 97.5])
        return {"diff": float(point), "ci95_lo": float(lo), "ci95_hi": float(hi)}

    out = {
        "B": B, "seed": seed, "n": n, "direction": "B - A",
        "accuracy": summary(accuracy(y_true, pred_b) - accuracy(y_true, pred_a), d_acc),
        "macro_f1": summary(macro_f1(y_true, pred_b) - macro_f1(y_true, pred_a), d_f1),
    }
    if latency_a is not None and latency_b is not None:
        lat = _latency_diffs(latency_a, latency_b, idx)
        out["latency_p50_ms"], out["latency_p95_ms"] = lat["p50"], lat["p95"]
    return out


def _latency_diffs(latency_a: Sequence[float], latency_b: Sequence[float], idx: np.ndarray) -> dict[str, Any]:
    la, lb = np.asarray(latency_a, dtype=float), np.asarray(latency_b, dtype=float)
    n = idx.shape[1]
    if la.shape != (n,) or lb.shape != (n,):
        raise ValueError("latency arrays must match the items")
    out = {}
    stats = {"mean": lambda x, axis=None: np.mean(x, axis=axis),
             "p50": lambda x, axis=None: np.percentile(x, 50, axis=axis),
             "p95": lambda x, axis=None: np.percentile(x, 95, axis=axis)}
    for name, f in stats.items():
        dist = f(lb[idx], axis=1) - f(la[idx], axis=1)
        lo, hi = np.percentile(dist, [2.5, 97.5])
        out[name] = {"diff": float(f(lb) - f(la)), "ci95_lo": float(lo), "ci95_hi": float(hi)}
    return out


def paired_latency_bootstrap(latency_a: Sequence[float], latency_b: Sequence[float], *, B: int = BOOTSTRAP_B,
                             seed: int = 42) -> dict[str, Any]:
    """Percentile 95% CIs of (B - A) for mean, p50 and p95 of paired per-item latencies."""
    n = len(latency_a)
    if n == 0 or len(latency_b) != n:
        raise ValueError("paired samples must be non-empty and of equal length")
    idx = np.random.default_rng(seed).integers(0, n, size=(B, n))
    return {"B": B, "seed": seed, "n": n, "direction": "B - A", **_latency_diffs(latency_a, latency_b, idx)}


def holm(pvalues: Sequence[float | None]) -> list[float | None]:
    return holm_adjust(list(pvalues))


def _check(y_true: Sequence[Any], y_pred: Sequence[Any]) -> None:
    if len(y_true) != len(y_pred):
        raise ValueError(f"y_true and y_pred differ in length ({len(y_true)} vs {len(y_pred)})")
