"""Tests for eval/phase5_dataset.py and the drafted Phase 5 dataset (offline: no Aura, no models)."""
from __future__ import annotations

import copy
import hashlib
import json

import pytest

from eval import phase5_dataset as p5


@pytest.fixture(scope="module")
def items():
    return p5.load_items()


@pytest.fixture(scope="module")
def index():
    return p5.load_chunk_index()


def _err(report_or_list, needle):
    errs = report_or_list["errors"] if isinstance(report_or_list, dict) else report_or_list
    return any(needle in e for e in errs)


# -- the drafted dataset ------------------------------------------------------ #

def test_dataset_validates_offline(items, index):
    snap = json.loads(p5.SNAPSHOT_PATH.read_text(encoding="utf-8")) if p5.SNAPSHOT_PATH.exists() else None
    rep = p5.validate(items, index, seed=42, snapshot=snap)
    assert rep["ok"], rep["errors"][:10]
    assert rep["n_items"] == 150
    assert rep["split_sizes"] == {"test": 94, "val": 56}


def test_counts_per_stratum(items):
    from collections import Counter

    c = Counter((it["domain"], it["group"], it["style"], it["split"]) for it in items)
    for (d, g, s), (n, n_val) in p5.PLAN.items():
        assert c[(d, g, s, "val")] == n_val
        assert c[(d, g, s, "test")] == n - n_val
    assert sum(1 for it in items if it["group"] == "ood" and it["domain"] == "os") == 20
    assert sum(1 for it in items if it["group"] == "ood" and it["domain"] == "api") == 20


def test_all_40_concepts_covered(items, index):
    cov = p5.concept_coverage(items, index["concepts"])
    assert len(index["concepts"]) == 40
    assert cov["retrieve"]["covered"] == 40 and cov["diagnose"]["covered"] == 40
    assert cov["retrieve_with_gold_chunk"]["missing"] == ["dl-regularization"]
    assert set(cov["retrieve_with_gold_chunk"]["missing"]) <= p5.CORPUS_GAP_CONCEPTS


def test_every_false_claim_is_a_span_of_the_message(items):
    from src.retrieval.crag import _norm

    for it in items:
        if it["style"] == "misconception":
            assert _norm(it["misconception"]["false_claim"]) in _norm(it["user_input"]), it["qid"]


def test_dedup_and_ngram_records_are_below_thresholds(items):
    for it in items:
        assert it["dedup"]["cosine"] < p5.DEDUP_THRESHOLD, it["qid"]
        assert it["dedup"]["difflib_ratio"] < p5.DEDUP_THRESHOLD, it["qid"]
        assert it["dedup"]["model"] == p5.EMBED_MODEL
        assert isinstance(it["max_shared_ngram_with_gold"], int) and it["max_shared_ngram_with_gold"] < p5.MAX_SHARED_NGRAM


def test_ood_items_have_no_gold_and_boundary_notes(items):
    ood = [it for it in items if it["group"] == "ood"]
    assert all(not it["gold_chunk_ids"] and not it["gold_concept_ids"] for it in ood)
    assert all(it["covered_by_corpus"] is False for it in ood)
    assert all(bool(it["boundary_note"]) == it["boundary"] for it in ood)


# -- split ------------------------------------------------------------------- #

def test_split_is_deterministic_and_order_free(items):
    a = p5.assign_splits(items, 42)
    b = p5.assign_splits(list(reversed(items)), 42)
    assert a == b
    assert all(it["split"] == a[it["qid"]] for it in items)
    assert p5.assign_splits(items, 7) != a


def test_a_wrong_split_label_is_caught(items):
    bad = copy.deepcopy(items)
    bad[0]["split"] = "test" if bad[0]["split"] == "val" else "val"
    assert _err(p5.count_errors(bad, 42), "deterministic split")


def test_missing_items_break_the_counts(items):
    assert _err(p5.count_errors(items[1:], 42), "plan says")


# -- schema ------------------------------------------------------------------ #

def _first(items, **kw):
    return copy.deepcopy(next(it for it in items if all(it[k] == v for k, v in kw.items())))


@pytest.mark.parametrize("field", ["user_input", "provenance", "dedup", "split"])
def test_missing_field(items, field):
    it = _first(items, group="retrieve")
    del it[field]
    assert _err(p5.schema_errors(it), f"missing field {field!r}")


def test_false_claim_must_be_a_span(items):
    it = _first(items, group="diagnose")
    it["misconception"]["false_claim"] = "this phrase is not in the message at all"
    assert _err(p5.schema_errors(it), "exact span")


def test_ood_item_with_gold_chunk_is_rejected(items, index):
    it = _first(items, group="ood")
    it["gold_chunk_ids"] = [next(iter(index["chunks"]))]
    assert _err(p5.schema_errors(it), "no gold concepts or chunks")


def test_retrieve_without_gold_chunk_is_rejected_unless_corpus_gap(items):
    it = _first(items, group="retrieve", domain="net")
    it["gold_chunk_ids"] = []
    assert _err(p5.schema_errors(it), "need gold_chunk_ids")
    gap = _first(items, qid="p5:dl:r:12")
    assert p5.schema_errors(gap) == []
    gap["answerable_from_corpus"] = True
    assert _err(p5.schema_errors(gap), "corpus-gap")


def test_expected_gate_and_route(items):
    it = _first(items, group="ood")
    it["expected_gate"] = "pass"
    assert _err(p5.schema_errors(it), "expected_gate")
    it = _first(items, group="diagnose")
    it["expected_route"] = "retrieve"
    assert _err(p5.schema_errors(it), "expected_route")


def test_boundary_needs_a_note(items):
    it = _first(items, group="ood", boundary=False)
    it["boundary"] = True
    assert _err(p5.schema_errors(it), "boundary_note")
    inn = _first(items, group="retrieve")
    inn["boundary"], inn["boundary_note"] = True, "x"
    assert _err(p5.schema_errors(inn), "only OOD items")


def test_concept_from_another_domain_is_rejected(items):
    it = _first(items, group="retrieve", domain="db")
    it["gold_concept_ids"] = ["net-layering"]
    assert _err(p5.schema_errors(it), "must belong to domain")


# -- gold hashes ------------------------------------------------------------- #

def test_tampered_hash_unknown_id_and_wrong_domain(items, index):
    it = _first(items, group="retrieve", domain="bio")
    cid = it["gold_chunk_ids"][0]
    bad = copy.deepcopy(it)
    bad["gold_chunk_sha256"][cid] = "0" * 64
    assert _err(p5.gold_errors([bad], index), "hash does not match")
    bad = copy.deepcopy(it)
    bad["gold_chunk_ids"] = ["pdf-bio-does-not-exist"]
    bad["gold_chunk_sha256"] = {"pdf-bio-does-not-exist": "0" * 64}
    assert _err(p5.gold_errors([bad], index), "not in the snapshot index")
    other = next(k for k, v in index["chunks"].items() if v["domain"] == "Quantum Computing")
    bad = copy.deepcopy(it)
    bad["gold_chunk_ids"] = [other]
    bad["gold_chunk_sha256"] = {other: index["chunks"][other]["sha256"]}
    assert _err(p5.gold_errors([bad], index), "is in 'Quantum Computing'")


def test_index_has_no_text_and_matches_snapshot_hashes(index):
    assert all(set(v) == {"domain", "sha256", "chars"} for v in index["chunks"].values())
    assert len(index["chunks"]) == 858
    assert index["snapshot_run_id"] == p5.SNAPSHOT_RUN_ID
    if not p5.SNAPSHOT_PATH.exists():
        pytest.skip("snapshot artifact not present (eval/artifacts is not versioned)")
    snap = json.loads(p5.SNAPSHOT_PATH.read_text(encoding="utf-8"))
    assert p5.index_vs_snapshot_errors(index, snap) == []


def test_index_vs_snapshot_detects_a_change(index):
    snap = {"domains": {d: {"chunk_content_sha256": h, "chunks": sum(1 for c in index["chunks"].values() if c["domain"] == d)}
                        for d, h in index["domain_chunk_content_sha256"].items()}}
    assert p5.index_vs_snapshot_errors(index, snap) == []
    snap["domains"]["Computer Networks"]["chunk_content_sha256"] = "f" * 64
    assert _err(p5.index_vs_snapshot_errors(index, snap), "Computer Networks")


def test_snapshot_hash_matches_aura_snapshot_formula():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_snap", p5.REPO_ROOT / "scripts" / "aura_snapshot.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    rows = [("b", "two"), ("a", "one")]
    assert p5.snapshot_chunk_hash(rows) == mod._sha([f"{i}|{c}" for i, c in sorted(rows)])


def test_build_chunk_index_refuses_a_mismatched_graph():
    rows = [{"id": "c1", "domain": "Deep Learning", "content": "x"}]
    good = {"domains": {"Deep Learning": {"chunk_content_sha256": p5.snapshot_chunk_hash([("c1", "x")]), "chunks": 1}}}
    idx = p5.build_chunk_index(rows, [{"id": "dl-a", "domain": "Deep Learning"}], good)
    assert idx["chunks"]["c1"]["sha256"] == hashlib.sha256(b"x").hexdigest()
    bad = {"domains": {"Deep Learning": {"chunk_content_sha256": "0" * 64, "chunks": 1}}}
    with pytest.raises(RuntimeError, match="refusing"):
        p5.build_chunk_index(rows, [], bad)


def test_export_queries_are_read_only():
    from eval.calibrate_retrieval_gate import ReadOnlyConnection

    for q in (p5.Q_EXPORT_CHUNKS, p5.Q_EXPORT_CONCEPTS, p5.Q_GOLD_CONTENT):
        ReadOnlyConnection.check_read_only(q)


# -- dedup and verbatim guards --------------------------------------------- #

def _fake_encode(texts):
    vocab = ["tcp", "window", "qubit", "gate", "page", "lock", "dna", "the"]
    out = []
    for t in texts:
        v = [float(t.lower().count(w)) + 1e-3 for w in vocab]
        n = sum(x * x for x in v) ** 0.5
        out.append([x / n for x in v])
    return out


def test_dedup_guard_rejects_near_duplicates():
    draft = [{"qid": "p5:net:r:01", "user_input": "How does the TCP window grow?"},
             {"qid": "p5:qc:r:01", "user_input": "What does a qubit gate do?"}]
    refs = [("router:net:1", "How does the TCP window grow?"), ("router:db:1", "What is a page lock?")]
    recs = p5.dedup_records(draft, refs, _fake_encode)
    assert recs["p5:net:r:01"]["nearest_qid"] == "router:net:1" and recs["p5:net:r:01"]["cosine"] == pytest.approx(1.0)
    draft[0]["dedup"], draft[1]["dedup"] = recs["p5:net:r:01"], recs["p5:qc:r:01"]
    errs = p5.dedup_errors(draft)
    assert _err(errs, "p5:net:r:01: cosine") and not _err(errs, "p5:qc:r:01: cosine")


@pytest.mark.parametrize("cos,rejected", [(0.75, True), (0.7499, False)])
def test_dedup_threshold_is_inclusive(cos, rejected):
    it = {"qid": "p5:dl:r:01", "dedup": {"cosine": cos, "nearest_qid": "router:dl:1",
                                        "difflib_ratio": 0.1, "difflib_nearest_qid": "router:dl:1"}}
    assert bool(p5.dedup_errors([it])) is rejected


def test_reference_texts_cover_all_prior_items():
    refs = p5.reference_texts()
    assert sum(q.startswith("router:") for q, _ in refs) == 350
    assert sum(q.startswith("ragas:") for q, _ in refs) == 5 * 10 + 2 * 20
    assert len({q for q, _ in refs}) == len(refs)


def test_shared_ngram():
    assert p5.shared_ngram("the quick brown fox jumps", "a quick brown fox sleeps") == 3
    assert p5.shared_ngram("nothing shared", "at all here") == 0
    assert p5.shared_ngram("Slow start, ironically, grows FAST", "slow start ironically grows fast") == 5


def test_verbatim_copy_is_rejected(items, index):
    it = _first(items, group="retrieve", domain="net")
    text = "one two three four five six seven"
    it["user_input"] = "Please explain " + text
    gold = {c: text for c in it["gold_chunk_ids"]}
    for c in it["gold_chunk_ids"]:
        it["gold_chunk_sha256"][c] = p5.sha256_text(text)
    rep = p5.validate([it], {**index, "chunks": {**index["chunks"], **{c: {"domain": "Computer Networks",
                      "sha256": p5.sha256_text(text), "chars": len(text)} for c in it["gold_chunk_ids"]}}},
                      seed=42, gold_text=gold)
    assert _err(rep, "verbatim copy")
