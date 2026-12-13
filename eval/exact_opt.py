"""
Exact optimum for the MSMS-CPO objective (path semantics), as a reference for small graphs.

Problem: choose a set X of non-mastered concepts minimizing ``sum_{v in X} c(v)`` such that
every target is reachable from a mastered concept inside the subgraph induced by S u X.
This is a node-weighted, multi-root directed Steiner problem.

MILP (multi-commodity flow), solved with ``scipy.optimize.milp`` (HiGHS):

- binary ``x_v`` for each relevant non-mastered node, with cost c(v);
- a super-root r with free arcs r -> s for every mastered s;
- for each target k, a continuous flow ``f^k`` of one unit from r to k, conserved elsewhere;
- linking: ``f^k_(u,v) <= x_v`` whenever v is not mastered.

Only nodes that lie on some S -> target path are modelled (descendants of S that are
ancestors of a target); no other node can be in an optimal plan. The MIP gap is set to
0, so ``status == "optimal"`` means proven optimal. A time-limit hit or any other status
gives ``cost = None``, never an estimate.
"""
from __future__ import annotations

import time
from typing import Any, Hashable, Mapping, Sequence

import networkx as nx
import numpy as np


def solve_exact(graph: nx.DiGraph, mastered: Sequence[Hashable], targets: Sequence[Hashable],
                costs: Mapping[Hashable, float], time_limit_s: float = 60.0) -> dict[str, Any]:
    from scipy.optimize import Bounds, LinearConstraint, milp
    from scipy.sparse import coo_matrix

    t0 = time.perf_counter_ns()
    S = set(mastered)
    targets = sorted(set(targets) - S, key=str)
    if not targets:
        return {"status": "optimal", "cost": 0.0, "nodes": [], "runtime_ms": 0.0, "n_vars": 0}

    reach = set(S)
    for s in S:
        reach |= nx.descendants(graph, s)
    unreachable = [w for w in targets if w not in reach]
    if unreachable:
        return {"status": "infeasible", "cost": None, "nodes": None, "unreachable": [str(w) for w in unreachable],
                "runtime_ms": (time.perf_counter_ns() - t0) / 1e6, "n_vars": 0}
    up = set(targets)
    for w in targets:
        up |= nx.ancestors(graph, w)
    relevant = sorted(reach & up, key=str)
    rel = set(relevant)

    xs = [v for v in relevant if v not in S]
    x_index = {v: i for i, v in enumerate(xs)}
    ROOT = object()
    arcs = [(ROOT, s) for s in relevant if s in S]
    arcs += [(u, v) for u in relevant for v in graph.successors(u) if v in rel and v not in S]
    n_x, n_a, n_k = len(xs), len(arcs), len(targets)
    n_vars = n_x + n_k * n_a

    def f_index(k: int, a: int) -> int:
        return n_x + k * n_a + a

    node_ids = {v: i for i, v in enumerate(relevant)}
    node_ids[ROOT] = len(relevant)
    rows, cols, vals, lb, ub = [], [], [], [], []
    r = 0
    for k, w in enumerate(targets):                    # conservation: out - in = b(node)
        for node, nid in node_ids.items():
            rhs = 1.0 if node is ROOT else (-1.0 if node == w else 0.0)
            lb.append(rhs)
            ub.append(rhs)
        for a, (u, v) in enumerate(arcs):
            rows += [r + node_ids[u], r + node_ids[v]]
            cols += [f_index(k, a)] * 2
            vals += [1.0, -1.0]
        r += len(node_ids)
    for k in range(n_k):                               # linking: f^k_(u,v) - x_v <= 0
        for a, (u, v) in enumerate(arcs):
            if v in x_index:
                rows += [r, r]
                cols += [f_index(k, a), x_index[v]]
                vals += [1.0, -1.0]
                lb.append(-np.inf)
                ub.append(0.0)
                r += 1

    A = coo_matrix((vals, (rows, cols)), shape=(r, n_vars)).tocsr()
    c = np.zeros(n_vars)
    for v, i in x_index.items():
        c[i] = float(costs[v])
    integrality = np.zeros(n_vars)
    integrality[:n_x] = 1
    res = milp(c, integrality=integrality, bounds=Bounds(0.0, 1.0),
               constraints=LinearConstraint(A, np.array(lb), np.array(ub)),
               options={"time_limit": float(time_limit_s), "mip_rel_gap": 0.0, "disp": False})
    runtime_ms = (time.perf_counter_ns() - t0) / 1e6
    out: dict[str, Any] = {"status": {0: "optimal", 1: "limit_reached", 2: "infeasible", 3: "unbounded"}.get(res.status, f"status_{res.status}"),
                           "cost": None, "nodes": None, "runtime_ms": runtime_ms, "n_vars": n_vars,
                           "message": res.message}
    if res.status != 0 or res.x is None:
        return out

    chosen = sorted((v for v, i in x_index.items() if res.x[i] > 0.5), key=str)
    # Independent check of the solver's answer: feasible and its cost recomputed from c(v).
    sub = graph.subgraph(set(chosen) | S)
    seen = set(S)
    for s in S:
        seen |= nx.descendants(sub, s)
    if any(w not in seen for w in targets):
        out["status"] = "solver_solution_infeasible"
        return out
    out["cost"] = float(sum(costs[v] for v in chosen))
    out["solver_objective"] = float(res.fun)
    out["nodes"] = [str(v) for v in chosen]
    return out
