"""Unit tests for MSMS-CPO v2 (src/pathing/msms.py) and the planner arms around it.

Covers Kahn validation, disconnected components, single-sink optimality, shared-prerequisite
overlap (v2 vs independent Dijkstra vs v1), Eq. 1 fidelity, determinism, and 100%
prerequisite integrity on generated DAGs. Offline: pure CPU, no Neo4j or LLM."""
from __future__ import annotations

import os
import subprocess
import sys

import networkx as nx
import pytest

from eval.config import REPO_ROOT
from eval.dag_generator import CycleError, ScalingInstance, assert_dag, generate_instance, iter_grid, kahn_order
from eval.exact_opt import solve_exact
from eval.graph_metrics import check_integrity, plan_cost, redundant_visits
from eval.graph_planners import ARMS, merge_topological, multi_source_bfs_paths, run_arm
from src.pathing.msms import COST_FLOOR, MSMSOptimizer, ancestor_difficulty, cognitive_cost_table

ONLY_DIFFICULTY = dict(lam1=0.0, lam2=1.0, lam3=0.0)       # c(v) = delta(v): costs set by hand


def make_instance(edges, sources, targets, difficulty=None, mastery=None, nodes=()) -> ScalingInstance:
    g = nx.DiGraph()
    g.add_nodes_from(nodes)
    g.add_edges_from(edges)
    difficulty = difficulty or {v: 0.5 for v in g}
    mastery = mastery or {v: (0.9 if v in sources else 0.1) for v in g}
    return ScalingInstance(instance_id="toy", V=g.number_of_nodes(), density="toy", n_sinks=len(targets), trial=0,
                           seed=0, attempts=1, graph=g, layers={v: 0 for v in g}, difficulty=difficulty,
                           mastery=mastery, sources=sorted(sources), targets=sorted(targets),
                           meta={"E": g.number_of_edges(), "mastered_frac": 0.0, "avg_in_degree_nonroot": 0.0})


def union_cost(paths, costs, mastered):
    return sum(costs[v] for v in set().union(*map(set, paths)) - set(mastered)) if paths else 0.0


def indep_union(graph, sources, targets, costs):
    paths = [nx.multi_source_dijkstra(graph, sorted(sources), target=w, weight=lambda u, v, d: costs[v])[1]
             for w in targets]
    return paths, union_cost(paths, costs, sources)


# --------------------------------------------------------------------------- #
# Kahn's algorithm
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("cycle", [[("a", "b"), ("b", "a")], [("a", "b"), ("b", "c"), ("c", "a")], [("a", "a")]])
def test_kahn_rejects_cycles(cycle):
    g = nx.DiGraph([("root", "a"), *cycle])
    with pytest.raises(CycleError) as exc:
        assert_dag(g)
    assert set(exc.value.nodes) >= {"a"}
    assert "root" not in exc.value.nodes                     # released before the cycle


def test_kahn_accepts_dag_and_returns_topological_order():
    g = nx.DiGraph([("a", "b"), ("a", "c"), ("b", "d"), ("c", "d"), ("x", "d")])
    order = kahn_order(g)
    pos = {v: i for i, v in enumerate(order)}
    assert sorted(order) == sorted(g) and all(pos[u] < pos[v] for u, v in g.edges())
    cheap_first = kahn_order(g, priority=lambda v: {"c": 0, "b": 5}.get(v, 1))
    assert cheap_first.index("c") < cheap_first.index("b")   # priority decides among ready nodes


# --------------------------------------------------------------------------- #
# Disconnected components
# --------------------------------------------------------------------------- #

def test_disconnected_components_do_not_crash_and_report_uncovered():
    # Component A reachable from S; component B (r -> b -> w3) has no mastered node; w4 is an isolated root.
    inst = make_instance([("s", "a"), ("a", "w1"), ("r", "b"), ("b", "w3")], {"s"}, {"w1", "w3", "w4"}, nodes=["w4"])
    opt = MSMSOptimizer(inst.graph, inst.sources, inst.targets, inst.mastery, difficulty=inst.difficulty)
    plan = opt.plan()
    assert plan.uncovered_sinks == ["w3"]
    assert plan.independent_sinks == ["w4"] and plan.standalone_paths == [["w4"]]
    assert plan.paths == [["s", "a", "w1"]]
    assert opt.greedy_set_cover() == [["s", "a", "w1"], ["w4"]]

    out = run_arm("msms_cpo", inst)
    integ = check_integrity(inst.graph, set(inst.sources), inst.targets, out.paths, out.sequence)
    assert not integ["ok"] and integ["violations"]["coverage"] == 1 and integ["examples"]["coverage"] == ["w3"]
    assert integ["violations"]["paths"] == 0                 # [w4] is a valid lone root target
    for arm in ("msms_cpo_v1", "bfs_baseline", "indep_dijkstra", "topo_greedy"):
        run_arm(arm, inst)                                   # no arm raises on a disconnected graph


def test_unknown_sources_and_sinks_are_tolerated():
    g = nx.DiGraph([("s", "a"), ("a", "w")])
    plan = MSMSOptimizer(g, ["s", "ghost"], ["w", "missing", "s"], {"s": 1.0}).plan()
    assert plan.paths == [["s", "a", "w"]]
    assert plan.uncovered_sinks == ["missing"] and plan.mastered_sinks == ["s"]


# --------------------------------------------------------------------------- #
# Single sink: v2 = independent Dijkstra = exact optimum
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("V,density,trial", [(20, "sparse", 0), (50, "dense", 1), (100, "dense", 2), (100, "sparse", 3)])
def test_single_sink_msms_equals_indep_dijkstra_equals_opt(V, density, trial):
    inst = generate_instance(V, density, 1, trial, base_seed=7)
    costs = cognitive_cost_table(inst.graph, inst.mastery, inst.sources, inst.difficulty)
    msms = plan_cost(run_arm("msms_cpo", inst).sequence, costs)
    indep = plan_cost(run_arm("indep_dijkstra", inst).sequence, costs)
    opt = solve_exact(inst.graph, inst.sources, inst.targets, costs)
    assert opt["status"] == "optimal"
    assert msms == pytest.approx(indep, abs=1e-12) and msms == pytest.approx(opt["cost"], abs=1e-9)


# --------------------------------------------------------------------------- #
# Multi-sink shared prerequisites
# --------------------------------------------------------------------------- #

SHARED = {
    # From s1, the cheapest path to w2 runs through x, which the path to w1 already studies.
    # Independently, w2 is cheaper from s2 via z, so per-sink Dijkstra pays for x AND z.
    "edges": [("s1", "x"), ("x", "w1"), ("x", "y"), ("y", "w2"), ("s2", "z"), ("z", "w2")],
    "sources": {"s1", "s2"},
    "targets": {"w1", "w2"},
    "difficulty": {"s1": 0.0, "s2": 0.0, "x": 2.0, "y": 1.0, "z": 2.5, "w1": 1.0, "w2": 1.0},
}


def test_shared_prerequisite_is_reused_and_studied_once():
    g = nx.DiGraph(SHARED["edges"])
    opt = MSMSOptimizer(g, SHARED["sources"], SHARED["targets"], {}, difficulty=SHARED["difficulty"], **ONLY_DIFFICULTY)
    paths = opt.greedy_set_cover()
    assert paths == [["s1", "x", "w1"], ["s1", "x", "y", "w2"]]
    v2 = union_cost(paths, opt.costs, SHARED["sources"])
    _, indep = indep_union(g, SHARED["sources"], SHARED["targets"], opt.costs)
    oracle = solve_exact(g, SHARED["sources"], SHARED["targets"], opt.costs)
    assert v2 == pytest.approx(5.0) and indep == pytest.approx(6.5)
    assert oracle["status"] == "optimal" and oracle["cost"] == pytest.approx(5.0)
    # x sits on both selected paths but is studied once; that repeat is the one redundant visit.
    seq = merge_topological(paths, g, SHARED["sources"])
    assert seq.count("x") == 1 and seq == ["x", "w1", "y", "w2"]
    assert redundant_visits(paths, SHARED["sources"]) == 1
    # The greedy trace follows Algorithm 1 line 11: w1 first (ratio 3), then the x-sharing path (marginal 2).
    trace = opt.plan().selection_trace
    assert [round(t["marginal_cost"], 9) for t in trace] == [3.0, 2.0]


def test_paper_figure_shape_two_sinks_one_hub():
    # Paper Fig. 2: s1 -> v1 -> v3, s2 -> v2 -> v3, v3 -> {w1, w2}; the hub v3 is studied once.
    edges = [("s1", "v1"), ("s2", "v2"), ("v1", "v3"), ("v2", "v3"), ("v3", "w1"), ("v3", "w2")]
    diff = {"s1": 0, "s2": 0, "v1": 1.2, "v2": 2.1, "v3": 0.8, "w1": 1.1, "w2": 1.4}
    g = nx.DiGraph(edges)
    opt = MSMSOptimizer(g, ["s1", "s2"], ["w1", "w2"], {}, difficulty=diff, **ONLY_DIFFICULTY)
    seq = merge_topological(opt.greedy_set_cover(), g, {"s1", "s2"})
    assert seq == ["v1", "v3", "w1", "w2"]
    assert plan_cost(seq, opt.costs) == pytest.approx(1.2 + 0.8 + 1.1 + 1.4)


def test_v2_ratio_rule_avoids_v1_max_coverage_trap():
    # The only candidate covering both sinks is sA -> e -> w1 -> w2, which drags in the expensive
    # concept e. Cheap single-sink candidates exist: sB -> w1, and sB -> g -> w2. v1 takes the
    # max-coverage path first; v2 minimizes marginal cost per newly covered sink.
    edges = [("sA", "e"), ("e", "w1"), ("w1", "w2"), ("sB", "w1"), ("sB", "g"), ("g", "w2")]
    inst = make_instance(edges, {"sA", "sB"}, {"w1", "w2"},
                         difficulty={"sA": 0.1, "sB": 0.1, "e": 1.0, "w1": 0.3, "w2": 0.05, "g": 0.02})
    costs = cognitive_cost_table(inst.graph, inst.mastery, inst.sources, inst.difficulty)
    v1, v2 = run_arm("msms_cpo_v1", inst), run_arm("msms_cpo", inst)
    assert "e" in v1.sequence and "e" not in v2.sequence
    assert v2.paths == [["sB", "w1"], ["sB", "g", "w2"]]
    v1_cost, v2_cost = plan_cost(v1.sequence, costs), plan_cost(v2.sequence, costs)
    oracle = solve_exact(inst.graph, inst.sources, inst.targets, costs)
    assert oracle["cost"] <= v2_cost < v1_cost
    # The optimum (sB -> w1 -> w2) is not in Algorithm 1's candidate family (the cheapest sB -> w2
    # path runs through g), so v2 is above it: the (1 + ln|W|) bound is relative to that family.
    assert oracle["cost"] < v2_cost


# --------------------------------------------------------------------------- #
# BFS baseline (multi-source, fewest hops, ties by id)
# --------------------------------------------------------------------------- #

def test_bfs_breaks_ties_by_id_not_insertion_order():
    # Two 2-hop routes s -> a -> w and s -> b -> w, and two 1-hop sources for w2: ties go to the smaller id.
    for edges in ([("s", "b"), ("s", "a"), ("b", "w"), ("a", "w"), ("t2", "w2"), ("t1", "w2")],
                  [("t1", "w2"), ("a", "w"), ("s", "a"), ("t2", "w2"), ("b", "w"), ("s", "b")]):
        paths, unreachable = multi_source_bfs_paths(nx.DiGraph(edges), ["t2", "s", "t1"], ["w", "w2"])
        assert paths == [["s", "a", "w"], ["t1", "w2"]] and unreachable == []


def test_bfs_reports_unreachable_targets_and_mastered_target():
    g = nx.DiGraph([("s", "a"), ("r", "w3")])
    paths, unreachable = multi_source_bfs_paths(g, ["s", "ghost"], ["a", "w3", "s"])
    assert paths == [["s", "a"], ["s"]] and unreachable == ["w3"]


@pytest.mark.parametrize("V,density,n_sinks,trial", [(50, "sparse", 6, 0), (100, "dense", 10, 1), (250, "dense", 10, 2)])
def test_bfs_paths_have_fewest_hops_and_ignore_edge_order(V, density, n_sinks, trial):
    import random

    inst = generate_instance(V, density, n_sinks, trial, base_seed=5)
    out = run_arm("bfs_baseline", inst)
    S = set(inst.sources)
    assert len(out.paths) == len(inst.targets)
    for w, path in zip(inst.targets, out.paths):
        hops = min(nx.shortest_path_length(inst.graph, s, w) for s in S if nx.has_path(inst.graph, s, w))
        assert path[0] in S and path[-1] == w and len(path) - 1 == hops
        assert all(inst.graph.has_edge(a, b) for a, b in zip(path, path[1:]))
    shuffled = list(inst.graph.edges())
    random.Random(0).shuffle(shuffled)
    g2 = nx.DiGraph()
    g2.add_nodes_from(reversed(list(inst.graph.nodes())))
    g2.add_edges_from(shuffled)
    assert multi_source_bfs_paths(g2, inst.sources, inst.targets)[0] == out.paths


# --------------------------------------------------------------------------- #
# Eq. 1 fidelity and API
# --------------------------------------------------------------------------- #

def test_cost_table_matches_eq1():
    g = nx.DiGraph([("a", "b"), ("a", "c"), ("b", "c"), ("c", "d")])
    diff = {"a": 0.2, "b": 0.4, "c": 0.6, "d": 0.8}
    mastery = {"b": 0.3, "c": 0.5}
    costs = cognitive_cost_table(g, mastery, ["a"], difficulty=diff, lam=(0.5, 0.3, 0.2))
    phi = {"b": 1 / 2, "c": 1 / 2, "d": 0.0}                    # outdeg / max outdeg (a has 2)
    assert costs["a"] == 0.0                                     # mastered: not studied again
    for v in "bcd":
        assert costs[v] == pytest.approx(0.5 * (1 - mastery.get(v, 0.0)) + 0.3 * diff[v] + 0.2 * phi[v])
    # fanout is a penalty: more out-edges never lowers the cost, all else equal
    pen = cognitive_cost_table(g, {}, [], difficulty={v: 0.0 for v in g}, lam=(0, 0, 1))
    assert pen["a"] > pen["b"] > pen["d"] and pen["d"] == COST_FLOOR


def test_difficulty_fallback_and_validation():
    g = nx.DiGraph([("a", "b"), ("b", "c")])
    assert ancestor_difficulty(g) == {"a": 0.0, "b": 0.5, "c": 1.0}
    fallback = cognitive_cost_table(g, {}, [], lam=(0, 1, 0))
    assert fallback["c"] == pytest.approx(1.0) and fallback["a"] == COST_FLOOR
    with pytest.raises(ValueError, match="missing"):
        cognitive_cost_table(g, {}, [], difficulty={"a": 0.1})


def test_greedy_set_cover_is_backward_compatible_and_order_independent():
    inst = generate_instance(100, "dense", 6, 4, base_seed=3)
    a = MSMSOptimizer(inst.graph, inst.sources, inst.targets, inst.mastery, difficulty=inst.difficulty)
    b = MSMSOptimizer(inst.graph, list(reversed(inst.sources)), list(reversed(inst.targets)), dict(inst.mastery),
                      difficulty=inst.difficulty)
    pa, pb = a.greedy_set_cover(), b.greedy_set_cover()
    assert isinstance(pa, list) and all(isinstance(p, list) and p for p in pa)
    assert pa == pb
    covered = set().union(*map(set, pa))
    assert set(inst.targets) <= covered
    # production default (no difficulty) still runs
    assert MSMSOptimizer(inst.graph, inst.sources, inst.targets, inst.mastery).greedy_set_cover()


def test_independent_sink_gets_standalone_edge_path():
    g = nx.DiGraph([("s", "w"), ("s", "m"), ("m", "w2")])
    plan = MSMSOptimizer(g, ["s"], ["w", "w2"], {"s": 1.0}).plan()
    assert plan.independent_sinks == ["w"] and plan.standalone_paths == [["s", "w"]]
    assert plan.dependent_sinks == ["w2"] and plan.paths == [["s", "m", "w2"]]


def test_v2_and_baselines_do_not_depend_on_python_hash_seed():
    """v2, BFS, independent Dijkstra and topo_greedy give identical output under any hash seed.
    (Frozen v1 iterates sets, so its emitted paths can vary; the bench pins PYTHONHASHSEED for that.)"""
    code = (
        "import hashlib, json\n"
        "from eval.dag_generator import generate_instance, iter_grid\n"
        "from eval.graph_planners import run_arm\n"
        "h = hashlib.sha256()\n"
        "for V, d, n, t in iter_grid((20, 50, 100), ('sparse', 'dense'), (3, 10), 2):\n"
        "    inst = generate_instance(V, d, n, t)\n"
        "    for a in ('msms_cpo', 'bfs_baseline', 'indep_dijkstra', 'topo_greedy'):\n"
        "        o = run_arm(a, inst)\n"
        "        h.update(json.dumps([a, o.paths, o.sequence]).encode())\n"
        "print(h.hexdigest())\n"
    )
    digests = set()
    for seed in ("0", "1", "987"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        res = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True,
                             check=True)
        digests.add(res.stdout.strip().splitlines()[-1])
    assert len(digests) == 1


# --------------------------------------------------------------------------- #
# 100% prerequisite integrity
# --------------------------------------------------------------------------- #

INTEGRITY_GRID = list(iter_grid((20, 50, 100), ("sparse", "dense"), (3, 6, 10), 3))


@pytest.mark.parametrize("V,density,n_sinks,trial", INTEGRITY_GRID)
def test_every_arm_has_full_prerequisite_integrity(V, density, n_sinks, trial):
    inst = generate_instance(V, density, n_sinks, trial, base_seed=123)
    costs = cognitive_cost_table(inst.graph, inst.mastery, inst.sources, inst.difficulty)
    opt = solve_exact(inst.graph, inst.sources, inst.targets, costs)
    assert opt["status"] == "optimal"
    for arm in ARMS:
        out = run_arm(arm, inst)
        integ = check_integrity(inst.graph, set(inst.sources), inst.targets, out.paths, out.sequence)
        assert integ["ok"] and integ["pct"] == 100.0, (arm, integ)
        assert plan_cost(out.sequence, costs) >= opt["cost"] - 1e-6, arm


@pytest.fixture
def chain():
    # s (mastered) -> a -> b -> w, plus s -> c -> w
    return nx.DiGraph([("s", "a"), ("a", "b"), ("b", "w"), ("s", "c"), ("c", "w")]), {"s"}, ["w"]


def test_integrity_passes_valid_plan(chain):
    g, S, W = chain
    assert check_integrity(g, S, W, [["s", "a", "b", "w"]], ["a", "b", "w"])["ok"]


@pytest.mark.parametrize("paths,sequence,rule", [
    ([["s", "a", "b", "w"]], ["b", "a", "w"], "order"),                 # prerequisite after its dependent
    ([["s", "b", "w"]], ["b", "w"], "paths"),                           # s -> b is not an edge
    ([], ["b", "w"], "grounding"),                                      # b's only prerequisite a is unmet
    ([["s", "a"]], ["a"], "coverage"),                                  # target never studied
    ([["s", "a", "b", "w"]], ["s", "a", "b", "w"], "sequence"),         # mastered concept re-studied
    ([["s", "a", "b", "w"]], ["a", "w"], "paths"),                      # b dropped from the sequence
    ([["a", "b", "w"]], ["a", "b", "w"], "paths"),                      # path does not start at a mastered node
])
def test_integrity_checker_catches_violations(chain, paths, sequence, rule):
    g, S, W = chain
    integ = check_integrity(g, S, W, paths, sequence)
    assert not integ["ok"] and integ["violations"][rule] >= 1 and integ["pct"] < 100.0
