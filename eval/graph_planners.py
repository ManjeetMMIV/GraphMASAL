"""
Five planner arms for the MSMS-CPO scaling benchmark: one interface, one cost function.

| arm              | what runs                                                                  |
|------------------|----------------------------------------------------------------------------|
| ``msms_cpo``     | ``src.pathing.msms.MSMSOptimizer(..., difficulty=delta).greedy_set_cover()``  |
| ``msms_cpo_v1``  | ``baseline_v1.api.plan_msms`` (frozen v1; optimizes its own v1 cost)        |
| ``bfs_baseline`` | one multi-source BFS: fewest-hop path to each target, ties broken by id (cost-agnostic) |
| ``indep_dijkstra`` | per target, multi-source Dijkstra under ``cognitive_cost_table``; union, no set cover |
| ``topo_greedy``  | every non-mastered prerequisite of every target (AND closure), Kahn order, cheapest ready first |

Every arm is *evaluated* under the same Eq. 1 table (``src.pathing.msms.cognitive_cost_table``).
Each arm's timed region covers its own cost-table build and the topological merge of its
paths into one study sequence, so the arms are timed on equal terms.

``bfs_baseline`` is a standard O(V + E) multi-source BFS, not the legacy
``baseline_v1.api.plan_bfs`` (one ``nx.shortest_path`` per source and target, whose ties follow
adjacency order). The paper's PathSim table used the legacy one, and ``tests/eval_pathsim_multi.py``
still does. Both return a fewest-hop path to each target; they can differ only between equal-hop paths.

Not every arm optimizes the Eq. 1 table: ``msms_cpo_v1`` optimizes the v1 cost, ``bfs_baseline``
counts hops, and ``topo_greedy`` plans under the stricter AND-closure rule (all prerequisites).
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Hashable, Sequence

import networkx as nx

from eval.dag_generator import ScalingInstance, kahn_order
from src.pathing.msms import MSMSOptimizer, cognitive_cost_table

ARMS: tuple[str, ...] = ("msms_cpo", "msms_cpo_v1", "bfs_baseline", "indep_dijkstra", "topo_greedy")
PRIMARY_ARM = "msms_cpo"
REFERENCE_ARM = "bfs_baseline"


@dataclass
class PlannerOutput:
    arm: str
    paths: list[list[str]]          # emitted paths (topo_greedy emits none: its output is a sequence)
    sequence: list[str]             # study order: the plan's non-mastered concepts, prerequisites first
    runtime_ms: float
    info: dict[str, Any] = field(default_factory=dict)


def merge_topological(paths: Sequence[Sequence[Hashable]], graph: nx.DiGraph, mastered: set) -> list[Hashable]:
    """Non-mastered nodes of ``paths`` in Kahn order on their induced subgraph; ties go to the
    node that appears first in ``paths``. Nodes that are not in ``graph`` are dropped here and
    caught by the integrity check."""
    first_seen: dict[Hashable, int] = {}
    for path in paths:
        for v in path:
            if v not in mastered and v not in first_seen and v in graph:
                first_seen[v] = len(first_seen)
    return kahn_order(graph.subgraph(first_seen), priority=first_seen.__getitem__)


# --------------------------------------------------------------------------- #
# Arms. Each returns (paths, sequence or None, info); sequence None => merge the paths.
# --------------------------------------------------------------------------- #

def _msms_cpo(inst: ScalingInstance):
    opt = MSMSOptimizer(inst.graph, inst.sources, inst.targets, inst.mastery, difficulty=inst.difficulty)
    paths = opt.greedy_set_cover()
    plan = opt.plan()
    return paths, None, {"n_candidates": plan.n_candidates, "n_selected": len(plan.paths),
                         "independent_sinks": plan.independent_sinks, "uncovered_sinks": plan.uncovered_sinks}


def _msms_cpo_v1(inst: ScalingInstance):
    from baseline_v1.api import plan_msms

    return plan_msms(inst.graph, inst.sources, inst.targets, inst.mastery), None, {}


def multi_source_bfs_paths(graph: nx.DiGraph, sources: Sequence[Hashable],
                           targets: Sequence[Hashable]) -> tuple[list[list[Hashable]], list[Hashable]]:
    """A fewest-hop path to each target from its nearest source, from one BFS over all sources.

    Ties never depend on adjacency order: sources enter the queue in sorted order, each node's
    successors are expanded in sorted order, and a node keeps the first parent that reaches it.
    Returns (paths in target order, unreachable targets). A target that is a source gets ``[w]``.
    """
    start = sorted((s for s in set(sources) if s in graph), key=str)
    parent: dict[Hashable, Hashable | None] = {s: None for s in start}
    queue = deque(start)
    while queue:
        u = queue.popleft()
        for v in sorted(graph.successors(u), key=str):
            if v not in parent:
                parent[v] = u
                queue.append(v)
    paths, unreachable = [], []
    for w in targets:
        if w not in parent:
            unreachable.append(w)
            continue
        path = [w]
        while parent[path[-1]] is not None:
            path.append(parent[path[-1]])
        paths.append(path[::-1])
    return paths, unreachable


def _bfs_baseline(inst: ScalingInstance):
    paths, unreachable = multi_source_bfs_paths(inst.graph, inst.sources, inst.targets)
    return paths, None, {"unreachable": unreachable}


def _indep_dijkstra(inst: ScalingInstance):
    costs = cognitive_cost_table(inst.graph, inst.mastery, inst.sources, inst.difficulty)
    sources = sorted(inst.sources)
    paths, unreachable = [], []
    for w in inst.targets:
        try:
            _, path = nx.multi_source_dijkstra(inst.graph, sources, target=w, weight=lambda u, v, d: costs[v])
        except nx.NetworkXNoPath:
            unreachable.append(w)
            continue
        paths.append(path)
    return paths, None, {"unreachable": unreachable}


def _topo_greedy(inst: ScalingInstance):
    costs = cognitive_cost_table(inst.graph, inst.mastery, inst.sources, inst.difficulty)
    mastered = set(inst.sources)
    closure = set(inst.targets) - mastered
    stack = sorted(closure)
    while stack:                                  # every non-mastered prerequisite, transitively
        v = stack.pop()
        for u in inst.graph.predecessors(v):
            if u not in mastered and u not in closure:
                closure.add(u)
                stack.append(u)
    sequence = kahn_order(inst.graph.subgraph(closure), priority=lambda v: (costs[v], str(v)))
    return [], sequence, {"closure_size": len(closure)}


PLANNERS: dict[str, Callable[[ScalingInstance], tuple]] = {
    "msms_cpo": _msms_cpo,
    "msms_cpo_v1": _msms_cpo_v1,
    "bfs_baseline": _bfs_baseline,
    "indep_dijkstra": _indep_dijkstra,
    "topo_greedy": _topo_greedy,
}
assert tuple(PLANNERS) == ARMS


def run_arm(arm: str, inst: ScalingInstance) -> PlannerOutput:
    """Run one arm on one instance; ``runtime_ms`` covers planning plus the merge."""
    fn = PLANNERS[arm]
    t0 = time.perf_counter_ns()
    paths, sequence, info = fn(inst)
    paths = [list(p) for p in paths]
    if sequence is None:
        sequence = merge_topological(paths, inst.graph, set(inst.sources))
    runtime_ms = (time.perf_counter_ns() - t0) / 1e6
    return PlannerOutput(arm=arm, paths=paths, sequence=list(sequence), runtime_ms=runtime_ms, info=info)


class WarmUpError(RuntimeError):
    def __init__(self, arm: str, exc: BaseException):
        self.arm = arm
        super().__init__(f"warm-up of {arm} failed: {type(exc).__name__}: {exc}")


def warm_up(arms: Sequence[str] = ARMS, base_seed: int = 0) -> None:
    """Run every arm once on a small instance so imports and caches are not timed."""
    from eval.dag_generator import generate_instance

    inst = generate_instance(20, "dense", 3, trial=0, base_seed=base_seed + 10_000)
    for arm in arms:
        try:
            run_arm(arm, inst)
        except Exception as exc:  # noqa: BLE001 - re-raised with the arm name
            raise WarmUpError(arm, exc) from exc
