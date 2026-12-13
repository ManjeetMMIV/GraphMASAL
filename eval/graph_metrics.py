"""
Plan metrics, prerequisite-integrity checks and statistics for the MSMS-CPO scaling benchmark.

Integrity (path-order semantics; asserted, any violation fails the run):

- **I1 order:** every prerequisite edge between two studied concepts points forward in the sequence.
- **I2 grounding:** every studied concept has a prerequisite that is mastered or studied
  earlier, or has no prerequisites at all.
- **I3 coverage:** every target is studied.
- **I4 paths:** every emitted path follows real prerequisite edges, starts at a mastered
  concept (or is a lone root target), ends at a target, and has every studied node in the sequence.
  The sequence itself must hold only graph nodes, no mastered concept, no repeats.

``closure_rate`` (AND semantics: *all* prerequisites mastered or studied earlier) is reported
but not asserted. Path planners are not expected to reach 100% on it.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Hashable, Iterable, Mapping, Sequence

import networkx as nx

TIE_TOLERANCE = 1e-9


class PrerequisiteIntegrityError(AssertionError):
    """A planner's output broke a prerequisite rule."""


class OracleBoundError(AssertionError):
    """A planner's cost fell below the proven optimum (a bug in the planner, metric or oracle)."""


# --------------------------------------------------------------------------- #
# Plan metrics
# --------------------------------------------------------------------------- #

def plan_cost(sequence: Iterable[Hashable], costs: Mapping[Hashable, float]) -> float:
    """Total cognitive cost: sum of c(v) over the studied concepts, in sequence order."""
    return float(sum(costs[v] for v in sequence))


def redundant_visits(paths: Sequence[Sequence[Hashable]], mastered: set) -> int:
    """Concept visits repeated across the emitted paths: sum_P |V(P)\\S| - |union_P V(P)\\S|."""
    per_path = [set(p) - mastered for p in paths]
    return sum(len(s) for s in per_path) - len(set().union(*per_path)) if per_path else 0


def closure_rate(sequence: Sequence[Hashable], graph: nx.DiGraph, mastered: set) -> float:
    """Share of studied concepts whose *every* prerequisite is mastered or studied earlier."""
    if not sequence:
        return 1.0
    pos = {v: i for i, v in enumerate(sequence)}
    ok = sum(all(u in mastered or (u in pos and pos[u] < pos[v]) for u in graph.predecessors(v))
             for v in sequence)
    return ok / len(sequence)


def check_integrity(graph: nx.DiGraph, mastered: set, targets: Sequence[Hashable],
                    paths: Sequence[Sequence[Hashable]], sequence: Sequence[Hashable]) -> dict[str, Any]:
    """Run I1-I4. Returns ``ok``, ``pct`` (share of individual checks passed, x100), per-rule
    check and violation counts, and up to 5 example violations per rule."""
    violations: dict[str, list] = {"sequence": [], "order": [], "grounding": [], "coverage": [], "paths": []}
    checks = dict.fromkeys(violations, 0)

    pos: dict[Hashable, int] = {}
    for i, v in enumerate(sequence):
        checks["sequence"] += 1
        if v not in graph:
            violations["sequence"].append(("not_in_graph", v))
        elif v in mastered:
            violations["sequence"].append(("mastered_node_studied", v))
        elif v in pos:
            violations["sequence"].append(("repeated", v))
        else:
            pos[v] = i

    for v, i in pos.items():
        preds = list(graph.predecessors(v))
        for u in preds:                                          # I1
            if u in pos:
                checks["order"] += 1
                if pos[u] > i:
                    violations["order"].append((u, v))
        checks["grounding"] += 1                                 # I2
        if preds and not any(u in mastered or (u in pos and pos[u] < i) for u in preds):
            violations["grounding"].append(v)

    for w in targets:                                            # I3
        checks["coverage"] += 1
        if w not in pos:
            violations["coverage"].append(w)

    target_set = set(targets)
    for k, path in enumerate(paths):                             # I4
        checks["paths"] += 1
        if not path:
            violations["paths"].append((k, "empty_path"))
            continue
        start, end = path[0], path[-1]
        lone_root_target = len(path) == 1 and start in target_set and start in graph and graph.in_degree(start) == 0
        if start not in mastered and not lone_root_target:
            violations["paths"].append((k, "start_not_mastered", start))
        if end not in target_set:
            violations["paths"].append((k, "end_not_target", end))
        for a, b in zip(path, path[1:]):
            checks["paths"] += 1
            if not graph.has_edge(a, b):
                violations["paths"].append((k, "not_a_prerequisite_edge", a, b))
        for v in path:
            if v not in mastered and v not in pos:
                violations["paths"].append((k, "studied_node_missing_from_sequence", v))

    n_checks = sum(checks.values())
    n_bad = sum(len(v) for v in violations.values())
    return {
        "ok": n_bad == 0,
        "pct": 100.0 * (1.0 - n_bad / n_checks) if n_checks else 100.0,
        "checks": checks,
        "violations": {k: len(v) for k, v in violations.items()},
        "examples": {k: [list(map(str, e)) if isinstance(e, tuple) else str(e) for e in v[:5]]
                     for k, v in violations.items() if v},
    }


# --------------------------------------------------------------------------- #
# Statistics
# --------------------------------------------------------------------------- #

def mean_ci(values: Sequence[float | None], confidence: float = 0.95) -> dict[str, Any]:
    """Mean with a Student-t confidence interval. One value gives a null interval.

    ``None`` means "not applicable" (e.g. no oracle above --exact-max-v) and is skipped. NaN or
    infinity is a measurement failure and raises ``ValueError`` rather than being dropped.
    """
    from scipy import stats

    xs = [float(x) for x in values if x is not None]
    non_finite = [x for x in xs if not math.isfinite(x)]
    if non_finite:
        raise ValueError(f"mean_ci got {len(non_finite)} non-finite value(s), e.g. {non_finite[:3]}; "
                         f"refusing to drop them silently")
    n = len(xs)
    if n == 0:
        return {"n": 0, "mean": None, "std": None, "ci_lo": None, "ci_hi": None, "half_width": None}
    mean = sum(xs) / n
    if n == 1:
        return {"n": 1, "mean": mean, "std": None, "ci_lo": None, "ci_hi": None, "half_width": None}
    std = math.sqrt(sum((x - mean) ** 2 for x in xs) / (n - 1))
    hw = float(stats.t.ppf((1 + confidence) / 2, n - 1)) * std / math.sqrt(n)
    return {"n": n, "mean": mean, "std": std, "ci_lo": mean - hw, "ci_hi": mean + hw, "half_width": hw}


def holm_adjust(pvalues: Sequence[float | None]) -> list[float | None]:
    """Holm-Bonferroni step-down adjustment; ``None`` entries are skipped and stay ``None``."""
    idx = sorted((i for i, p in enumerate(pvalues) if p is not None), key=lambda i: pvalues[i])
    m = len(idx)
    adjusted: list[float | None] = [None] * len(pvalues)
    running = 0.0
    for rank, i in enumerate(idx):
        running = max(running, min(1.0, (m - rank) * pvalues[i]))
        adjusted[i] = running
    return adjusted


def paired_compare(primary: Sequence[float], other: Sequence[float], tol: float = TIE_TOLERANCE) -> dict[str, Any]:
    """Paired comparison of per-trial costs (lower is better) for ``primary`` vs ``other``.

    wins/ties/losses count trials where primary is cheaper / within ``tol`` / costlier.
    ``pct_saving`` is 100 * (other - primary) / other per trial. ``wilcoxon_p`` is the two-sided
    signed-rank p-value over the non-tied pairs (``None`` when every pair is tied).
    A non-positive or non-finite ``other`` cost makes its percentage undefined and raises ``ValueError``.
    """
    from scipy import stats

    if len(primary) != len(other):
        raise ValueError("paired samples must have equal length")
    bad = [b for b in other if not (math.isfinite(b) and b > 0)]
    if bad:
        raise ValueError(f"pct_saving is undefined for {len(bad)} reference cost(s) <= 0 or non-finite, "
                         f"e.g. {bad[:3]}")
    diffs = [a - b for a, b in zip(primary, other)]
    wins = sum(d < -tol for d in diffs)
    losses = sum(d > tol for d in diffs)
    ties = len(diffs) - wins - losses
    nonzero = [d for d in diffs if abs(d) > tol]
    p = None
    if nonzero:
        p = float(stats.wilcoxon(nonzero, zero_method="wilcox", alternative="two-sided").pvalue)
    savings = [100.0 * (b - a) / b for a, b in zip(primary, other)]
    return {"n": len(diffs), "wins": wins, "ties": ties, "losses": losses,
            "mean_diff": sum(diffs) / len(diffs) if diffs else None,
            "pct_saving": mean_ci(savings), "wilcoxon_p": p}


def group_rows(rows: Iterable[Mapping[str, Any]], keys: Sequence[str]) -> dict[tuple, list[Mapping[str, Any]]]:
    out: dict[tuple, list] = defaultdict(list)
    for r in rows:
        out[tuple(r[k] for k in keys)].append(r)
    return dict(out)
