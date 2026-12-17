"""Course store: join codes, enrollment, materials metadata and tagging chats (in-memory fake MongoDB)."""
from __future__ import annotations

import pytest

import fake_mongo
from src.courses import store


@pytest.fixture
def db(monkeypatch):
    return fake_mongo.install(monkeypatch)


def test_join_codes_are_unambiguous_and_six_characters():
    for _ in range(200):
        code = store.new_join_code()
        assert len(code) == store.JOIN_CODE_LENGTH and set(code) <= set(store.JOIN_CODE_ALPHABET)
    assert not set("0O1IL") & set(store.JOIN_CODE_ALPHABET)
    assert store.normalize_join_code(" ab c12 ") == "ABC12"


def test_a_new_course_gets_a_code_no_other_course_has(db, monkeypatch):
    first = store.create_course(teacher_id="t1", name="Networks", domains=["Computer Networks"])
    codes = iter([first["join_code"], first["join_code"], "ZZZZZZ"])
    monkeypatch.setattr(store, "new_join_code", lambda: next(codes))
    second = store.create_course(teacher_id="t1", name="DB")
    assert second["join_code"] == "ZZZZZZ"
    assert store.find_course_by_code("zzz zzz")["course_id"] == second["course_id"]
    assert "_id" not in first and "_id" not in store.get_course(first["course_id"])


def test_enrolling_twice_keeps_one_enrollment(db):
    c = store.create_course(teacher_id="t1", name="Networks")
    assert store.enroll(c["course_id"], "alice") is True
    assert store.enroll(c["course_id"], "alice") is False
    assert store.course_student_ids(c["course_id"]) == ["alice"]
    assert store.student_course_ids("alice") == [c["course_id"]]
    assert store.enrollment_counts([c["course_id"], "other"]) == {c["course_id"]: 1, "other": 0}


def test_leaving_untags_the_students_chats_for_that_course(db):
    c = store.create_course(teacher_id="t1", name="Networks")
    store.enroll(c["course_id"], "alice")
    db.sessions.insert_one({"session_id": "s1", "student_id": "alice", "course_id": c["course_id"]})
    db.sessions.insert_one({"session_id": "s2", "student_id": "bob", "course_id": c["course_id"]})
    assert store.unenroll(c["course_id"], "alice") is True
    assert store.unenroll(c["course_id"], "alice") is False
    assert db.sessions.find_one({"session_id": "s1"})["course_id"] is None
    assert db.sessions.find_one({"session_id": "s2"})["course_id"] == c["course_id"]


def test_deleting_a_course_removes_enrollments_materials_and_tags(db):
    c = store.create_course(teacher_id="t1", name="Networks")
    keep = store.create_course(teacher_id="t1", name="Other")
    store.enroll(c["course_id"], "alice")
    store.enroll(keep["course_id"], "alice")
    store.add_material({"course_id": c["course_id"], "kg_document_id": "pdf-a"})
    db.sessions.insert_one({"session_id": "s1", "student_id": "alice", "course_id": c["course_id"]})
    store.delete_course(c["course_id"])
    assert store.get_course(c["course_id"]) is None
    assert store.student_course_ids("alice") == [keep["course_id"]]
    assert store.list_materials(c["course_id"]) == []
    assert db.sessions.find_one({"session_id": "s1"})["course_id"] is None


def test_material_document_ids_lists_only_ingested_pdfs(db):
    store.add_material({"course_id": "c1", "kg_document_id": "pdf-a"})
    store.add_material({"course_id": "c1", "kg_document_id": None})
    store.add_material({"course_id": "c2", "kg_document_id": "pdf-b"})
    assert store.material_document_ids("c1") == ["pdf-a"]


def test_tagging_a_session(db):
    db.sessions.insert_one({"session_id": "s1", "student_id": "alice"})
    assert store.set_session_course("s1", "c1") is True
    assert db.sessions.find_one({"session_id": "s1"})["course_id"] == "c1"
    assert store.set_session_course("missing", "c1") is False
