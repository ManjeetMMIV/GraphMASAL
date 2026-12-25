"""Teacher-dashboard analytics are simple, name-grouped estimates over whatever the enrolled students study
(user decision 2026-12-25): the same topic in different PDFs is one concept, wrong Quick Check answers are
doubts, and the status needs no time window."""
from __future__ import annotations

import pytest

from src.courses import analytics as A

COURSE = {"course_id": "c1"}

# s01's live case (2026-12-25): the course PDF and the student's re-uploaded copy are different documents.
COURSE_DOC = "pdf-qc10th-quantum-computing-a7010b2cf36c"
COPY_DOC = "pdf-qc10th-quantum-computing-1-a7010b2cf36c"


def edge(sid, cid, name, score, at="2026-12-25T09:00:00Z"):
    return {"student_id": sid, "concept_id": cid, "name": name, "score": score, "updated_at": at}


def turn(sid, ts, *, session="s1", misconception=0, affected=(), grade=None, text="q", reply="a"):
    t = {"student_id": sid, "session_id": session, "timestamp": ts, "user_input": text, "final_response": reply,
         "misconception": misconception, "affected_concepts": list(affected)}
    if grade is not None:
        t["turn_meta"] = {"check_grade": grade}
    return t


def wrong(cid):
    return {"answered_check": True, "correct": False, "concept_id": cid}


def _class(student_ids, rows=(), turns=(), sessions=(), names=None):
    return A.class_analytics(course=COURSE, student_ids=student_ids, mastery_rows=rows, names=names or {},
                             sessions=sessions, turns=turns)


def _row(out, sid):
    return next(r for r in out["students"] if r["student_id"] == sid)


# --------------------------------------------------------------------------- #
# Concepts by name
# --------------------------------------------------------------------------- #

def test_concept_key_and_fallback_name():
    assert A.concept_key("Quantum  Bits") == A.concept_key("quantum-bits") == "quantum bits"
    assert A.concept_key("Deutsch's Algorithm") == "deutsch s algorithm"
    assert A.fallback_name(f"{COPY_DOC}::quantum-algorithms") == "Quantum algorithms"
    assert A.fallback_name("semantic-chunking") == "Semantic chunking"
    assert A.concept_key(A.fallback_name(f"{COPY_DOC}::quantum-bits")) == A.concept_key("Quantum Bits")


def test_separator_matches_the_pdf_pipeline():
    from src.ingestion import pdf_pipeline

    assert A.CONCEPT_ID_SEPARATOR == pdf_pipeline.CONCEPT_ID_SEPARATOR


def test_the_same_name_in_two_documents_is_one_concept_and_the_latest_edge_wins():
    rows = [edge("s01", f"{COURSE_DOC}::quantum-bits", "Quantum Bits", 0.3, at="2026-12-24T10:00:00Z"),
            edge("s01", f"{COPY_DOC}::quantum-bits", "Quantum Bits", 0.92, at="2026-12-25T09:30:00Z"),
            edge("s01", "x::gone", None, 0.6)]                      # a concept without a name: its slug
    m = A.student_mastery(rows)["s01"]
    assert set(m) == {"quantum bits", "gone"}
    assert m["quantum bits"]["score"] == 0.92
    assert m["gone"]["name"] == "Gone"
    # Order does not matter: the later edge still wins.
    assert A.student_mastery(reversed(rows))["s01"]["quantum bits"]["score"] == 0.92


# --------------------------------------------------------------------------- #
# Doubts
# --------------------------------------------------------------------------- #

def test_a_doubt_is_a_misconception_or_a_wrong_quick_check_once_per_turn():
    assert A.doubt_of(turn("s", "t", misconception=1, affected=["a"])) == {"kind": "misconception", "concept_ids": ["a"]}
    assert A.doubt_of(turn("s", "t", grade=wrong("b"))) == {"kind": "wrong_answer", "concept_ids": ["b"]}
    assert A.doubt_of(turn("s", "t", grade={"answered_check": True, "correct": True, "concept_id": "b"})) is None
    # The grader ran but the message was not an answer to the check.
    assert A.doubt_of(turn("s", "t", grade={"answered_check": False, "correct": False, "concept_id": None})) is None
    assert A.doubt_of(turn("s", "t")) is None
    both = A.doubt_of(turn("s", "t", misconception=1, affected=["a"], grade=wrong("b")))
    assert both == {"kind": "misconception", "concept_ids": ["a", "b"]}


# --------------------------------------------------------------------------- #
# Status
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("scores,doubts,has_turns,status", [
    ({}, {}, False, "Not started"),
    ({}, {}, True, "On Track"),                                       # chatting, nothing recorded yet
    ({"a": 0.92, "b": 0.3}, {}, True, "Needs Attention"),               # a struggling concept
    ({"a": 0.69}, {"a": 3}, True, "Needs Attention"),                   # 3 doubts, not mastered yet
    ({"a": 0.92}, {"a": 3}, True, "On Track"),                          # ... the flag clears once mastered
    ({"a": 0.69}, {"a": 2}, True, "On Track"),
    ({"a": 0.92, "b": 0.92, "c": 0.92}, {}, True, "Excelling"),
    ({"a": 0.92, "b": 0.92}, {}, True, "On Track"),                     # Excelling needs 3 mastered
    ({"a": 0.92, "b": 0.92, "c": 0.92, "d": 0.6, "e": 0.6, "f": 0.6}, {}, True, "Excelling"),   # average 76%
    ({"a": 0.92, "b": 0.92, "c": 0.92, "d": 0.5, "e": 0.5, "f": 0.5}, {}, True, "On Track"),    # average 71%
])
def test_status_rules(scores, doubts, has_turns, status):
    assert A.student_status(scores, doubts, has_turns)["status"] == status


def test_status_names_the_concepts_behind_the_flag():
    got = A.student_status({"a": 0.2, "b": 0.69}, {"b": 4, "c": 3}, True)
    assert got["status"] == "Needs Attention" and got["attention_keys"] == ["a", "b", "c"]


# --------------------------------------------------------------------------- #
# Class view
# --------------------------------------------------------------------------- #

def _s01_case():
    """The live 2026-12-25 numbers: 3 mastered, 2 struggling, 2 misconceptions + 7 wrong checks."""
    alg = f"{COPY_DOC}::quantum-algorithms"
    rows = [edge("s01", f"{COPY_DOC}::quantum-bits", "Quantum Bits", 0.919),
            edge("s01", f"{COPY_DOC}::quantum-computation", "Quantum Computation", 0.919),
            edge("s01", f"{COPY_DOC}::quantum-circuits", "Quantum Circuits", 0.919),
            edge("s01", alg, "Quantum Algorithms", 0.145),
            edge("s01", f"{COPY_DOC}::quantum-information-theory", "Quantum Information Theory", 0.075)]
    turns = [turn("s01", f"2026-12-25T09:3{i}:00+00:00", grade=wrong(alg)) for i in range(7)]
    turns += [turn("s01", "2026-12-25T09:35:06+00:00", misconception=1, affected=[alg]),
              turn("s01", "2026-12-25T09:53:19+00:00", misconception=1, affected=[alg])]
    turns += [turn("s01", "2026-12-25T09:28:00+00:00")]
    return rows, turns, {alg: "Quantum Algorithms"}


def test_a_student_who_studied_their_own_copy_is_counted():
    rows, turns, names = _s01_case()
    out = _class(["s01"], rows, turns, sessions=[{"session_id": "s1", "student_id": "s01"}], names=names)
    s = _row(out, "s01")
    assert (s["started_count"], s["mastered_count"], s["learning_count"], s["struggling_count"]) == (5, 3, 0, 2)
    assert s["status"] == "Needs Attention" and s["doubts_count"] == 9 and s["sessions_count"] == 1
    assert s["attention_concepts"] == ["Quantum Algorithms", "Quantum Information Theory"]
    assert s["mastery_rate"] == round(100 * (0.919 * 3 + 0.145 + 0.075) / 5)
    assert s["last_active"] == "2026-12-25T09:53:19+00:00"
    assert out["concepts_studied"] == 5 and out["total_doubts"] == 9 and out["at_risk_count"] == 1
    top = out["concept_analytics"][0]
    assert (top["name"], top["struggling_students"], top["doubts"]) == ("Quantum Algorithms", 1, 9)
    assert not out["common_only"] and len(out["concept_analytics"]) == 5          # one student: all concepts
    recent = out["recent_class_doubts"]
    assert recent[0]["timestamp"].startswith("2026-12-25T09:53") and recent[0]["doubt_kind"] == "misconception"
    assert recent[0]["concepts"] == ["Quantum Algorithms"] and "final_response" not in recent[0]
    assert len(recent) == 9                                                   # all 9 doubts fit


def test_a_common_concept_across_different_pdfs_and_only_common_ones_with_two_students():
    rows = [edge("alice", "pdf-book-a::qubits", "Quantum Bits", 0.9),
            edge("alice", "pdf-book-a::only-alice", "Only Alice", 0.2),
            edge("bob", "pdf-book-b::quantum-bits", "quantum bits", 0.3),
            edge("bob", "pdf-book-b::shared", "Shared", 0.9),
            edge("alice", "pdf-book-a::shared", "Shared", 0.9)]
    out = _class(["alice", "bob"], rows)
    assert out["common_only"] and out["concepts_studied"] == 3
    assert [c["name"] for c in out["concept_analytics"]] == ["Quantum Bits", "Shared"]   # struggling first
    qb = out["concept_analytics"][0]
    assert (qb["students"], qb["mastered_students"], qb["struggling_students"], qb["avg_mastery"]) == (2, 1, 1, 60)


def test_a_concept_seen_only_in_doubts_has_no_average_and_class_average_skips_students_without_mastery():
    out = _class(["alice", "bob", "carol"],
                 rows=[edge("alice", "a::x", "X", 0.9)],
                 turns=[turn("alice", "2026-12-20T10:00:00+00:00", grade=wrong("a::y")),
                        turn("bob", "2026-12-20T11:00:00+00:00", grade=wrong("b::y"))],
                 names={"a::y": "Y", "b::y": "Y"})
    assert out["class_avg_mastery"] == 90                     # bob (doubts only) and carol (nothing) skipped
    y = next(c for c in out["concept_analytics"] if c["name"] == "Y")
    assert (y["students"], y["doubts"], y["avg_mastery"]) == (2, 2, None)
    assert _row(out, "carol")["status"] == "Not started"
    assert [r["student_id"] for r in out["students"]][-1] == "carol"   # Not started sorts last


def test_an_empty_course():
    out = _class([])
    assert out["total_students"] == 0 and out["class_avg_mastery"] == 0 and out["students"] == []
    assert out["concept_analytics"] == [] and out["recent_class_doubts"] == []


def test_rows_of_students_outside_the_course_are_ignored():
    out = _class(["alice"], rows=[edge("mallory", "m::x", "X", 0.1)], turns=[turn("mallory", "t", grade=wrong("m::x"))])
    assert out["concepts_studied"] == 0 and out["total_doubts"] == 0


# --------------------------------------------------------------------------- #
# One student
# --------------------------------------------------------------------------- #

def test_student_profile_lists_chats_doubts_and_plan_names():
    rows, turns, names = _s01_case()
    rows.append(edge("s01", "pdf-x::half", "Half Way", 0.69))
    rows.append(edge("bob", "pdf-x::bobs", "Bob's", 0.9))                    # another student's row
    plan = [f"{COPY_DOC}::quantum-bits", f"{COPY_DOC}::gone-concept"]
    sessions = [{"session_id": "s1", "student_id": "s01", "active_plan": plan, "updated_at": "2026-12-25T09:53"},
                {"session_id": "s0", "student_id": "s01", "updated_at": "2026-12-20T10:00"}]
    out = A.student_profile(course=COURSE, student_id="s01", mastery_rows=rows,
                            names={**names, plan[0]: "Quantum Bits"}, sessions=sessions, turns=turns)
    mp = out["mastery_profile"]
    assert [c["name"] for c in mp["mastered"]] == ["Quantum Bits", "Quantum Circuits", "Quantum Computation"]
    assert [c["name"] for c in mp["learning"]] == ["Half Way"]
    assert [c["name"] for c in mp["struggling"]] == ["Quantum Information Theory", "Quantum Algorithms"]
    assert out["status"] == "Needs Attention" and out["doubts_count"] == 9 and out["started_count"] == 6
    assert [s["session_id"] for s in out["sessions"]] == ["s1", "s0"]
    assert out["sessions"][0]["turn_count"] == 10 and out["sessions"][0]["active_plan_names"] == ["Quantum Bits",
                                                                                                    "Gone concept"]
    assert len(out["doubts"]) == 9 and out["doubts"][0]["final_response"] == "a"
    assert len(out["recent_activity"]) == A.RECENT_LIMIT


def test_referenced_concept_ids_come_from_plans_and_doubts():
    sessions = [{"active_plan": ["p1", "p2"]}, {"active_plan": None}]
    turns = [turn("s", "t", misconception=1, affected=["d1", "p1"]), turn("s", "t", grade=wrong("d2")), turn("s", "t")]
    assert A.referenced_concept_ids(sessions, turns) == ["p1", "p2", "d1", "d2"]
