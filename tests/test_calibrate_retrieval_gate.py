"""Tests for eval/calibrate_retrieval_gate.py (no Neo4j, no models, no API)."""
from __future__ import annotations

import json
import math

import pytest

from eval import calibrate_retrieval_gate as cg
from eval.router_splits import load_router_split, router_items
from src.retrieval import tutor_retrieval as tr


@pytest.fixture(scope="module")
def splits():
    return load_router_split(42), json.loads(cg.RAGAS_SPLIT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def items(splits):
    return cg.calibration_items(*splits)


# -- calibration set --------------------------------------------------------- #

def test_calibration_set_is_dev_only_and_complete(items, splits):
    router, ragas = splits
    test_qids = {f"router:{it.qid}" for it in router_items(router, "test")}
    assert not test_qids & {it.qid for it in items}
    assert {it.split for it in items} <= {"train", "val"}
    _, excluded = cg.calibration_set(*splits)
    n_router_dev = len(router_items(router, ("train", "val")))
    # RAGAS val: 4 per STEM domain, 8 each for os/api.
    assert len(items) + len(excluded) == n_router_dev + 5 * 4 + 2 * 8


def test_dev_texts_equal_to_a_test_item_are_excluded(items, splits):
    router, ragas = splits
    test_texts = {cg._norm(it.text) for it in router_items(router, "test")}
    test_texts |= {cg._norm(t) for _, _, t in cg._ragas_items(ragas, "test")}
    assert not any(cg._norm(it.text) in test_texts for it in items)
    _, excluded = cg.calibration_set(*splits)
    # The four cross-source duplicates found on 2026-12-14 (router dev == RAGAS test, RAGAS val == router test).
    assert {e["qid"] for e in excluded} == {"router:db:6", "router:net:8", "ragas:bio:0", "ragas:qc:6"}
    assert all(e["equals_test_item"] for e in excluded)


def test_slices(items):
    assert {it.slice for it in items} == set(cg.SLICES)
    for it in items:
        if it.domain in ("os", "api"):
            assert it.slice == "ood"
        else:
            assert it.slice == ("in_retrieve" if it.label == "retrieve" else "in_diagnose")
    assert all(it.label == "retrieve" for it in items if it.source == "ragas")


def test_colliding_texts_are_all_dropped(splits, monkeypatch):
    # Make every normalised text collide, so each dev item "repeats" a test text.
    monkeypatch.setattr(cg, "_norm", lambda t: "same")
    kept, excluded = cg.calibration_set(*splits)
    assert kept == [] and excluded


def test_a_test_qid_in_the_dev_splits_fails(splits):
    # router_items gives each index one split, so the reachable case is a RAGAS index listed in both
    # val and test.
    router, ragas = splits
    doc = json.loads(json.dumps(ragas))
    doc["domains"]["net"]["val"] = list(doc["domains"]["net"]["val"]) + [doc["domains"]["net"]["test"][0]]
    with pytest.raises(RuntimeError, match="test items or test texts"):
        cg.calibration_set(router, doc)


def test_split_hash_is_order_free_and_content_sensitive(items):
    h = cg.split_hash(items)
    assert h == cg.split_hash(list(reversed(items)))
    assert tr._SPLIT_HASH_RE.match(h)
    changed = [cg.CalibItem(**{**items[0].__dict__, "text": items[0].text + "?"}), *items[1:]]
    assert cg.split_hash(changed) != h


def test_smoke_subset_has_both_classes(items):
    sub = cg.smoke_subset(items)
    assert len(sub) == 10
    assert {"in_retrieve", "ood"} <= {it.slice for it in sub}


# -- tuning ------------------------------------------------------------------ #

def test_tune_tau_separable_picks_lowest_perfect_threshold():
    res = cg.tune_tau([0.9, 0.8, 0.7], [0.1, 0.2])
    assert res["youden_j"] == pytest.approx(1.0)
    assert res["tau_gate"] == pytest.approx((0.2 + 0.7) / 2)


def test_tune_tau_overlap_and_ties():
    pos, neg = [0.9, 0.4, 0.6], [0.5, 0.05]
    res = cg.tune_tau(pos, neg)
    # Candidates: .225 (J=1-.5=.5), .45 (2/3-1/2), .55 (2/3-0=.667), .75 (1/3).
    assert res["tau_gate"] == pytest.approx(0.55)
    assert res["youden_j"] == pytest.approx(2 / 3)


def test_tune_tau_tie_goes_to_lowest():
    res = cg.tune_tau([0.9, 0.3], [0.2, 0.6])
    # .25: 1-.5=.5 ; .45: .5-.5=0 ; .75: .5-0=.5 -> tie, lowest wins.
    assert res["tau_gate"] == pytest.approx(0.25)
    assert res["n_tied_candidates"] == 2


def test_tune_tau_needs_both_classes():
    with pytest.raises(ValueError):
        cg.tune_tau([0.5], [])


def test_wilson_and_slice_report():
    lo, hi = cg.wilson(0, 20)
    assert lo == 0.0 and 0.1 < hi < 0.2
    rep = cg.slice_report([0.1, 0.9, 0.95], 0.5, should_pass=True)
    assert rep["abstain"] == 1 and rep["abstention_rate"] == pytest.approx(1 / 3)
    assert cg.wilson(0, 0) is None


def test_summarize_reports_domain_match_and_routing():
    recs = [{"slice": "in_retrieve", "domain": "net", "gate_score": 0.9, "gate_domain": "Computer Networks"},
            {"slice": "in_retrieve", "domain": "db", "gate_score": 0.1, "gate_domain": "Quantum Computing"},
            {"slice": "in_diagnose", "domain": "dl", "gate_score": 0.4, "gate_domain": "Deep Learning"},
            {"slice": "ood", "domain": "os", "gate_score": 0.2, "gate_domain": "Quantum Computing"}]
    out = cg.summarize(recs, 0.5)
    assert out["in_retrieve"]["abstain"] == 1
    assert out["in_retrieve"]["top_concept_domain_match"] == 0.5
    assert out["in_diagnose"]["top_concept_domain_match"] == 1.0
    assert out["ood"]["routed_to_domain"] == {"Quantum Computing": 1}
    assert out["in_diagnose"]["abstention_rate"] == 1.0


def test_domain_names_match_the_seeded_curricula():
    import importlib.util

    from eval.config import REPO_ROOT

    spec = importlib.util.spec_from_file_location("_seed_all_curricula", REPO_ROOT / "scripts" / "seed_all_curricula.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert {k: mod.CURRICULA[k]["domain"] for k in cg.DOMAIN_NAMES} == cg.DOMAIN_NAMES


# -- thresholds file -------------------------------------------------------- #

def test_thresholds_doc_is_accepted_by_the_tutor_loader(tmp_path, items):
    metrics = {s: {"abstention_rate": 0.1, "abstention_ci95": [0.0, 0.2]} for s in cg.SLICES}
    doc = cg.thresholds_doc(tau={"tau_gate": 0.31, "youden_j": 0.8}, run_id="gate_calibration-x",
                            shash=cg.split_hash(items), n={s: 1 for s in cg.SLICES}, git_sha="abc",
                            git_dirty=True, metrics=metrics, scorer_model="m")
    p = tmp_path / "g.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    assert tr.load_tau_gate(p) == pytest.approx(0.31)
    assert doc["tuned_on"] == "dev" and doc["status"] == "draft"


@pytest.mark.parametrize("dirty,status", [(False, "calibrated"), (True, "draft"), (None, "draft")])
def test_thresholds_status_is_calibrated_only_from_a_clean_tree(dirty, status):
    metrics = {s: {"abstention_rate": 0.1, "abstention_ci95": [0.0, 0.2]} for s in cg.SLICES}
    doc = cg.thresholds_doc(tau={"tau_gate": 0.31, "youden_j": 0.8}, run_id="r", shash="0" * 64,
                            n={s: 1 for s in cg.SLICES}, git_sha="abc", git_dirty=dirty, metrics=metrics,
                            scorer_model="m")
    assert doc["status"] == status


def test_thresholds_status_is_draft_for_a_partial_clean_run():
    metrics = {s: {"abstention_rate": 0.1, "abstention_ci95": [0.0, 0.2]} for s in cg.SLICES}
    doc = cg.thresholds_doc(tau={"tau_gate": 0.31, "youden_j": 0.8}, run_id="r", shash="0" * 64,
                            n={s: 1 for s in cg.SLICES}, git_sha="abc", git_dirty=False, metrics=metrics,
                            scorer_model="m", full_run=False)
    assert doc["status"] == "draft"


# -- read-only connection ----------------------------------------------------- #

@pytest.mark.parametrize("cypher", [
    "MATCH (n) DETACH DELETE n", "CREATE (n:X)", "MATCH (n) SET n.x = 1", "MERGE (n:X {id: 1})",
    "MATCH (n) REMOVE n.x", "CALL apoc.create.node(['X'], {})", "DROP INDEX foo",
])
def test_read_only_connection_refuses_writes(cypher):
    with pytest.raises(PermissionError):
        cg.ReadOnlyConnection.check_read_only(cypher)


def test_read_only_connection_accepts_the_gate_queries():
    for q in (tr.Q_CONCEPT_DOMAINS, tr.Q_DOMAIN_CHUNKS, tr.Q_SUBJECTS,
              "CALL db.index.vector.queryNodes('concept_embedding', $top_k, $embedding) YIELD node RETURN node"):
        cg.ReadOnlyConnection.check_read_only(q)


class _Tx:
    def __init__(self, log):
        self.log = log

    def run(self, cypher, params):
        self.log.append(cypher)

        class R:
            def data(self):
                return {"ok": 1}
        return [R()]


class _Session:
    def __init__(self, log, kwargs):
        self.log, self.kwargs = log, kwargs

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute_read(self, fn):
        self.log.append(("read", self.kwargs))
        return fn(_Tx(self.log))

    def execute_write(self, fn):  # pragma: no cover - must never be used
        raise AssertionError("execute_write called")


class _Driver:
    def __init__(self):
        self.log = []

    def session(self, **kwargs):
        return _Session(self.log, kwargs)

    def close(self):
        pass


def test_read_only_connection_uses_read_sessions():
    from neo4j import READ_ACCESS

    d = _Driver()
    conn = cg.ReadOnlyConnection(d)
    assert conn.query("MATCH (n) RETURN n LIMIT 1") == [{"ok": 1}]
    assert d.log[0] == ("read", {"default_access_mode": READ_ACCESS})
    assert conn.n_queries == 1


# -- scoring one item with the real tutor function --------------------------- #

class _Retriever:
    def retrieve(self, query, student_id, top_k=3):
        assert student_id == cg.CALIBRATION_STUDENT_ID
        return [{"concept_id": "net-a", "concept": "A", "description": "a"},
                {"concept_id": "qc-b", "concept": "B", "description": "b"}]


class _Conn:
    def query(self, cypher, params=None):
        cg.ReadOnlyConnection.check_read_only(cypher)
        if "UNWIND $ids" in cypher:
            return [{"id": "net-a", "domain": "net"}, {"id": "qc-b", "domain": "qc"}]
        return [{"id": "net-c1", "content": "chunk one", "score": 0.9},
                {"id": "net-c2", "content": "chunk two", "score": 0.8}]


def test_score_item_uses_ungated_tutor_retrieval():
    it = cg.CalibItem("router:net:1", "router", "train", "net", "retrieve", "in_retrieve", "what is a router?")
    scores = iter([[0.2, 0.7, 0.4]])
    out = cg.score_item(_Conn(), it, retriever=_Retriever(), encode=lambda t: [0.0] * 384,
                        scorer=lambda q, t: next(scores))
    assert out["gate_score"] == pytest.approx(0.7)
    assert out["gate_domain"] == "net"
    assert out["dropped_concept_ids"] == ["qc-b"]
    assert out["best_chunk"] == "chunk:net-c1" and out["best_card"] == "concept:net-a"
    assert not math.isnan(out["gate_score"])
