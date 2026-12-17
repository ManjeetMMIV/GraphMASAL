"""Course analytics are pure functions: only the course's concepts count, turns belong to a course by chat
tag or concept overlap, and the status thresholds are the old console's."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.courses import analytics as A

NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
COURSE = {"course_id": "c1", "domains": ["Computer Networks"]}

ROWS = [
    {"id": "tcp", "name": "TCP", "domain": "Computer Networks", "source_document": None},
    {"id": "udp", "name": "UDP", "domain": "Computer Networks", "source_document": None},
    {"id": "notes-routing", "name": "Routing", "domain": None, "source_document": "pdf-course"},
    {"id": "sql", "name": "SQL", "domain": "Database Systems", "source_document": None},
    {"id": "mine", "name": "Mine", "domain": None, "source_document": "pdf-student-upload"},
]


def test_course_concepts_are_domains_plus_materials():
    concepts = A.course_concepts(ROWS, ["Computer Networks"], ["pdf-course"])
    assert set(concepts) == {"tcp", "udp", "notes-routing"}
    assert concepts["notes-routing"]["domain"] == "Course material"
    assert A.course_concepts(ROWS, [], []) == {}


def test_turns_belong_to_the_course_by_tag_or_concept():
    concepts = A.course_concepts(ROWS, ["Computer Networks"], [])
    turns = [
        {"session_id": "tagged", "affected_concepts": []},
        {"session_id": "untagged", "affected_concepts": ["tcp"]},
        {"session_id": "untagged", "affected_concepts": ["Udp"]},       # by name, case-insensitive
        {"session_id": "untagged", "affected_concepts": ["SQL"]},
        {"session_id": "other", "affected_concepts": []},
    ]
    got = A.course_turns(turns, "c1", {"tagged": "c1", "untagged": None, "other": "c2"}, concepts)
    assert got == turns[:3]


@pytest.mark.parametrize("pct,doubts,status", [
    (39, 0, "Needs Attention"), (40, 0, "On Track"), (74, 2, "On Track"), (75, 0, "Excelling"),
    (90, 3, "Needs Attention"),
])
def test_status_thresholds(pct, doubts, status):
    assert A.student_status(pct, doubts)["status"] == status


def _class(mastery, sessions=(), turns=()):
    concepts = A.course_concepts(ROWS, ["Computer Networks"], ["pdf-course"])
    return A.class_analytics(course=COURSE, student_ids=["alice", "bob"], concepts=concepts, mastery=mastery,
                             sessions=sessions, turns=turns, now=NOW)


def test_mastery_counts_only_course_concepts():
    # alice: 0.9 + 0.6 + 0 over 3 course concepts = 50%; her SQL mastery is not in this course.
    out = _class({"alice": {"tcp": 0.9, "udp": 0.6, "sql": 1.0}, "bob": {}})
    alice = next(r for r in out["students"] if r["student_id"] == "alice")
    assert (alice["mastery_rate"], alice["strong_count"], alice["weak_count"], alice["unstarted_count"]) == (50, 1, 1, 1)
    assert out["total_concepts"] == 3 and out["class_avg_mastery"] == 25
    assert out["at_risk_count"] == 1                     # bob at 0%
    tcp = next(c for c in out["concept_analytics"] if c["concept_id"] == "tcp")
    assert (tcp["avg_mastery"], tcp["mastered_students"], tcp["not_started_students"]) == (45, 1, 1)
    assert [c["concept_id"] for c in out["concept_analytics"]][0] == "notes-routing"   # weakest first


def test_doubts_sessions_and_activity_are_course_scoped():
    sessions = [{"session_id": "s1", "student_id": "alice", "course_id": "c1"},
                {"session_id": "s2", "student_id": "alice", "course_id": None},
                {"session_id": "s3", "student_id": "bob", "course_id": "c2"}]
    turns = [
        {"session_id": "s1", "student_id": "alice", "misconception": 1, "timestamp": "2026-12-16T10:00:00+00:00"},
        {"session_id": "s2", "student_id": "alice", "misconception": 1, "affected_concepts": ["tcp"],
         "timestamp": "2026-11-01T10:00:00+00:00"},
        {"session_id": "s2", "student_id": "alice", "misconception": 1, "affected_concepts": ["sql"],
         "timestamp": "2026-12-16T11:00:00+00:00"},
        {"session_id": "s3", "student_id": "bob", "misconception": 1, "timestamp": "2026-12-16T12:00:00+00:00"},
    ]
    out = _class({"alice": {}, "bob": {}}, sessions, turns)
    alice = next(r for r in out["students"] if r["student_id"] == "alice")
    assert alice["doubts_count"] == 2 and alice["sessions_count"] == 1
    assert out["total_doubts"] == 2 and out["active_students"] == 1
    assert [d["timestamp"][:10] for d in out["recent_class_doubts"]] == ["2026-12-16", "2026-11-01"]


def test_an_empty_course():
    out = A.class_analytics(course=COURSE, student_ids=[], concepts={}, mastery={}, sessions=[], turns=[], now=NOW)
    assert out["total_students"] == 0 and out["class_avg_mastery"] == 0 and out["students"] == []


def test_student_profile_splits_course_concepts_and_keeps_course_sessions():
    concepts = A.course_concepts(ROWS, ["Computer Networks"], ["pdf-course"])
    sessions = [{"session_id": "s1", "student_id": "alice", "course_id": "c1", "active_plan": ["tcp", "x"],
                 "updated_at": "2026-12-16"},
                {"session_id": "s2", "student_id": "alice", "course_id": None}]
    turns = [{"session_id": "s1", "student_id": "alice", "misconception": 0, "timestamp": "2026-12-16T01:00"},
             {"session_id": "s1", "student_id": "alice", "misconception": 1, "timestamp": "2026-12-16T02:00"},
             {"session_id": "s2", "student_id": "alice", "misconception": 1, "affected_concepts": ["sql"]}]
    out = A.student_profile(course=COURSE, student_id="alice", concepts=concepts,
                            scores={"tcp": 0.92, "udp": 0.3, "sql": 1.0}, sessions=sessions, turns=turns)
    mp = out["mastery_profile"]
    assert [c["id"] for c in mp["strong_topics"]] == ["tcp"]
    assert [c["id"] for c in mp["weak_topics"]] == ["udp"]
    assert [c["id"] for c in mp["unstarted_topics"]] == ["notes-routing"]
    assert [s["session_id"] for s in out["sessions"]] == ["s1"]
    assert out["sessions"][0]["turn_count"] == 2 and out["sessions"][0]["active_plan_names"] == ["TCP", "x"]
    assert len(out["doubts"]) == 1 and out["mastery_rate"] == 41
