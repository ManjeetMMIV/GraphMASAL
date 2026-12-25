"""The plan-chat scenario bench's pure parts: dataset validation, selection, arms, and the per-turn checks."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from eval import bench_chat_scenarios as b
from eval.config import SMOKE_TEST_MAX_SAMPLES

DOC = b.DEFAULT_DOCUMENT
PLAN = [(f"{DOC}::quantum-bits", "Quantum Bits"), (f"{DOC}::quantum-computation", "Quantum Computation"),
        (f"{DOC}::quantum-circuits", "Quantum Circuits")]
PLAN_NAMES = [n for _, n in PLAN]
CATALOG = [*PLAN_NAMES, "TCP Connection Management and Handshakes", "Qubits, State Vectors, and Quantum Superposition"]
MATERIALS = {"documents": [DOC], "domains": []}


def test_the_committed_dataset_is_valid_and_s1_is_the_live_replay():
    scenarios = b.load_scenarios()
    assert [s["sid"] for s in scenarios] == ["S1", "S2", "S3", "S4", "S5", "S6"]
    s1 = scenarios[0]["turns"]
    assert [t["user"] for t in s1][0] == "Let's begin" and s1[-1]["user"] == "ok next"
    assert [t.get("expect_off_material", False) for t in scenarios[2]["turns"]] == [False, True, False]


@pytest.mark.parametrize("lines,match", [
    (['{"sid": "A", "turns": [{"user": "hi"}]}', '{"sid": "A", "turns": [{"user": "hi"}]}'], "duplicate"),
    (['{"sid": "A", "turns": []}'], "non-empty"),
    (['{"sid": "A", "turns": [{"user": "  "}]}'], "non-empty"),
    (['{"turns": [{"user": "hi"}]}'], "missing"),
])
def test_invalid_scenarios_are_refused(tmp_path, lines, match):
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join(lines), encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        b.load_scenarios(p)


def test_the_smoke_test_keeps_whole_scenarios_within_the_turn_budget():
    scenarios = b.load_scenarios()
    smoke = b.select_scenarios(scenarios, smoke=True, max_samples=None, n_arms=2)
    assert [s["sid"] for s in smoke] == ["S1"]
    assert sum(len(s["turns"]) for s in smoke) * 2 <= SMOKE_TEST_MAX_SAMPLES
    assert len(b.select_scenarios(scenarios, smoke=False, max_samples=2, n_arms=2)) == 2
    assert len(b.select_scenarios(scenarios, smoke=False, max_samples=None, n_arms=2)) == 6


def test_arms_set_every_policy_flag_and_students_are_throwaway():
    env: dict = {}
    assert b.apply_arm_policy("plan_v1", env)["GRAPHMASAL_PLAN_CHAT_POLICY"] == "v1"
    assert env["GRAPHMASAL_CRAG_POLICY"] == "crag_v1" and env["GRAPHMASAL_RETRIEVAL_GATE"] == "off"
    b.apply_arm_policy("plan_v2", env)
    assert env == b.ARM_POLICIES["plan_v2"] and env["GRAPHMASAL_CONCEPT_VIDEO_LINKS"] == "on"
    assert b.student_id_for("r1", "S1", "plan_v2").startswith(b.STUDENT_PREFIX)
    assert b.cache_namespace("plan_v1") != b.cache_namespace("plan_v2")


def test_cleanup_refuses_real_students_and_raises_on_leftovers():
    with pytest.raises(ValueError, match="non-throwaway"):
        b.cleanup(SimpleNamespace(query=lambda *a: []), ["s01"])
    calls = []

    def query(q, p=None):
        calls.append(q)
        return [{"students": 0, "memories": 0}] if q == b.Q_COUNT_LEFTOVERS else []

    assert b.cleanup(SimpleNamespace(query=query), ["eval_chat_x"]) == {"students": 0, "memories": 0}
    assert calls == [b.Q_DELETE_STUDENT, b.Q_COUNT_LEFTOVERS]
    left = SimpleNamespace(query=lambda q, p=None: [{"students": 1, "memories": 0}] if q == b.Q_COUNT_LEFTOVERS else [])
    with pytest.raises(RuntimeError, match="cleanup left"):
        b.cleanup(left, ["eval_chat_x"])


def test_the_dataset_hash_ignores_line_order():
    s = b.load_scenarios()
    assert b.canonical_sha256(s) == b.canonical_sha256(list(reversed(s)))


# --------------------------------------------------------------------------- #
# Per-turn checks
# --------------------------------------------------------------------------- #

TCP_REPLY = ("### TCP Connection Management and Handshakes\n\nThe 3-way handshake.\n\n---\n\n"
             "*Quick Check:* What are the steps involved in the TCP 3-way handshake?")
ON_PLAN = ("### Quantum Bits\n\nA qubit is alpha|0> + beta|1>.\n\n---\n\n"
           "*Quick Check:* What do the amplitudes of Quantum Bits tell you?")


def rec(text, **trace):
    return {"final_text": text, "retrieval": trace, "crag": {"checked": True, "corrected": False},
            "turn_meta": {"check_grade": {"ran": True, "recorded": True, "mastery_after": 0.69}}}


def score(r, allowed=("Quantum Bits", "Quantum Computation"), chunk_docs=None, concept_materials=None, **kw):
    return b.score_turn(r, plan_names=PLAN_NAMES, allowed_names=list(allowed), catalog_names=CATALOG,
                        materials=MATERIALS, chunk_docs=chunk_docs or {}, concept_materials=concept_materials or {},
                        **kw)


def test_regression_the_live_tcp_reply_is_off_plan_and_drifts():
    s = score(rec(TCP_REPLY, chunk_ids=[], concept_ids=["net-tcp-connection"]),
              concept_materials={"net-tcp-connection": {"source_document": None, "domain": "Computer Networks"}})
    assert s["off_plan"] == ["TCP Connection Management and Handshakes"] and s["drift"] == s["off_plan"]
    assert s["concepts_outside_materials"] == ["net-tcp-connection"] and s["n_chunks"] == 0
    assert s["quick_check"] and s["crag"] == "keep"


def test_an_on_plan_reply_with_excerpts_from_the_pdf_passes():
    s = score(rec(ON_PLAN, chunk_ids=["c1"], concept_ids=[PLAN[0][0]]), chunk_docs={"c1": DOC},
              concept_materials={PLAN[0][0]: {"source_document": DOC, "domain": None}})
    assert s["named_concepts"] == ["Quantum Bits"] and not s["off_plan"] and not s["drift"]
    assert s["n_chunks"] == 1 and s["chunks_outside_materials"] == [] and s["concepts_outside_materials"] == []
    assert s["graded"] and s["recorded"] and s["mastery_after"] == 0.69


def test_a_plan_concept_that_is_not_current_or_next_is_drift_but_not_off_plan():
    s = score(rec("### Quantum Circuits\n\nGates.\n\n*Quick Check:* What is a gate?"))
    assert s["off_plan"] == [] and s["drift"] == ["Quantum Circuits"]


def test_the_off_material_flag_needs_the_trace_and_the_fixed_note():
    text = "TCP is a transport protocol.\n\n*Parts of this explanation go beyond your course notes.*"
    assert score(rec(text, off_material=True), expect_off_material=True)["off_material_ok"] is True
    assert score(rec("TCP is a transport protocol.", off_material=True), expect_off_material=True)["off_material_ok"] is False
    assert score(rec(text, off_material=True))["off_material_ok"] is None


@pytest.mark.parametrize("crag,outcome", [
    (None, "not_logged"), ({"skipped": "no retrieval context"}, "skipped"), ({"error": "x"}, "error"),
    ({"checked": True, "corrected": True}, "rewrite"), ({"checked": True, "note_added": True}, "label"),
    ({"checked": True}, "keep"), ({"checked": False}, "not_checked")])
def test_crag_outcomes(crag, outcome):
    assert b.crag_outcome(crag) == outcome


def test_current_and_next_skip_mastered_concepts():
    assert b.current_and_next(PLAN, {}, 0.8) == ["Quantum Bits", "Quantum Computation"]
    assert b.current_and_next(PLAN, {PLAN[0][0]: 0.92}, 0.8) == ["Quantum Computation", "Quantum Circuits"]
    assert b.current_and_next(PLAN, {cid: 0.95 for cid, _ in PLAN}, 0.8) == []


def test_summarize_counts_turns_and_uses_only_uncached_latency():
    ok = rec(ON_PLAN, chunk_ids=["c1"])
    rows = [({**ok, "ttft_ms": 100.0, "total_ms": 900.0, "cost_usd": 0.001, "cache_hits": 0},
             score(ok, chunk_docs={"c1": DOC})),
            ({**rec(TCP_REPLY), "ttft_ms": 5.0, "total_ms": 6.0, "cost_usd": 0.0, "cache_hits": 3},
             score(rec(TCP_REPLY))),
            ({"error": "RuntimeError: x", "cost_usd": 0.0}, None)]
    m = b.summarize_arm(rows)
    assert m["n_turns"] == 3 and m["n_errors"] == 1 and m["off_plan_turns"] == {"n": 2, "n_true": 1, "rate": 0.5}
    assert m["turns_with_excerpts"]["n_true"] == 1 and m["mean_chunks"] == 0.5
    assert m["ttft_ms_p50_uncached"] == 100.0 and m["n_uncached_turns"] == 1 and m["cost_usd"] == 0.001
    assert json.dumps(m)  # serialisable
