"""Unit tests for the graph-scaling benchmark tooling: DAG generator, metrics and statistics,
the exact MILP oracle, the bench (smoke run, fail-loud, reproducibility) and the plot script.
Offline: pure CPU, no Neo4j or LLM."""
from __future__ import annotations

import csv
import gzip
import json
from pathlib import Path

import networkx as nx
import pytest

from eval import bench_graph_scaling, plot_graph_scaling
from eval.dag_generator import (DENSITIES, SIZES, SMOKE_GRID, ScalingInstance, assert_dag, generate_instance, iter_grid,
                                trial_seed)
from eval.exact_opt import solve_exact
from eval.graph_metrics import (closure_rate, holm_adjust, mean_ci, paired_compare, plan_cost, redundant_visits)
from eval.graph_planners import ARMS, run_arm
from src.pathing.msms import cognitive_cost_table

# --------------------------------------------------------------------------- #
# Generator
# --------------------------------------------------------------------------- #


def test_trial_seed_and_instance_are_pinned():
    assert trial_seed(42, 20, "sparse", 3, 0) == 8144024310019084554
    rec = generate_instance(20, "sparse", 3, 0).to_record()
    assert rec["instance_sha256"] == "fd188190330fe73ea1981e898f0c76c3de772ea640627247d6e3936f8c41d02b", (
        "generated instances changed (generator code or numpy Generator streams): earlier runs are no "
        "longer reproducible with this code; bump GENERATOR_VERSION and re-run the benchmark")


def test_generator_is_deterministic_and_seed_sensitive():
    a, b = generate_instance(100, "dense", 6, 3), generate_instance(100, "dense", 6, 3)
    assert a.to_record() == b.to_record()
    assert generate_instance(100, "dense", 6, 4).graph_sha256 != a.graph_sha256
    assert generate_instance(100, "dense", 6, 3, base_seed=7).graph_sha256 != a.graph_sha256


@pytest.mark.parametrize("V", SIZES)
@pytest.mark.parametrize("density", DENSITIES)
def test_generated_instances_are_valid(V, density):
    for n_sinks, trial in ((3, 0), (10, 1)):
        inst = generate_instance(V, density, n_sinks, trial)
        g, S = inst.graph, set(inst.sources)
        assert g.number_of_nodes() == V and len(assert_dag(g)) == V and nx.is_directed_acyclic_graph(g)
        assert all(g.in_degree(v) >= 1 for v in g if inst.layers[v] > 0)
        assert all(nx.ancestors(g, s) <= S for s in S), "mastered set must be ancestor-closed"
        assert len(inst.targets) == n_sinks == len(set(inst.targets))
        reach = set().union(*(nx.descendants(g, s) for s in S))
        assert all(w not in S and w in reach for w in inst.targets)
        assert all(0.8 <= inst.mastery[s] <= 1.0 for s in S)
        assert all(0.0 <= inst.mastery[w] < 0.5 for w in inst.targets)
        assert all(inst.mastery[v] < 0.8 for v in g if v not in S)
        assert all(0.02 <= inst.difficulty[v] <= 1.0 for v in g)
        assert 0.2 <= inst.meta["mastered_frac"] <= 0.6


def test_dense_has_more_prerequisites_than_sparse():
    for V in (50, 250):
        sparse = [generate_instance(V, "sparse", 3, t).meta["avg_in_degree_nonroot"] for t in range(5)]
        dense = [generate_instance(V, "dense", 3, t).meta["avg_in_degree_nonroot"] for t in range(5)]
        assert max(sparse) < min(dense)


def test_infeasible_grid_point_fails_loudly():
    with pytest.raises(RuntimeError, match="no feasible instance"):
        generate_instance(8, "sparse", 10, 0)


def test_grid_order_and_size():
    cells = list(iter_grid())
    assert len(cells) == 5 * 2 * 3 * 30 and cells[0] == (20, "sparse", 3, 0) and len(set(cells)) == len(cells)
    assert len(list(iter_grid(**SMOKE_GRID))) == 8


def _round_trip(inst: ScalingInstance) -> ScalingInstance:
    """What an auditor gets back from one line of instances.jsonl.gz."""
    return ScalingInstance.from_record(json.loads(json.dumps(inst.to_record())))


@pytest.mark.parametrize("V,density,n_sinks,trial", [(20, "sparse", 3, 0), (100, "dense", 10, 1), (500, "dense", 6, 2)])
def test_generator_adjacency_order_matches_rebuild_from_record(V, density, n_sinks, trial):
    inst = generate_instance(V, density, n_sinks, trial)
    g, h = inst.graph, _round_trip(inst).graph
    assert list(g.nodes) == list(h.nodes) and list(g.edges) == list(h.edges)
    assert all(list(g.predecessors(v)) == list(h.predecessors(v)) for v in g)
    assert list(g.edges) == sorted(g.edges)                    # sorted insertion, as stored


@pytest.mark.parametrize("V,density,n_sinks,trial", list(iter_grid((20, 50, 100), DENSITIES, (3, 10), 2)))
def test_every_arm_reproduces_from_instance_record(V, density, n_sinks, trial):
    inst = generate_instance(V, density, n_sinks, trial)
    back = _round_trip(inst)
    for arm in ARMS:
        a, b = run_arm(arm, inst), run_arm(arm, back)
        assert (a.paths, a.sequence) == (b.paths, b.sequence), arm


def test_from_record_rejects_tampered_topology():
    rec = generate_instance(20, "sparse", 3, 0).to_record()
    rec["edges"] = rec["edges"][1:]
    with pytest.raises(ValueError, match="graph_sha256"):
        ScalingInstance.from_record(rec)


# --------------------------------------------------------------------------- #
# Metrics and statistics
# --------------------------------------------------------------------------- #

def test_plan_metrics_on_toy_plan():
    g = nx.DiGraph([("s", "a"), ("a", "w1"), ("a", "w2"), ("t", "w2")])
    costs = {"s": 0.0, "t": 0.0, "a": 1.5, "w1": 1.0, "w2": 2.0}
    paths = [["s", "a", "w1"], ["s", "a", "w2"]]
    assert plan_cost(["a", "w1", "w2"], costs) == pytest.approx(4.5)
    assert redundant_visits(paths, {"s", "t"}) == 1 and redundant_visits([], {"s"}) == 0
    assert closure_rate(["a", "w1", "w2"], g, {"s", "t"}) == pytest.approx(1.0)
    assert closure_rate(["a", "w2"], nx.DiGraph([("s", "a"), ("a", "w2"), ("b", "w2")]), {"s"}) == pytest.approx(0.5)


def test_mean_ci_matches_scipy():
    from scipy import stats

    xs = [1.0, 2.0, 4.0, 7.0]
    ci = mean_ci(xs)
    lo, hi = stats.t.interval(0.95, len(xs) - 1, loc=sum(xs) / 4, scale=stats.sem(xs))
    assert ci["n"] == 4 and ci["mean"] == pytest.approx(3.5)
    assert ci["ci_lo"] == pytest.approx(lo) and ci["ci_hi"] == pytest.approx(hi)
    assert mean_ci([5.0])["ci_lo"] is None and mean_ci([])["mean"] is None


def test_mean_ci_skips_none_but_rejects_non_finite():
    assert mean_ci([1.0, None, 3.0])["n"] == 2                # None = not applicable
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="non-finite"):
            mean_ci([1.0, bad, 3.0])


def test_paired_compare_rejects_non_positive_reference():
    for ref in (0.0, -1.0, float("nan")):
        with pytest.raises(ValueError, match="undefined"):
            paired_compare([1.0, 2.0], [1.0, ref])


def test_holm_adjust():
    assert holm_adjust([0.01, 0.04, 0.03, None]) == pytest.approx([0.03, 0.06, 0.06, None])
    assert holm_adjust([0.5, 0.9]) == pytest.approx([1.0, 1.0])


def test_paired_compare_counts_and_ties():
    pc = paired_compare([1.0, 2.0, 3.0, 4.0], [2.0, 2.0, 2.5, 5.0])
    assert (pc["wins"], pc["ties"], pc["losses"]) == (2, 1, 1)
    assert pc["wilcoxon_p"] is not None
    all_tied = paired_compare([1.0, 2.0], [1.0, 2.0 + 1e-12])
    assert all_tied["ties"] == 2 and all_tied["wilcoxon_p"] is None


# --------------------------------------------------------------------------- #
# Exact oracle
# --------------------------------------------------------------------------- #

def test_oracle_on_hand_example_and_infeasible_target():
    g = nx.DiGraph([("s", "a"), ("a", "w1"), ("s", "b"), ("b", "w1"), ("a", "w2"), ("r", "w3")])
    costs = {"s": 0.0, "r": 0.5, "a": 2.0, "b": 1.0, "w1": 1.0, "w2": 1.0, "w3": 1.0}
    res = solve_exact(g, ["s"], ["w1", "w2"], costs)
    assert res["status"] == "optimal" and res["cost"] == pytest.approx(4.0) and res["nodes"] == ["a", "w1", "w2"]
    assert solve_exact(g, ["s"], ["w1"], costs)["cost"] == pytest.approx(2.0)
    assert solve_exact(g, ["s"], ["w3"], costs)["status"] == "infeasible"


@pytest.mark.parametrize("V,density,n_sinks,trial", list(iter_grid((20, 50), DENSITIES, (6, 10), 2)))
def test_no_arm_beats_the_oracle(V, density, n_sinks, trial):
    inst = generate_instance(V, density, n_sinks, trial, base_seed=99)
    costs = cognitive_cost_table(inst.graph, inst.mastery, inst.sources, inst.difficulty)
    opt = solve_exact(inst.graph, inst.sources, inst.targets, costs)
    assert opt["status"] == "optimal"
    for arm in ARMS:
        assert plan_cost(run_arm(arm, inst).sequence, costs) >= opt["cost"] - 1e-6


# --------------------------------------------------------------------------- #
# Bench + plots
# --------------------------------------------------------------------------- #

def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.fixture(scope="module")
def smoke_run(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("graph_scaling")
    assert bench_graph_scaling.main(["--smoke-test", "--seed", "42", "--in-process", "--artifacts-root", str(root),
                                     "--run-id", "smoke-in-process"]) == 0
    return root / "smoke-in-process"


def test_smoke_run_writes_complete_artifacts(smoke_run):
    rows = _read_jsonl(smoke_run / "samples.jsonl")
    assert len(rows) == 8 * len(ARMS)
    assert {r["planner"] for r in rows} == set(ARMS)
    assert all(r["prerequisite_integrity"] == 100.0 and r["error"] is None for r in rows)
    assert all(r["opt_status"] == "optimal" and r["total_cognitive_cost"] >= r["opt_cost"] - 1e-6 for r in rows)
    assert all(r["cost_reduction_vs_bfs_pct"] == 0.0 for r in rows if r["planner"] == "bfs_baseline")
    assert all(r["latency_ms"] == r["runtime_ms"] and r["runtime_ms"] > 0 for r in rows)
    with gzip.open(smoke_run / "instances.jsonl.gz", "rt", encoding="utf-8") as fh:
        instances = [json.loads(line) for line in fh]
    assert len(instances) == 8 and {i["instance_sha256"] for i in instances} == {r["instance_sha256"] for r in rows}
    agg = list(csv.DictReader(open(smoke_run / "graph_scaling_agg.csv", encoding="utf-8")))
    assert {a["metric"] for a in agg} >= {"total_cognitive_cost", "cost_reduction_vs_bfs_pct",
                                          "redundant_nodes_visited", "prerequisite_integrity", "runtime_ms"}
    paired = list(csv.DictReader(open(smoke_run / "graph_scaling_paired.csv", encoding="utf-8")))
    assert {p["vs"] for p in paired} == set(ARMS) - {"msms_cpo"}
    summary = json.loads((smoke_run / "summary.json").read_text(encoding="utf-8"))
    assert summary["smoke_test"] and summary["metrics"]["integrity"]["min_pct"] == 100.0
    config = json.loads((smoke_run / "config.json").read_text(encoding="utf-8"))
    assert config["generator"]["version"] and config["planners"] == list(ARMS)
    assert config["python_hash_seed"] is None                 # --in-process: hash seed not pinned
    versions = config["library_versions"]
    assert versions["numpy"] and versions["scipy"] and not versions["highs"].startswith("unavailable")


def test_smoke_run_logs_auditable_oracle_nodes(smoke_run):
    """Each row carries the oracle's chosen concepts; their Eq. 1 cost (from the logged instance) is opt_cost,
    and they form a feasible plan, so the optimum can be audited without re-solving the MILP."""
    rows = _read_jsonl(smoke_run / "samples.jsonl")
    with gzip.open(smoke_run / "instances.jsonl.gz", "rt", encoding="utf-8") as fh:
        insts = {r["instance_id"]: ScalingInstance.from_record(r) for r in map(json.loads, fh)}
    for r in rows:
        inst = insts[r["instance_id"]]
        nodes = r["oracle_nodes"]
        assert nodes == sorted(nodes) and set(nodes) >= set(inst.targets)
        costs = cognitive_cost_table(inst.graph, inst.mastery, inst.sources, inst.difficulty)
        assert sum(costs[v] for v in nodes) == pytest.approx(r["opt_cost"], abs=1e-9)
        assert r["oracle_solver_objective"] == pytest.approx(r["opt_cost"], abs=1e-6)
        S = set(inst.sources)
        sub = inst.graph.subgraph(S | set(nodes))
        reached = S.union(*(nx.descendants(sub, s) for s in S))
        assert set(inst.targets) <= reached


@pytest.mark.parametrize("status", ["limit_reached", "infeasible", "solver_solution_infeasible", "status_7"])
def test_non_optimal_oracle_fails_loudly(tmp_path, monkeypatch, status):
    def fake_solve(graph, mastered, targets, costs, time_limit_s=60.0):
        return {"status": status, "cost": None, "nodes": None, "runtime_ms": 1.0, "n_vars": 0, "message": "fake"}

    monkeypatch.setattr("eval.exact_opt.solve_exact", fake_solve)
    code = bench_graph_scaling.main(["--smoke-test", "--in-process", "--artifacts-root", str(tmp_path),
                                     "--run-id", "oracle", "--progress-every", "0"])
    assert code == 1
    rows = _read_jsonl(tmp_path / "oracle" / "samples.jsonl")
    assert rows and {r["opt_status"] for r in rows} == {status}     # offending rows are logged first
    aborted = json.loads((tmp_path / "oracle" / "summary.json").read_text(encoding="utf-8"))["metrics"]["aborted"]
    assert "OracleStatusError" in aborted and status in aborted
    assert not (tmp_path / "oracle" / "graph_scaling_agg.csv").exists()


def test_oracle_exception_fails_loudly(tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("solver crashed")

    monkeypatch.setattr("eval.exact_opt.solve_exact", boom)
    code = bench_graph_scaling.main(["--smoke-test", "--in-process", "--artifacts-root", str(tmp_path),
                                     "--run-id", "oracle-raise", "--progress-every", "0"])
    assert code == 1
    rows = _read_jsonl(tmp_path / "oracle-raise" / "samples.jsonl")
    assert rows[-1]["sample_id"].endswith("|exact_opt") and "solver crashed" in rows[-1]["error"]
    summary = json.loads((tmp_path / "oracle-raise" / "summary.json").read_text(encoding="utf-8"))
    assert "OracleStatusError" in summary["metrics"]["aborted"]


def test_zero_reference_cost_fails_loudly_instead_of_dropping(tmp_path, monkeypatch):
    # An all-zero cost table gives BFS cost 0 and optimum 0: the % metrics are undefined, so the run must stop.
    monkeypatch.setattr("src.pathing.msms.cognitive_cost_table", lambda graph, *a, **k: {v: 0.0 for v in graph})
    code = bench_graph_scaling.main(["--smoke-test", "--in-process", "--artifacts-root", str(tmp_path),
                                     "--run-id", "zero", "--progress-every", "0"])
    assert code == 1
    rows = _read_jsonl(tmp_path / "zero" / "samples.jsonl")
    assert rows and all(r["cost_reduction_vs_bfs_pct"] is None and r["opt_gap_pct"] is None for r in rows)
    aborted = json.loads((tmp_path / "zero" / "summary.json").read_text(encoding="utf-8"))["metrics"]["aborted"]
    assert "DegenerateCostError" in aborted and "bfs_baseline plan cost = 0.0" in aborted


def test_pinned_runs_are_bit_reproducible(tmp_path):
    for run_id in ("pinned-a", "pinned-b"):
        assert bench_graph_scaling.main(["--smoke-test", "--seed", "42", "--artifacts-root", str(tmp_path),
                                         "--run-id", run_id, "--progress-every", "0"]) == 0
    volatile = {"ts", "runtime_ms", "latency_ms", "opt_runtime_ms"}
    a, b = (_read_jsonl(tmp_path / r / "samples.jsonl") for r in ("pinned-a", "pinned-b"))
    assert [{k: v for k, v in r.items() if k not in volatile} for r in a] == \
           [{k: v for k, v in r.items() if k not in volatile} for r in b]
    assert json.loads((tmp_path / "pinned-a" / "config.json").read_text(encoding="utf-8"))["python_hash_seed"] == "42"


def test_integrity_violation_fails_loudly(tmp_path, monkeypatch):
    from eval import graph_planners

    real = graph_planners.PLANNERS["indep_dijkstra"]

    def broken(inst):                                       # drops the last target from every plan
        paths, seq, info = real(inst)
        return paths[:-1], seq, info

    monkeypatch.setitem(graph_planners.PLANNERS, "indep_dijkstra", broken)
    code = bench_graph_scaling.main(["--smoke-test", "--in-process", "--artifacts-root", str(tmp_path),
                                     "--run-id", "broken", "--progress-every", "0"])
    assert code == 1
    rows = _read_jsonl(tmp_path / "broken" / "samples.jsonl")
    bad = [r for r in rows if r["planner"] == "indep_dijkstra"]
    assert bad and bad[-1]["prerequisite_integrity"] < 100.0 and bad[-1]["integrity"]["violations"]["coverage"] == 1
    summary = json.loads((tmp_path / "broken" / "summary.json").read_text(encoding="utf-8"))
    assert "PrerequisiteIntegrityError" in summary["metrics"]["aborted"]


def test_planner_exception_fails_loudly(tmp_path, monkeypatch):
    from eval import graph_planners

    def boom(inst):
        raise RuntimeError("planner exploded")

    monkeypatch.setitem(graph_planners.PLANNERS, "topo_greedy", boom)
    assert bench_graph_scaling.main(["--smoke-test", "--in-process", "--artifacts-root", str(tmp_path),
                                     "--run-id", "boom", "--progress-every", "0"]) == 1
    rows = _read_jsonl(tmp_path / "boom" / "samples.jsonl")
    assert rows[-1]["planner"] == "topo_greedy" and "planner exploded" in rows[-1]["error"]


def test_plot_script_writes_figures(smoke_run, tmp_path):
    from PIL import Image

    out = tmp_path / "figs"
    assert plot_graph_scaling.main(["--run-dir", str(smoke_run), "--out-dir", str(out)]) == 0
    for stem in ("fig_a_cost_vs_V", "fig_b_runtime_vs_V", "fig_c_savings_vs_sinks"):
        assert (out / f"{stem}.pdf").stat().st_size > 1000
        with Image.open(out / f"{stem}.png") as im:
            assert round(im.info["dpi"][0]) == 300
    data = list(csv.DictReader(open(out / "figure_data.csv", encoding="utf-8")))
    assert {d["figure"] for d in data} == {"a", "b", "c"} and any(d["series"] == "exact_opt" for d in data)


def test_plot_refuses_aborted_run(tmp_path, monkeypatch):
    from eval import graph_planners

    monkeypatch.setitem(graph_planners.PLANNERS, "topo_greedy", lambda inst: (_ for _ in ()).throw(RuntimeError("x")))
    bench_graph_scaling.main(["--smoke-test", "--in-process", "--artifacts-root", str(tmp_path), "--run-id", "ab",
                              "--progress-every", "0"])
    with pytest.raises(RuntimeError, match="aborted|errored"):
        plot_graph_scaling.load_rows(tmp_path / "ab")
