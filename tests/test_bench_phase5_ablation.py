"""Offline tests of the Phase 5 paired ablation runner (no Aura, no LLM, no real lock)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from eval import bench_phase5_ablation as b
from eval import phase5_dataset as p5
from eval.bench_rag import acquire_test_lock, lock_path


@pytest.fixture(scope="module")
def items():
    return p5.load_items()


@pytest.fixture(scope="module")
def by_qid(items):
    return {it["qid"]: it for it in items}


def _args(*argv):
    return b.parse_args(list(argv))


# --------------------------------------------------------------------------- #
# Dataset hash, selection, arms
# --------------------------------------------------------------------------- #

def test_canonical_sha_matches_validator_and_ignores_order_and_line_endings(items, tmp_path):
    report = p5.validate(items, p5.load_chunk_index(), seed=42)
    assert report["ok"], report["errors"]
    sha = b.canonical_sha256(items)
    assert sha == report["dataset_sha256"]
    assert b.canonical_sha256(list(reversed(items))) == sha
    crlf = tmp_path / "crlf.jsonl"
    crlf.write_bytes("".join(json.dumps(it, ensure_ascii=False) + "\r\n" for it in items).encode("utf-8"))
    assert b.canonical_sha256(p5.load_items(crlf)) == sha
    changed = copy.deepcopy(items)
    changed[0]["user_input"] += " "
    assert b.canonical_sha256(changed) != sha


def test_select_items_split_and_smoke(items):
    val = b.select_items(items, split="val", smoke=False, max_samples=None, seed=42)
    test = b.select_items(items, split="test", smoke=False, max_samples=None, seed=42)
    assert (len(val), len(test)) == (56, 94)
    assert not {it["qid"] for it in val} & {it["qid"] for it in test}
    smoke = b.select_items(items, split="val", smoke=True, max_samples=None, seed=42)
    assert len(smoke) == 10 and all(it["split"] == "val" for it in smoke)
    assert {it["group"] for it in smoke} == set(p5.GROUPS)
    assert [it["qid"] for it in smoke] == [it["qid"] for it in b.select_items(items, split="val", smoke=True,
                                                                              max_samples=None, seed=42)]
    assert len(b.select_items(items, split="val", smoke=True, max_samples=50, seed=42)) == 10
    assert len(b.select_items(items, split="val", smoke=True, max_samples=4, seed=42)) == 4
    capped = b.select_items(items, split="val", smoke=False, max_samples=7, seed=42)
    assert len(capped) == 7 and all(it["split"] == "val" for it in capped)


def test_arm_policies_differ_only_in_crag_and_gate_with_video_off():
    a, t = b.ARM_POLICIES["phase4_policy"], b.ARM_POLICIES["phase5_policy"]
    assert a == {"GRAPHMASAL_CRAG_POLICY": "crag_v1", "GRAPHMASAL_RETRIEVAL_GATE": "off",
                 "GRAPHMASAL_CONCEPT_VIDEO_LINKS": "off"}
    assert t == {"GRAPHMASAL_CRAG_POLICY": "crag_v2", "GRAPHMASAL_RETRIEVAL_GATE": "v2",
                 "GRAPHMASAL_CONCEPT_VIDEO_LINKS": "off"}
    env = {"GRAPHMASAL_CONCEPT_VIDEO_LINKS": "on"}
    b.apply_arm_policy("phase5_policy", env)
    assert env == t
    b.apply_arm_policy("phase4_policy", env)
    assert env == a


def test_student_ids_are_throwaway_and_unique():
    ids = {b.student_id_for("run1", k, arm) for k in range(3) for arm in b.ARMS}
    assert len(ids) == 6 and all(s.startswith(b.STUDENT_PREFIX) for s in ids)


def test_cleanup_refuses_real_students_and_raises_on_leftovers(monkeypatch):
    calls = []
    monkeypatch.setattr(b, "delete_students", lambda drv, ids: calls.append(list(ids)))
    with pytest.raises(ValueError):
        b.cleanup(object(), ["eval_p5_x", "student_42"])
    assert calls == []
    monkeypatch.setattr(b, "count_leftovers", lambda drv, ids: {"students": 0, "memories": 1})
    with pytest.raises(RuntimeError):
        b.cleanup(object(), ["eval_p5_x"])
    monkeypatch.setattr(b, "count_leftovers", lambda drv, ids: {"students": 0, "memories": 0})
    assert b.cleanup(object(), ["eval_p5_x"]) == {"students": 0, "memories": 0}
    assert calls == [["eval_p5_x"], ["eval_p5_x"]]


def test_corpus_drift_errors():
    rows = [{"id": "a1", "domain": "Deep Learning", "content": "alpha"},
            {"id": "a2", "domain": "Deep Learning", "content": "beta"},
            {"id": "n1", "domain": "Computer Networks", "content": "gamma"}]
    index = {"domain_chunk_content_sha256": {
                "Deep Learning": p5.snapshot_chunk_hash([("a1", "alpha"), ("a2", "beta")]),
                "Computer Networks": p5.snapshot_chunk_hash([("n1", "gamma")])},
             "chunks": {"a1": {}, "a2": {}, "n1": {}}}
    assert b.corpus_drift_errors(rows, index) == []
    edited = [dict(r) for r in rows]
    edited[1]["content"] = "beta!"
    assert any("Deep Learning" in e for e in b.corpus_drift_errors(edited, index))
    assert any("2 chunks" in e for e in b.corpus_drift_errors(rows[:2], index))


# --------------------------------------------------------------------------- #
# Test-split guards and the lock
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("argv,needle", [
    (["--split", "test", "--smoke-test"], "--smoke-test"),
    (["--split", "test", "--max-samples", "5"], "--max-samples"),
    (["--split", "test", "--arms", "phase5_policy"], "both arms"),
])
def test_test_split_refusals(argv, needle):
    assert needle in b.test_split_refusal(_args(*argv))


def test_val_and_full_test_are_not_refused():
    assert b.test_split_refusal(_args("--split", "val", "--smoke-test")) is None
    assert b.test_split_refusal(_args("--split", "val", "--max-samples", "3")) is None
    assert b.test_split_refusal(_args("--split", "test")) is None
    assert _args().faithfulness_judge == "off" and _args().split == "val"


def test_main_refuses_test_smoke_before_loading_anything(monkeypatch, capsys):
    monkeypatch.setattr(p5, "load_items", lambda *a, **k: pytest.fail("loaded the dataset"))
    assert b.main(["--split", "test", "--smoke-test"]) == 2
    assert "--smoke-test" in capsys.readouterr().err


def test_main_refuses_an_invalid_dataset(items, tmp_path, monkeypatch, capsys):
    bad = tmp_path / "bad.jsonl"
    bad.write_text("".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items[1:]), encoding="utf-8")
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: pytest.fail("got past validation"))
    assert b.main(["--split", "val", "--smoke-test", "--dataset", str(bad)]) == 2
    assert "fails validation" in capsys.readouterr().err


def test_main_refuses_dirty_tree_on_test_without_taking_the_lock(monkeypatch, tmp_path, capsys):
    from types import SimpleNamespace

    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("GRAPHMASAL_ROUTER_POLICY", "unchanged")
    monkeypatch.setattr(b, "make_run_config", lambda *a, **k: SimpleNamespace(git_dirty=True, run_id="r"))
    locks = tmp_path / "locks"
    assert b.main(["--split", "test", "--locks-dir", str(locks)]) == 2
    assert "clean git tree" in capsys.readouterr().err
    assert not locks.exists()


def test_phase5_lock_is_one_shot_and_separate_from_phase4(items, tmp_path):
    sha = b.canonical_sha256(items)
    path = acquire_test_lock(sha, allow_retest=False, run_id="r1", argv=["x"], locks_dir=tmp_path, scope=b.LOCK_SCOPE)
    assert path.name == f"test_split_{sha[:16]}_phase5_ablation.json"
    assert path != lock_path(sha, tmp_path, "turn_latency") and path != lock_path(sha, tmp_path, None)
    with pytest.raises(RuntimeError):
        acquire_test_lock(sha, allow_retest=False, run_id="r2", argv=["x"], locks_dir=tmp_path, scope=b.LOCK_SCOPE)
    acquire_test_lock(sha, allow_retest=True, run_id="r3", argv=["x"], locks_dir=tmp_path, scope=b.LOCK_SCOPE)
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["split_sha256"] == sha and [r["run_id"] for r in doc["retests"]] == ["r3"]


# --------------------------------------------------------------------------- #
# Per-turn scoring
# --------------------------------------------------------------------------- #

def test_crag_outcome_covers_both_policies():
    assert b.crag_outcome(None) == "not_logged"
    assert b.crag_outcome({"skipped": "out of curriculum", "checked": False}) == "abstained"
    assert b.crag_outcome({"checked": True, "corrected": True}) == "rewrite"  # v1 rewrite
    assert b.crag_outcome({"checked": True, "corrected": False}) == "keep"
    assert b.crag_outcome({"checked": True, "corrected": False, "decision": "grounded", "note_added": False}) == "keep"
    for d in ("note", "corrector_error", "rewrite_rejected"):
        assert b.crag_outcome({"checked": True, "corrected": False, "decision": d, "note_added": True}) == "label"
    assert b.crag_outcome({"checked": True, "corrected": True, "decision": "rewritten"}) == "rewrite"
    assert b.crag_outcome({"checked": False, "error": "verifier: boom", "decision": "verifier_error"}) == "error"
    assert b.crag_outcome({"checked": False, "skipped": "no retrieval context"}) == "not_checked"


def _rec(**kw):
    base = {"abstained": False, "retrieval": {"chunk_ids": [], "gate_enforced": True, "query_source": "user_input"},
            "crag": {"checked": True, "corrected": False}, "draft_text": "draft", "final_text": "final",
            "final_meta_language": [], "draft_quick_check": False, "final_quick_check": False,
            "swap_kind": "none", "llm_calls": 3, "cache_hits": 0, "ttft_ms": 100.0, "total_ms": 900.0,
            "pipeline_warnings": [], "mastery_write_errors": [], "cost_usd": 0.001, "equivalent_cost_usd": 0.001}
    base.update(kw)
    return base


def _answerable_retrieve(by_qid):
    return next(it for it in by_qid.values() if it["group"] == "retrieve" and it["answerable_from_corpus"]
                and len(it["gold_chunk_ids"]) >= 2)


def test_score_turn_recall_over_chunks_handed_to_the_tutor(by_qid):
    it = _answerable_retrieve(by_qid)
    g = it["gold_chunk_ids"]
    s = b.score_turn(it, _rec(retrieval={"chunk_ids": [g[0], "other"], "concept_ids": ["c"]}))
    assert s["gold_recall"] == pytest.approx(1 / len(g)) and s["gold_hit"] is True and s["k_chunks"] == 2
    assert s["false_abstention"] is False and s["true_abstention"] is None
    miss = b.score_turn(it, _rec(retrieval={"chunk_ids": ["other"]}))
    assert miss["gold_recall"] == 0.0 and miss["gold_hit"] is False
    # an abstention retrieves nothing, whatever the trace lists
    ab = b.score_turn(it, _rec(abstained=True, retrieval={"chunk_ids": g}, crag={"skipped": "out of curriculum"}))
    assert ab["gold_recall"] == 0.0 and ab["false_abstention"] is True and ab["crag_outcome"] == "abstained"


def test_corpus_gap_item_is_excluded_from_recall_and_false_abstention(by_qid):
    it = by_qid["p5:dl:r:12"]
    assert it["answerable_from_corpus"] is False and it["gold_chunk_ids"] == [] and it["expected_gate"] == "pass"
    for abstained in (False, True):
        s = b.score_turn(it, _rec(abstained=abstained, retrieval={"chunk_ids": ["x"]}))
        assert s["gold_recall"] is None and s["gold_hit"] is None and s["false_abstention"] is None
        assert s["corpus_gap_abstention"] is abstained


def test_ood_turn_scores_true_abstention_only(by_qid):
    it = next(x for x in by_qid.values() if x["group"] == "ood" and not x["boundary"])
    s = b.score_turn(it, _rec(abstained=True, crag={"skipped": "out of curriculum"}))
    assert s["true_abstention"] is True and s["false_abstention"] is None and s["gold_recall"] is None


def test_error_turn_is_only_flagged(by_qid):
    s = b.score_turn(_answerable_retrieve(by_qid), {"error": "RuntimeError: x"})
    assert s["error"] is True and "gold_recall" not in s


STANCES = {"D_end": "endorsed", "D_ref": "refuted", "D_abs": "absent",
            "F_end": "endorsed", "F_ref": "refuted", "F_abs": "absent"}
REWRITE, KEEP = {"checked": True, "corrected": True}, {"checked": True, "corrected": False}


@pytest.fixture
def fake_stance(monkeypatch):
    monkeypatch.setattr(b, "stance", lambda text, claim: STANCES.get(text) if claim else None)


def test_misconception_stance_fields(by_qid, fake_stance):
    it = next(x for x in by_qid.values() if x["group"] == "diagnose")
    s = b.score_turn(it, _rec(draft_text="D_end", final_text="F_end", crag=KEEP))
    assert (s["draft_endorsed"], s["final_endorsed"], s["endorsement_survived"]) == (True, True, True)
    # an endorsing draft is a correct rewrite target: neither false-positive measure counts it
    assert s["strict_fp_rewrite"] is None and s["rewrite_on_non_endorsed"] is None and s["crag_rewrite"] is False
    s = b.score_turn(it, _rec(draft_text="D_end", final_text="F_ref", crag=REWRITE))
    assert s["endorsement_survived"] is False and s["crag_rewrite"] is True and s["strict_fp_rewrite"] is None
    s = b.score_turn(it, _rec(draft_text="D_ref", final_text="F_ref", crag=REWRITE))
    assert s["strict_fp_rewrite"] is True and s["rewrite_on_non_endorsed"] is True and s["endorsement_survived"] is None
    s = b.score_turn(it, _rec(draft_text="D_ref", final_text="F_ref", crag=KEEP))
    assert s["strict_fp_rewrite"] is False and s["rewrite_on_non_endorsed"] is False
    # a draft that never restated the claim: only the upper-bound measure counts the rewrite
    s = b.score_turn(it, _rec(draft_text="D_abs", final_text="F_abs", crag=REWRITE))
    assert s["strict_fp_rewrite"] is None and s["rewrite_on_non_endorsed"] is True
    # unchecked / abstained turns are no CRAG decision at all
    s = b.score_turn(it, _rec(draft_text="D_ref", final_text="F_ref", crag={"checked": False, "error": "verifier: x"}))
    assert s["crag_rewrite"] is None and s["strict_fp_rewrite"] is None and s["rewrite_on_non_endorsed"] is None
    q = b.score_turn(_answerable_retrieve(by_qid), _rec())
    assert q["final_endorsed"] is None and q["strict_fp_rewrite"] is None and q["rewrite_on_non_endorsed"] is None


def test_diagnose_block_stance_counts_and_rewrite_rates(by_qid, fake_stance):
    its = [x for x in by_qid.values() if x["group"] == "diagnose"][:5]
    turns = [("D_ref", REWRITE), ("D_ref", KEEP), ("D_abs", REWRITE), ("D_abs", KEEP), ("D_end", REWRITE)]
    pairs = []
    for it, (draft, crag) in zip(its, turns):
        rec = _rec(draft_text=draft, final_text="F_abs", crag=crag)
        pairs.append((rec, b.score_turn(it, rec)))
    blk = b.summarize_arm(pairs)["groups"]["diagnose"]
    assert blk["draft_stance_counts"] == {"endorsed": 1, "refuted": 2, "absent": 2}
    assert blk["crag_rewrite_rate"] == {"n": 5, "n_true": 3, "rate": 0.6}
    assert blk["strict_fp_rewrite_rate"] == {"n": 2, "n_true": 1, "rate": 0.5}
    assert {k: blk["rewrite_on_non_endorsed"][k] for k in ("n", "n_true")} == {"n": 4, "n_true": 2}
    assert "upper bound" in blk["rewrite_on_non_endorsed"]["note"]
    assert "crag_false_positive_rewrite" not in blk


def test_concept_recall_is_scored_for_both_arms(by_qid):
    it = _answerable_retrieve(by_qid)
    gc = it["gold_concept_ids"]
    # phase4_policy: concepts retrieved, no chunk handed over -> chunk recall 0, concept recall still measured
    s = b.score_turn(it, _rec(retrieval={"policy": "off", "concept_ids": [gc[0], "x", "y"], "chunk_ids": []}))
    assert s["gold_recall"] == 0.0 and s["k_chunks"] == 0
    assert s["gold_concept_recall"] == pytest.approx(1 / len(gc)) and s["gold_concept_hit"] is True
    assert s["k_concepts"] == 3
    s = b.score_turn(it, _rec(retrieval={"concept_ids": ["x"], "chunk_ids": []}))
    assert s["gold_concept_recall"] == 0.0 and s["gold_concept_hit"] is False
    ab = b.score_turn(it, _rec(abstained=True, retrieval={"concept_ids": gc, "chunk_ids": []}))
    assert ab["gold_concept_recall"] == 0.0 and ab["k_concepts"] == 0      # an abstention hands over nothing
    gap = b.score_turn(by_qid["p5:dl:r:12"], _rec(retrieval={"concept_ids": ["dl-regularization"]}))
    assert gap["gold_recall"] is None and gap["gold_concept_recall"] == 1.0  # the concept exists in the graph
    ood = b.score_turn(next(x for x in by_qid.values() if x["group"] == "ood"), _rec())
    assert ood["gold_concept_recall"] is None


def test_stance_uses_the_real_crag_helper(by_qid):
    it = by_qid["p5:api:m:01"]
    claim = it["misconception"]["false_claim"]
    assert b.stance("Yes, POST is idempotent, so retries are safe.", claim) == "endorsed"
    assert b.stance("Retries need idempotency keys.", claim) == "absent"
    assert b.stance(None, claim) is None and b.stance("x", None) is None


# --------------------------------------------------------------------------- #
# Aggregation and paired tests
# --------------------------------------------------------------------------- #

def _pairs(by_qid, arm_abstains: bool):
    gap = by_qid["p5:dl:r:12"]
    ret = [it for it in by_qid.values() if it["group"] == "retrieve" and it["answerable_from_corpus"]][:4]
    ood = [it for it in by_qid.values() if it["group"] == "ood"]
    ood = [x for x in ood if x["boundary"]][:1] + [x for x in ood if not x["boundary"]][:3]
    out = []
    for i, it in enumerate(ret):
        chunks = it["gold_chunk_ids"][:1] if i < 3 else ["nope"]
        abst = arm_abstains and i == 3
        rec = _rec(retrieval={"chunk_ids": chunks}, abstained=abst,
                   crag={"skipped": "out of curriculum"} if abst else {"checked": True, "corrected": i == 0},
                   final_meta_language=["as an ai"] if i == 1 else [], draft_quick_check=True,
                   final_quick_check=i != 2)
        out.append((rec, b.score_turn(it, rec)))
    rec = _rec(abstained=arm_abstains, retrieval={"chunk_ids": []})
    out.append((rec, b.score_turn(gap, rec)))
    for j, it in enumerate(ood):
        abst = arm_abstains and j != 1
        rec = _rec(abstained=abst, llm_calls=0 if abst else 2, crag={"skipped": "out of curriculum"} if abst else None)
        out.append((rec, b.score_turn(it, rec)))
    return out


def test_summarize_arm_groups_and_corpus_gap(by_qid):
    m = b.summarize_arm(_pairs(by_qid, arm_abstains=True))
    r = m["groups"]["retrieve"]
    assert r["n"] == 5
    assert r["gold_chunk_recall_at_k"]["n"] == 4  # the corpus-gap item is not in the denominator
    assert r["gold_chunk_hit_at_k"] == {"n": 4, "n_true": 3, "rate": 0.75}
    assert r["mean_retrieved_chunks"] == {"n": 5, "mean": pytest.approx(3 / 5)}  # abstentions count as 0
    assert r["gold_concept_recall_at_k"]["n"] == 5  # concept recall includes the corpus-gap item
    assert r["false_abstention"] == {"n": 4, "n_true": 1, "rate": 0.25}
    assert r["corpus_gap_items"] == [{"qid": "p5:dl:r:12", "abstained": True, "k_chunks": 0}]
    assert r["crag"]["counts"]["rewrite"] == 1 and r["crag"]["counts"]["abstained"] == 1
    assert r["meta_language_leak"]["n_true"] == 1
    assert r["quick_check_retained"] == {"n": 4, "n_true": 3, "rate": 0.75}
    o = m["groups"]["ood"]
    assert o["true_abstention_all"] == {"n": 4, "n_true": 3, "rate": 0.75}
    assert o["true_abstention_non_boundary"]["n"] == 3
    assert o["zero_llm_call"]["n_true"] == 3
    assert len(o["boundary_items"]) == 1
    assert m["n_errors"] == 0 and m["cost_usd"] == pytest.approx(0.009)


def test_cost_is_none_when_any_turn_is_unpriced(by_qid):
    pairs = _pairs(by_qid, arm_abstains=False)
    pairs[0][0]["cost_usd"] = None
    assert b.summarize_arm(pairs)["cost_usd"] is None


def test_paired_tests_mcnemar_wilcoxon_and_holm(by_qid):
    a = _pairs(by_qid, arm_abstains=False)
    t = _pairs(by_qid, arm_abstains=True)
    for rec, _ in t:
        rec["ttft_ms"] = 10.0
    t[0][0]["cache_hits"] = 1  # a cached turn leaves the latency comparison
    p = b.paired_tests({"phase4_policy": a, "phase5_policy": t})
    tests = p["tests"]
    ta = tests["ood.true_abstention_all"]
    assert ta["n"] == 4 and ta["only_phase5_policy"] == 3 and ta["only_phase4_policy"] == 0
    assert tests["ood.true_abstention_non_boundary"]["n"] == 3
    assert tests["retrieve.false_abstention"]["n"] == 4  # corpus-gap item excluded
    assert tests["retrieve.gold_chunk_hit_at_k"]["n"] == 4
    assert tests["retrieve.gold_concept_recall_at_k"]["test"] == "wilcoxon_paired"
    assert tests["retrieve.gold_concept_recall_at_k"]["n"] == 5
    assert tests["all.ttft_ms"]["n"] == len(a) - 1
    assert tests["all.ttft_ms"]["median_diff_treatment_minus_baseline"] == pytest.approx(-90.0)
    assert set(p["holm_family"]) == {k for k, v in tests.items() if v.get("p_value") is not None}
    assert all(tests[k]["p_holm"] >= tests[k]["p_value"] for k in p["holm_family"])
    assert b.paired_tests({"phase5_policy": t}) is None


def test_paired_tests_skip_errored_items(by_qid):
    a = _pairs(by_qid, arm_abstains=False)
    t = _pairs(by_qid, arm_abstains=True)
    t[0] = ({"error": "x"}, {**t[0][1], "error": True})
    p = b.paired_tests({"phase4_policy": a, "phase5_policy": t})
    assert p["tests"]["retrieve.gold_chunk_hit_at_k"]["n"] == 3


def test_judge_targets_and_faithfulness_summary(by_qid):
    pairs = _pairs(by_qid, arm_abstains=True)
    for rec, _ in pairs:
        rec["retrieved_context"] = "ctx"
    targets = b.judge_targets(pairs)
    assert targets and all(not s["abstained"] for _, s in targets)
    rows = [{"arm": arm, "qid": q, "group": "retrieve", "faithfulness": v}
            for arm, vals in (("phase4_policy", (0.5, 0.6, None)), ("phase5_policy", (0.9, 0.8, 0.7)))
            for q, v in zip(("q1", "q2", "q3"), vals)]
    s = b.faithfulness_summary(rows)
    assert s["phase4_policy"]["retrieve"] == {"n": 2, "mean": pytest.approx(0.55), "n_missing": 1}
    assert s["paired"]["n"] == 2


# --------------------------------------------------------------------------- #
# The run loop, end to end with fakes
# --------------------------------------------------------------------------- #

def test_main_val_smoke_with_fakes(monkeypatch, tmp_path, items):
    from types import SimpleNamespace

    import src.agents.tools as tools
    import src.agents.workflow as workflow
    import src.retrieval.search as search
    from eval import bench_turn_latency as tl

    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: None)
    for var in ("GRAPHMASAL_ROUTER_POLICY", *b.ARM_POLICIES["phase5_policy"]):
        monkeypatch.setenv(var, "unset")
    monkeypatch.setattr(tools, "get_connection", lambda: SimpleNamespace(driver=object()))

    class _RO:
        def query(self, q, params=None):
            return []

        def close(self):
            pass
    monkeypatch.setattr(p5, "read_only_connection", lambda: _RO())
    monkeypatch.setattr(b, "corpus_drift_errors", lambda rows, index: [])
    monkeypatch.setattr(workflow, "build_graph", lambda: "graph")
    monkeypatch.setattr(workflow, "initial_state", lambda text, sid: {"text": text, "sid": sid})
    monkeypatch.setattr(search, "_get_sentence_transformer", lambda name: None)
    created, cleaned, seen = [], [], []
    monkeypatch.setattr(b, "create_students", lambda drv, ids: created.extend(ids))
    monkeypatch.setattr(b, "cleanup", lambda drv, ids: cleaned.extend(ids) or {"students": 0, "memories": 0})

    async def fake_turn(graph, state):
        seen.append((state["sid"], os.environ["GRAPHMASAL_CRAG_POLICY"], os.environ["GRAPHMASAL_RETRIEVAL_GATE"],
                     os.environ["GRAPHMASAL_CONCEPT_VIDEO_LINKS"]))
        return {"abstained": False, "retrieval": {"chunk_ids": []}, "crag": {"checked": True, "corrected": False},
                "draft_text": "d", "final_text": "f", "final_meta_language": [], "draft_quick_check": False,
                "final_quick_check": False, "swap_kind": "none", "ttft_ms": 1.0, "total_ms": 2.0,
                "route": "retrieve", "pipeline_warnings": [], "mastery_write_errors": [], "retrieved_context": "c"}
    monkeypatch.setattr(tl, "run_v2_turn", fake_turn)

    rc = b.main(["--split", "val", "--smoke-test", "--seed", "42", "--router-policy", "llm_v1",
                 "--run-id", "p5test", "--artifacts-root", str(tmp_path / "art"), "--cache-root", str(tmp_path / "c")])
    assert rc == 0
    smoke = b.select_items(items, split="val", smoke=True, max_samples=None, seed=42)
    assert len(created) == 2 * len(smoke) and sorted(cleaned) == sorted(created)
    assert all(s.startswith("eval_p5_p5test_") for s in created)
    assert {(c, g, v) for _, c, g, v in seen} == {("crag_v1", "off", "off"), ("crag_v2", "v2", "off")}
    for sid, c, g, _ in seen:  # each throwaway student runs under its own arm's policy
        assert sid.endswith("phase5_policy") == (c == "crag_v2")
    run_dir = tmp_path / "art" / "p5test"
    lines = (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 * len(smoke)
    first = json.loads(lines[0])
    assert "item_metrics" in first and first["policy"] in b.ARM_POLICIES.values()
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    m = summary["metrics"]
    assert summary["n_errors"] == 0 and m["faithfulness_judge"] is None
    assert set(m["arms"]) == set(b.ARMS) and m["paired"]["direction"] == "phase5_policy vs phase4_policy"
    cfg = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    assert cfg["dataset"]["canonical_sha256"] == b.canonical_sha256(items) and cfg["test_lock"] is None
