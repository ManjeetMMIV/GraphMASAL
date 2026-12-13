"""Offline unit tests for the ported multi-domain PathSim eval (tests/eval_pathsim_multi.py).

No Neo4j: planners and metrics run on small in-memory DAGs; the Neo4j setup is covered by its
read-back check (``check_mastery_readback``), tested here on plain dicts.
"""
from __future__ import annotations

import csv
import importlib.util
import json
import sys
from pathlib import Path

import networkx as nx
import pytest

from eval.cache import stable_hash
from src.pathing.graph_adapter import GraphQueryError
from src.pathing.msms import cognitive_cost_table

_PATH = Path(__file__).resolve().parent / "eval_pathsim_multi.py"
_spec = importlib.util.spec_from_file_location("eval_pathsim_multi_under_test", _PATH)
pm = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = pm
_spec.loader.exec_module(pm)

# SHA-256 of the 15-scenario catalogue; identical to the catalogue at commit 87e3de3, which
# produced the paper's PathSim table. A change here means the benchmark itself changed.
CATALOGUE_SHA256 = "0e656a022e9a248887c7eddcbc8afa8535d675e36581e4acaf50d19bfd2c6123"
ALL_DOMAINS = list(pm.DOMAIN_SCENARIOS)


def _chain_graph() -> nx.DiGraph:
    """a -> b -> c -> d, plus a shortcut a -> c and an isolated island x -> y."""
    G = nx.DiGraph()
    for v in "abcdxy":
        G.add_node(v, name=v.upper())
    G.add_edges_from([("a", "b"), ("b", "c"), ("c", "d"), ("a", "c"), ("x", "y")])
    return G


def _run_all_arms(G, sources, sink, expert, mastery):
    costs = cognitive_cost_table(G, mastery, sources)
    return {arm: pm.score_arm(arm, G, sources, sink, mastery, expert, costs) for arm in pm.ARMS}


# --------------------------------------------------------------------------- #
# Catalogue and selection
# --------------------------------------------------------------------------- #

def test_catalogue_is_pinned_and_well_formed():
    assert stable_hash({d: v["scenarios"] for d, v in pm.DOMAIN_SCENARIOS.items()}) == CATALOGUE_SHA256
    items = pm.iter_scenarios(ALL_DOMAINS)
    assert len(items) == 15
    assert [d for d, _, _ in items] == [d for d in ALL_DOMAINS for _ in range(3)]
    for _, _, spec in items:
        assert spec["expert_path"][-1] == spec["target_sink"]
        assert spec["target_sink"] not in spec["known"]


def test_select_scenarios_all_domain_and_seeded_limit():
    assert pm.select_scenarios(ALL_DOMAINS, None, 42) == pm.iter_scenarios(ALL_DOMAINS)
    assert [d for d, _, _ in pm.select_scenarios(["qc"], None, 42)] == ["qc"] * 3
    sub = pm.select_scenarios(ALL_DOMAINS, 10, 42)
    assert len(sub) == 10
    assert sub == pm.select_scenarios(ALL_DOMAINS, 10, 42)                    # deterministic
    full = pm.iter_scenarios(ALL_DOMAINS)
    assert [full.index(s) for s in sub] == sorted(full.index(s) for s in sub)  # catalogue order kept


def test_parser_requires_target_and_has_common_flags():
    with pytest.raises(SystemExit):
        pm.build_parser().parse_args([])
    args = pm.build_parser().parse_args(["--all", "--smoke-test", "--seed", "7", "--arms", "bfs_baseline"])
    assert args.all and args.smoke_test and args.seed == 7 and args.arms == ["bfs_baseline"]
    assert pm.build_parser().parse_args(["--domain", "dl"]).arms == list(pm.ARMS)


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #

def test_canonical_graph_is_insertion_order_independent():
    G1 = _chain_graph()
    G2 = nx.DiGraph()
    for v in "yxdcba":
        G2.add_node(v, name=v.upper())
    G2.add_edges_from([("x", "y"), ("a", "c"), ("c", "d"), ("b", "c"), ("a", "b")])
    H1, H2 = pm.canonical_graph(G1), pm.canonical_graph(G2)
    assert list(H1.nodes) == list(H2.nodes) == sorted("abcdxy")
    assert list(H1.edges) == list(H2.edges)
    assert list(H1.successors("a")) == ["b", "c"]
    assert H1.nodes["c"]["name"] == "C"
    assert pm.graph_fingerprint(G1) == pm.graph_fingerprint(H2)
    fp = pm.graph_fingerprint(G1)
    assert (fp["n_nodes"], fp["n_edges"], fp["is_dag"]) == (6, 5, True)


def test_validate_scenarios_reports_missing_ids():
    spec = {"known": {"a": 0.95}, "target_sink": "d", "expert_path": ["a", "zz", "d"]}
    with pytest.raises(pm.ScenarioDataError, match="zz"):
        pm.validate_scenarios(_chain_graph(), [("dl", "s", spec)])
    pm.validate_scenarios(_chain_graph(), [("dl", "s", {**spec, "expert_path": ["a", "c", "d"]})])


def test_check_mastery_readback():
    known = {"a": 0.95}
    pm.check_mastery_readback({"a": 0.95, "b": 0.0, "c": 0.0}, known)
    with pytest.raises(pm.MasteryReadbackError, match="known mismatches"):
        pm.check_mastery_readback({"b": 0.0}, known)                 # known concept not written
    with pytest.raises(pm.MasteryReadbackError, match="non-zero"):
        pm.check_mastery_readback({"a": 0.95, "b": 0.4}, known)      # stale mastery left behind


# --------------------------------------------------------------------------- #
# Metrics and arms
# --------------------------------------------------------------------------- #

def test_legacy_metric_definitions():
    G = _chain_graph()
    assert pm.path_efficiency(["a", "b"], []) == 0.0
    assert pm.path_efficiency(["a", "b", "c"], ["a", "c"]) == 1.5
    assert pm.prerequisite_integrity(G, ["a"]) == 1.0
    assert pm.prerequisite_integrity(G, ["a", "d"]) == 1.0           # reachable counts as valid
    assert pm.prerequisite_integrity(G, ["d", "a", "b"]) == 0.5


def test_all_arms_score_against_expert_path():
    G = pm.canonical_graph(_chain_graph())
    mastery = {v: 0.0 for v in G}
    mastery["a"] = 0.95
    out = _run_all_arms(G, ["a"], "d", ["a", "c", "d"], mastery)
    for arm in pm.ARMS:
        o = out[arm]
        assert o["scored_path"] == o["paths"][0]
        assert o["scored_path"][0] == "a" and o["scored_path"][-1] == "d"
        assert o["sink_reached"] and o["prerequisite_integrity"] == 1.0
        assert 0.0 < o["pathsim"] <= 1.0 and o["runtime_ms"] >= 0.0
        assert o["n_studied"] == len(o["scored_path"]) - 1
    # BFS takes the unweighted shortcut a -> c -> d, which is the expert path here
    assert out["bfs_baseline"]["scored_path"] == ["a", "c", "d"]
    assert out["bfs_baseline"]["pathsim"] == pytest.approx(1.0)
    assert out["msms_cpo"]["info"]["dependent_sinks"] == ["d"]


def test_unreachable_sink_scores_zero_like_legacy():
    G = pm.canonical_graph(_chain_graph())
    mastery = {v: 0.0 for v in G}
    mastery["a"] = 0.95
    out = _run_all_arms(G, ["a"], "y", ["x", "y"], mastery)
    for arm in pm.ARMS:
        o = out[arm]
        assert o["paths"] == [] and o["scored_path"] == []
        assert not o["sink_reached"] and o["eq1_cost"] is None
        assert all(o[k] == 0.0 for k in pm.METRIC_KEYS)
    assert out["msms_cpo"]["info"]["uncovered_sinks"] == ["y"]


def test_eq1_cost_counts_mastered_as_free():
    G = pm.canonical_graph(_chain_graph())
    mastery = {v: 0.0 for v in G}
    mastery["a"] = 0.95
    costs = cognitive_cost_table(G, mastery, ["a"])
    o = pm.score_arm("bfs_baseline", G, ["a"], "d", mastery, ["a", "c", "d"], costs)
    assert o["eq1_cost"] == pytest.approx(costs["c"] + costs["d"])
    assert costs["a"] == 0.0


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #

def _row(domain, scenario, per_arm):
    arms = {}
    for arm, (pathsim, reached, path) in per_arm.items():
        arms[arm] = {**{k: pathsim for k in pm.METRIC_KEYS}, "sink_reached": reached, "scored_path": path}
    return {"domain": domain, "scenario": scenario, "arms": arms}


def test_summarize_means_deltas_and_agreement(tmp_path):
    rows = [
        _row("dl", "s1", {"msms_cpo": (1.0, True, ["a"]), "msms_cpo_v1": (0.5, True, ["b"]), "bfs_baseline": (0.5, True, ["b"])}),
        _row("dl", "s2", {"msms_cpo": (0.5, True, ["c"]), "msms_cpo_v1": (0.5, False, ["c"]), "bfs_baseline": (1.0, True, ["d"])}),
        _row("qc", "s3", {"msms_cpo": (0.0, False, []), "msms_cpo_v1": (1.0, True, ["e"]), "bfs_baseline": (1.0, True, ["e"])}),
    ]
    s = pm.summarize(rows, pm.ARMS)
    assert s["n_scenarios"] == 3
    assert s["by_domain"]["dl"]["arms"]["msms_cpo"]["pathsim"] == pytest.approx(0.75)
    assert s["by_domain"]["dl"]["arms"]["msms_cpo_v1"]["sink_coverage"] == pytest.approx(0.5)
    assert s["overall"]["msms_cpo"]["pathsim"] == pytest.approx(0.5)
    assert s["overall"]["bfs_baseline"]["pathsim"] == pytest.approx(2.5 / 3)
    assert s["macro_over_domains"]["msms_cpo"]["pathsim"] == pytest.approx((0.75 + 0.0) / 2)
    assert s["deltas_overall"]["msms_cpo_minus_msms_cpo_v1"]["pathsim"] == pytest.approx(0.5 - 2.0 / 3)
    assert s["identical_scored_path_count"] == {"msms_cpo_vs_msms_cpo_v1": 1, "msms_cpo_vs_bfs_baseline": 0,
                                                "msms_cpo_v1_vs_bfs_baseline": 2}
    table = pm.format_table(s)
    assert "Deep Learning" in table and "Quantum Computing" in table and "v2-v1" in table
    pm.write_table_csv(tmp_path / "t.csv", s)
    with open(tmp_path / "t.csv", newline="", encoding="utf-8") as fh:
        lines = list(csv.DictReader(fh))
    assert len(lines) == 2 * 3 + 3                                   # 2 domains x 3 arms + overall x 3 arms
    assert {r["level"] for r in lines} == {"domain", "overall"}


def test_summarize_empty_and_subset_of_arms():
    assert pm.summarize([], pm.ARMS)["n_scenarios"] == 0
    assert "PathSim" in pm.format_table(pm.summarize([], pm.ARMS))
    rows = [_row("dl", "s1", {"bfs_baseline": (1.0, True, ["a"])})]
    s = pm.summarize(rows, ["bfs_baseline"])
    assert s["overall"]["bfs_baseline"]["pathsim"] == 1.0 and s["deltas_overall"] == {}
    assert "v2-v1" not in pm.format_table(s)


def test_summarize_and_table_mark_incomplete_runs(tmp_path):
    rows = [_row("dl", "s1", {arm: (1.0, True, ["a"]) for arm in pm.ARMS})]
    s = pm.summarize(rows, pm.ARMS, n_selected=3)
    assert (s["run_status"], s["n_failed"], s["n_selected"], s["n_scenarios"]) == ("INCOMPLETE", 2, 3, 1)
    table = pm.format_table(s)
    assert table.startswith("INCOMPLETE RUN: 2 of 3 scenarios errored")
    assert "Average (scored only, INCOMPLETE)" in table and "Average (all scenarios)" not in table
    pm.write_table_csv(tmp_path / "t.csv", s)
    with open(tmp_path / "t.csv", newline="", encoding="utf-8") as fh:
        lines = list(csv.DictReader(fh))
    assert {r["run_status"] for r in lines} == {"INCOMPLETE"}
    assert {r["domain_name"] for r in lines if r["level"] == "overall"} == {"Scored scenarios only (INCOMPLETE)"}

    complete = pm.summarize(rows, pm.ARMS)
    assert (complete["run_status"], complete["n_failed"]) == ("complete", 0)
    assert "Average (all scenarios)" in pm.format_table(complete) and "INCOMPLETE" not in pm.format_table(complete)
    with pytest.raises(ValueError):
        pm.summarize(rows, pm.ARMS, n_selected=0)


# --------------------------------------------------------------------------- #
# Graph guard and main() offline (Neo4j replaced by fakes; nothing leaves the process)
# --------------------------------------------------------------------------- #

def test_check_graph_rejects_empty_edgeless_and_cyclic_graphs():
    with pytest.raises(pm.GraphIntegrityError, match="no Concept nodes"):
        pm.check_graph(nx.DiGraph())
    edgeless = nx.DiGraph()
    edgeless.add_nodes_from("abc")
    with pytest.raises(pm.GraphIntegrityError, match="0 prerequisite edges"):
        pm.check_graph(edgeless)
    with pytest.raises(pm.GraphIntegrityError, match="not a DAG"):
        pm.check_graph(nx.DiGraph([("a", "b"), ("b", "c"), ("c", "a")]))
    pm.check_graph(_chain_graph())


def _scenario_graph() -> nx.DiGraph:
    """Every concept the 15 scenarios name, with each expert path as prerequisite edges."""
    G = nx.DiGraph()
    for _, _, spec in pm.iter_scenarios(ALL_DOMAINS):
        for c in [*spec["known"], spec["target_sink"], *spec["expert_path"]]:
            G.add_node(c, name=c)
        G.add_edges_from(zip(spec["expert_path"], spec["expert_path"][1:]))
    return G


class FakeNeo4j:
    """Stands in for Neo4jConnection, GraphAdapter and StudentManager inside pm.main()."""

    def __init__(self, graph, fail_student=None, adapter_error=None):
        self.graph, self.fail_student, self.adapter_error = graph, fail_student, adapter_error
        self.mastery: dict[str, dict[str, float]] = {}
        self.writes = 0

    def install(self, monkeypatch):
        fake = self

        class Conn:
            def __init__(self, *args):
                pass

            def query(self, query, parameters=None, db=None):
                fake.writes += 1
                p = parameters or {}
                if "cid" in p:
                    fake.mastery[p["student_id"]][p["cid"]] = p["score"]
                else:                                            # "every Concept gets 0.0"
                    fake.mastery[p["student_id"]] = {c: 0.0 for c in fake.graph}
                return []

            def close(self):
                pass

        class Adapter:
            def __init__(self, conn):
                pass

            def get_networkx_graph(self, student_id=None):
                if fake.adapter_error is not None:
                    raise fake.adapter_error
                return fake.graph.copy()

        class Manager:
            def __init__(self, conn):
                self.conn = conn

            def create_student_from_dict(self, student_id, name, mastery_levels):
                fake.writes += 1
                fake.mastery[student_id] = {}

            def get_student_mastery(self, student_id):
                if student_id == fake.fail_student:
                    raise RuntimeError("neo4j read failed")
                return dict(fake.mastery[student_id])

        monkeypatch.setattr("src.graph.db.Neo4jConnection", Conn)
        monkeypatch.setattr("src.pathing.graph_adapter.GraphAdapter", Adapter)
        monkeypatch.setattr("src.graph.student.StudentManager", Manager)
        monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: True)
        for key in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD"):
            monkeypatch.setenv(key, "fake")
        return self


def _run_main(tmp_path, run_id) -> int:
    return pm.main(["--all", "--in-process", "--seed", "42", "--artifacts-root", str(tmp_path), "--run-id", run_id])


def _artifacts(run_dir: Path):
    with open(run_dir / "pathsim_table.csv", newline="", encoding="utf-8") as fh:
        table = list(csv.DictReader(fh))
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    samples = [json.loads(line) for line in (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines()]
    return table, summary, samples


def test_main_offline_complete_run_is_marked_complete(tmp_path, monkeypatch):
    FakeNeo4j(_scenario_graph()).install(monkeypatch)
    assert _run_main(tmp_path, "ok") == 0
    table, summary, samples = _artifacts(tmp_path / "ok")
    m = summary["metrics"]
    assert (m["run_status"], m["n_scenarios"], m["n_selected"], m["n_failed"]) == ("complete", 15, 15, 0)
    assert summary["n_errors"] == 0 and summary["notes"] is None and len(samples) == 15
    assert {r["run_status"] for r in table} == {"complete"}
    assert "Average (all scenarios)" in m["table_text"] and "INCOMPLETE" not in m["table_text"]
    assert all(s["scores"][arm]["sink_reached"] for s in samples for arm in pm.ARMS)


def test_main_offline_errored_scenario_marks_run_failed(tmp_path, monkeypatch, capsys):
    FakeNeo4j(_scenario_graph(), fail_student=pm.student_id_for("qc", "gates_path")).install(monkeypatch)
    assert _run_main(tmp_path, "partial") == 1
    table, summary, samples = _artifacts(tmp_path / "partial")
    m = summary["metrics"]
    assert (m["run_status"], m["n_scenarios"], m["n_selected"], m["n_failed"]) == ("INCOMPLETE", 14, 15, 1)
    assert summary["n_errors"] == 1 and summary["notes"].startswith("FAILED RUN: 1 of 15 scenarios errored")
    assert {r["run_status"] for r in table} == {"INCOMPLETE"}
    assert "INCOMPLETE RUN: 1 of 15 scenarios errored" in m["table_text"]
    assert "Average (scored only, INCOMPLETE)" in m["table_text"] and "Average (all scenarios)" not in m["table_text"]
    errored = [s for s in samples if s["error"]]
    assert [s["sample_id"] for s in errored] == ["qc/gates_path"] and "neo4j read failed" in errored[0]["error"]
    assert "FAILED RUN" in capsys.readouterr().err


@pytest.mark.parametrize("variant", ["no_edges", "cycle", "query_failed"])
def test_main_offline_bad_graph_stops_before_any_neo4j_write(tmp_path, monkeypatch, capsys, variant):
    G, error = _scenario_graph(), None
    if variant == "no_edges":
        G.remove_edges_from(list(G.edges))
    elif variant == "cycle":
        G.add_edge("dl-gradient-descent", "dl-supervised-setup")
    else:
        error = GraphQueryError("IS_PREREQUISITE_FOR edge query failed")
    fake = FakeNeo4j(G, adapter_error=error).install(monkeypatch)
    assert _run_main(tmp_path, variant) == 1
    assert fake.writes == 0 and not (tmp_path / variant).exists()
    err = capsys.readouterr().err
    assert "ERROR" in err and ("GraphQueryError" if variant == "query_failed" else "GraphIntegrityError") in err
