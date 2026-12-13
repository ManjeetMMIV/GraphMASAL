"""
MSMS-CPO v2: Multi-Source Multi-Sink Cognitive Path Optimization, as published
(paper Section III-D: Eq. 1 cost, Algorithm 1 partition + candidates + greedy).

v1 (frozen in ``baseline_v1/pathing/msms.py``) differs from the paper in three ways that
v2 fixes:

1. **Greedy rule.** v1 takes the path covering the most uncovered sinks and breaks ties
   by its *full* path cost. v2 uses Algorithm 1 line 11 (Chvatal): the candidate that
   minimizes *marginal* cost (concepts not already in the plan) per newly covered sink.
2. **Fanout term.** v1 rewards out-degree (``1 - outdeg/|V|``). Eq. 1 penalizes it:
   ``phi(v) = outdeg(v) / max_x outdeg(x)``.
3. **Sink partition.** v1 has none. v2 splits sinks into independent ones (no
   prerequisites, or every direct prerequisite mastered: studied standalone) and
   dependent ones (need a path from a mastered concept).

Two choices the paper leaves open:

- A mastered concept (``v in sources``) costs 0: the student does not study it again.
  Paths through mastered concepts are free, and plan cost counts only studied concepts.
- ``difficulty`` (delta in Eq. 1) can be injected per node. Without it, v1's
  approximation is used (ancestor count / (|V| - 1)), since Concept nodes in Neo4j
  carry no difficulty field.

The constructor signature and ``greedy_set_cover() -> list[list[node]]`` are unchanged,
so production callers (``roadmap.py``, ``graph_controller.py``) keep working.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Hashable, Iterable, Mapping, Sequence

import networkx as nx

DEFAULT_LAMBDAS: tuple[float, float, float] = (0.5, 0.3, 0.2)  # paper: lambda1, lambda2, lambda3
COST_FLOOR = 1e-3        # cost of a non-mastered concept is kept strictly positive (as in v1)

Node = Hashable


def _node_key(v: Node) -> str:
    return str(v)


def ancestor_difficulty(graph: nx.DiGraph) -> dict[Node, float]:
    """v1's difficulty approximation: |ancestors(v)| / (|V| - 1), or 0.5 on a 1-node graph."""
    max_possible = graph.number_of_nodes() - 1
    if max_possible <= 0:
        return {v: 0.5 for v in graph}
    return {v: len(nx.ancestors(graph, v)) / max_possible for v in graph}


def fanout_penalty(graph: nx.DiGraph) -> dict[Node, float]:
    """phi(v) = outdeg(v) / max_x outdeg(x) (Eq. 1); all zeros when no node has out-edges."""
    max_out = max((d for _, d in graph.out_degree()), default=0)
    if max_out <= 0:
        return {v: 0.0 for v in graph}
    return {v: graph.out_degree(v) / max_out for v in graph}


def cognitive_cost_table(graph: nx.DiGraph, mastery: Mapping[Node, float], sources: Iterable[Node],
                         difficulty: Mapping[Node, float] | None = None,
                         lam: Sequence[float] = DEFAULT_LAMBDAS) -> dict[Node, float]:
    """c(v) for every node (Eq. 1): ``lam1*(1 - mu(v)) + lam2*delta(v) + lam3*phi(v)``.

    Mastered concepts (``sources``) cost 0; every other concept costs at least ``COST_FLOOR``.
    A missing mastery entry means mu = 0. An injected ``difficulty`` must cover every node.
    """
    lam1, lam2, lam3 = (float(x) for x in lam)
    mastered = set(sources)
    if difficulty is None:
        delta = ancestor_difficulty(graph)
    else:
        missing = [v for v in graph if v not in difficulty]
        if missing:
            raise ValueError(f"difficulty is missing {len(missing)} node(s), e.g. {missing[:3]}")
        delta = {v: float(difficulty[v]) for v in graph}
    phi = fanout_penalty(graph)
    costs: dict[Node, float] = {}
    for v in graph:
        if v in mastered:
            costs[v] = 0.0
            continue
        mu = float(mastery.get(v, 0.0))
        costs[v] = max(lam1 * (1.0 - mu) + lam2 * delta[v] + lam3 * phi[v], COST_FLOOR)
    return costs


@dataclass
class MSMSPlan:
    """Algorithm 1 output: Pi_opt = (P*, W_ind), plus bookkeeping."""

    paths: list[list[Node]]                      # P*: selected dependent-sink paths, in selection order
    standalone_paths: list[list[Node]]           # one per independent sink: [s, w] or [w]
    independent_sinks: list[Node]                # W_ind
    dependent_sinks: list[Node]                  # W_dep
    uncovered_sinks: list[Node]                  # dependent sinks unreachable from S (or not in the graph)
    mastered_sinks: list[Node]                   # sinks that are already sources: nothing to study
    n_candidates: int = 0                        # |C| after de-duplication
    selection_trace: list[dict[str, Any]] = field(default_factory=list)

    @property
    def all_paths(self) -> list[list[Node]]:
        return [list(p) for p in self.paths] + [list(p) for p in self.standalone_paths]


@dataclass(frozen=True)
class _Candidate:
    path: tuple[Node, ...]
    studied_seq: tuple[Node, ...]   # non-mastered nodes on the path, in path order
    studied: frozenset              # the same nodes, as a set
    covers: frozenset           # dependent sinks on the path
    order_key: tuple[str, ...]


class MSMSOptimizer:
    def __init__(self,
                 graph: nx.DiGraph,
                 sources: Sequence[Node],
                 sinks: Sequence[Node],
                 mastery: Mapping[Node, float],
                 lam1: float = DEFAULT_LAMBDAS[0],
                 lam2: float = DEFAULT_LAMBDAS[1],
                 lam3: float = DEFAULT_LAMBDAS[2],
                 difficulty: Mapping[Node, float] | None = None):
        """MSMS-CPO on ``graph`` from mastered ``sources`` to weak ``sinks``.

        ``lam1, lam2, lam3`` weight novelty, difficulty and fanout (Eq. 1). ``difficulty``
        optionally gives delta(v) per node; otherwise v1's ancestor-count approximation is used.
        """
        self.G = graph
        self.sources = {s for s in sources if s in graph}
        self.requested_sinks = list(dict.fromkeys(sinks))
        self.sinks = set(self.requested_sinks)
        self.mastery = dict(mastery)
        self.lam1, self.lam2, self.lam3 = lam1, lam2, lam3
        self.costs = cognitive_cost_table(graph, self.mastery, self.sources, difficulty, (lam1, lam2, lam3))
        self._plan: MSMSPlan | None = None

    # -- cost ------------------------------------------------------------ #
    def node_cost(self, v: Node) -> float:
        """c(v) under Eq. 1 (0 for mastered concepts)."""
        return self.costs[v]

    def _cost_function(self, u: Node, v: Node, edge_data: dict) -> float:
        """Edge weight for Dijkstra: entering ``v`` costs c(v)."""
        return self.costs[v]

    # -- Algorithm 1 ------------------------------------------------------ #
    def partition_sinks(self) -> tuple[list[Node], list[Node], list[Node], list[Node]]:
        """(W_ind, W_dep, mastered sinks, sinks missing from the graph), each sorted by id."""
        ind, dep, mastered, missing = [], [], [], []
        for w in sorted(self.sinks, key=_node_key):
            if w not in self.G:
                missing.append(w)
            elif w in self.sources:
                mastered.append(w)
            else:
                preds = list(self.G.predecessors(w))
                (ind if all(p in self.sources for p in preds) else dep).append(w)
        return ind, dep, mastered, missing

    def _standalone_path(self, w: Node) -> list[Node]:
        preds = sorted(self.G.predecessors(w), key=_node_key)
        return [preds[0], w] if preds else [w]

    def candidate_paths(self, dependent_sinks: Sequence[Node]) -> list[_Candidate]:
        """C = {cheapest P_{s->w} : s in S, w in W_dep} (Algorithm 1 lines 3-7).

        One Dijkstra per dependent sink on the reversed graph gives the cheapest path from
        every source at once: the same family as one Dijkstra per source, with |W_dep|
        searches instead of |S|. On the reversed graph, edge a->b is original b->a, whose
        head is a, so it costs c(a). Candidates studying the same concepts in the same
        order are de-duplicated (keeping the shortest path, then the smallest ids).
        """
        dep = set(dependent_sinks)
        reverse = self.G.reverse(copy=False)
        costs = self.costs

        def weight(a, b, data):
            return costs[a]

        best: dict[tuple, _Candidate] = {}
        sources = sorted(self.sources, key=_node_key)
        for w in dependent_sinks:
            _, rpaths = nx.single_source_dijkstra(reverse, w, weight=weight)
            for s in sources:
                if s not in rpaths:
                    continue
                path = tuple(reversed(rpaths[s]))
                studied_seq = tuple(v for v in path if v not in self.sources)
                cand = _Candidate(path=path, studied_seq=studied_seq, studied=frozenset(studied_seq),
                                  covers=frozenset(v for v in path if v in dep),
                                  order_key=tuple(_node_key(v) for v in path))
                prev = best.get(studied_seq)
                if prev is None or (len(cand.path), cand.order_key) < (len(prev.path), prev.order_key):
                    best[studied_seq] = cand
        return sorted(best.values(), key=lambda c: (len(c.path), c.order_key))

    def plan(self) -> MSMSPlan:
        if self._plan is not None:
            return self._plan
        ind, dep, mastered, missing = self.partition_sinks()
        candidates = self.candidate_paths(dep)
        costs = self.costs

        uncovered = set(dep)
        in_plan: set[Node] = set()
        used: set[int] = set()
        selected: list[list[Node]] = []
        trace: list[dict[str, Any]] = []
        while uncovered:
            best_idx, best_key = None, None
            for idx, cand in enumerate(candidates):
                if idx in used:
                    continue
                newly = cand.covers & uncovered
                if not newly:
                    continue
                # summed in path order, so float ties never depend on the process's hash seed
                marginal = sum(costs[v] for v in cand.studied_seq if v not in in_plan)
                key = (marginal / len(newly), marginal, len(cand.path), cand.order_key)
                if best_key is None or key < best_key:
                    best_idx, best_key = idx, key
            if best_idx is None:          # remaining dependent sinks are unreachable from S
                break
            cand = candidates[best_idx]
            used.add(best_idx)
            selected.append(list(cand.path))
            newly = cand.covers & uncovered
            trace.append({"path": list(cand.path), "newly_covered": sorted(newly, key=_node_key),
                          "marginal_cost": best_key[1], "ratio": best_key[0]})
            in_plan |= cand.studied
            uncovered -= cand.covers

        self._plan = MSMSPlan(
            paths=selected,
            standalone_paths=[self._standalone_path(w) for w in ind],
            independent_sinks=ind,
            dependent_sinks=dep,
            uncovered_sinks=sorted(uncovered, key=_node_key) + missing,
            mastered_sinks=mastered,
            n_candidates=len(candidates),
            selection_trace=trace,
        )
        return self._plan

    def greedy_set_cover(self) -> list[list[Node]]:
        """Production entry point: P* (in selection order), then one standalone path per W_ind sink."""
        return self.plan().all_paths


if __name__ == "__main__":
    import os

    from dotenv import load_dotenv

    from src.graph.db import Neo4jConnection
    from src.graph.student import StudentManager
    from src.pathing.graph_adapter import GraphAdapter
    from src.pathing.state import StateModeler

    load_dotenv()
    uri = os.getenv("NEO4J_URI")
    user = os.getenv("NEO4J_USERNAME")
    pwd = os.getenv("NEO4J_PASSWORD")

    if uri and user and pwd:
        conn = Neo4jConnection(uri, user, pwd)
        G = GraphAdapter(conn).get_networkx_graph()
        manager = StudentManager(conn)
        mastery = manager.get_student_mastery("student_123")
        sources, sinks = StateModeler(manager).get_sources_and_sinks("student_123", list(G.nodes()))
        print(f"\nSources: {sources}. Sinks to cover: {sinks}")
        optimal_paths = MSMSOptimizer(G, sources, sinks, mastery).greedy_set_cover()
        print("\n=== MSMS-CPO v2 Learning Paths ===")
        if not optimal_paths:
            print("No paths could be found connecting the known sources to the unknown sinks.")
        for idx, path in enumerate(optimal_paths, 1):
            print(f"Path {idx}: {' -> '.join(G.nodes[n].get('name', n) for n in path)}")
        conn.close()
