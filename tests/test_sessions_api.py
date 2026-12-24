"""Session and sign-in endpoints: /api/auth/me restores a sign-in after refresh, every session route acts
only for the signed-in student, a chat can start without a topic, and reopened chats keep their turn
metadata. Offline: the auth dependency is overridden and the session store is an in-memory fake."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.fixture
def api(monkeypatch):
    from fastapi.testclient import TestClient

    import src.api.controllers.sessions_controller as sc
    from src.api.dependencies import get_current_user
    from src.api.server import app

    box = SimpleNamespace(user={"user_id": "alice", "role": "student"}, created=[], deleted=[], listed=[],
                          sessions={"s-alice": {"session_id": "s-alice", "student_id": "alice", "topic": "os"},
                                    "s-bob": {"session_id": "s-bob", "student_id": "bob", "topic": "db"}})

    def create_session(*, student_id, topic, learning_pace, document_ids=None, course_id=None):
        doc = {"session_id": f"s-new-{len(box.created)}", "student_id": student_id, "topic": topic,
               "learning_pace": learning_pace, "document_ids": document_ids, "course_id": course_id}
        box.created.append(doc)
        return doc

    monkeypatch.setattr(sc, "bootstrap_student", lambda sid: None)
    monkeypatch.setattr(sc, "create_session", create_session)
    monkeypatch.setattr(sc, "get_sessions_summary", lambda sid: box.listed.append(sid) or [
        s for s in box.sessions.values() if s["student_id"] == sid])
    monkeypatch.setattr(sc, "get_session_info", lambda sid: box.sessions.get(sid))
    monkeypatch.setattr(sc, "get_session_history", lambda sid: [{"role": "user", "content": "hi"}])
    monkeypatch.setattr(sc, "delete_session", lambda sid: box.deleted.append(sid) or True)
    box.renamed = []

    def rename_session(sid, topic):
        box.renamed.append((sid, topic))
        if sid not in box.sessions:
            return False
        box.sessions[sid]["topic"] = topic
        return True

    monkeypatch.setattr(sc, "rename_session", rename_session)
    app.dependency_overrides[get_current_user] = lambda: box.user
    box.client = TestClient(app)
    yield box
    app.dependency_overrides.pop(get_current_user, None)


# --------------------------------------------------------------------------- #
# /api/auth/me
# --------------------------------------------------------------------------- #

def test_me_returns_the_signed_in_user(api):
    r = api.client.get("/api/auth/me")
    assert r.status_code == 200 and r.json() == {"user_id": "alice", "role": "student"}


def test_me_without_a_valid_token_is_401(monkeypatch):
    from fastapi.testclient import TestClient

    import src.storage.qa_store as qs
    from src.api.server import app

    monkeypatch.setattr(qs, "verify_auth_token", lambda token: None)
    client = TestClient(app)
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer expired"}).status_code == 401


# --------------------------------------------------------------------------- #
# Ownership
# --------------------------------------------------------------------------- #

def test_listing_defaults_to_the_signed_in_student(api):
    r = api.client.get("/api/sessions")
    assert r.status_code == 200 and [s["session_id"] for s in r.json()["sessions"]] == ["s-alice"]
    assert api.client.get("/api/sessions?student_id=alice").status_code == 200
    assert api.listed == ["alice", "alice"]


def test_listing_another_students_sessions_is_forbidden(api):
    assert api.client.get("/api/sessions?student_id=bob").status_code == 403
    assert api.listed == []


def test_reading_or_deleting_another_students_session_is_a_404(api):
    for sid in ("s-bob", "s-missing"):
        assert api.client.get(f"/api/session/{sid}").status_code == 404
        assert api.client.delete(f"/api/session/{sid}").status_code == 404
    assert api.deleted == []


def test_own_session_can_be_read_and_deleted(api):
    r = api.client.get("/api/session/s-alice")
    assert r.status_code == 200 and r.json()["info"]["topic"] == "os" and r.json()["history"][0]["content"] == "hi"
    assert api.client.delete("/api/session/s-alice").status_code == 200 and api.deleted == ["s-alice"]


def test_creating_a_session_for_another_student_is_forbidden(api):
    assert api.client.post("/api/sessions/new", json={"student_id": "bob", "topic": "x"}).status_code == 403
    assert api.created == []


def test_teachers_have_no_chat_sessions(api):
    api.user = {"user_id": "teach", "role": "teacher"}
    assert api.client.get("/api/sessions").status_code == 403
    assert api.client.post("/api/sessions/new", json={}).status_code == 403
    assert api.client.get("/api/session/s-alice").status_code == 403 and api.deleted == []


# --------------------------------------------------------------------------- #
# New chats
# --------------------------------------------------------------------------- #

def test_a_chat_can_start_without_a_topic(api):
    r = api.client.post("/api/sessions/new", json={})
    assert r.status_code == 200
    assert api.created == [{"session_id": "s-new-0", "student_id": "alice", "topic": "", "learning_pace": "normal",
                            "document_ids": None, "course_id": None}]


def test_topic_is_normalised_and_bounded(api):
    assert api.client.post("/api/sessions/new", json={"topic": "  Virtual \n memory  ", "learning_pace": "fast"}).status_code == 200
    assert api.created[-1]["topic"] == "Virtual memory" and api.created[-1]["learning_pace"] == "fast"
    assert api.client.post("/api/sessions/new", json={"topic": "x" * 121}).status_code == 422
    assert api.client.post("/api/sessions/new", json={"learning_pace": "warp"}).status_code == 422


# --------------------------------------------------------------------------- #
# Renaming a chat
# --------------------------------------------------------------------------- #

def test_own_chat_can_be_renamed(api):
    r = api.client.patch("/api/session/s-alice", json={"topic": "  Paging  and \n TLBs "})
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "session_id": "s-alice", "topic": "Paging and TLBs"}
    assert api.renamed == [("s-alice", "Paging and TLBs")] and api.sessions["s-alice"]["topic"] == "Paging and TLBs"


def test_renaming_another_students_or_a_missing_chat_is_a_404(api):
    for sid in ("s-bob", "s-missing"):
        assert api.client.patch(f"/api/session/{sid}", json={"topic": "mine now"}).status_code == 404
    assert api.renamed == [] and api.sessions["s-bob"]["topic"] == "db"


def test_rename_needs_a_non_empty_bounded_title(api):
    for body in ({"topic": ""}, {"topic": "  \n "}, {"topic": "x" * 121}, {}):
        assert api.client.patch("/api/session/s-alice", json=body).status_code == 422
    assert api.client.patch("/api/session/s-alice", json={"topic": "x" * 120}).status_code == 200
    assert api.renamed == [("s-alice", "x" * 120)]


def test_teachers_cannot_rename_chats(api):
    api.user = {"user_id": "teach", "role": "teacher"}
    assert api.client.patch("/api/session/s-alice", json={"topic": "t"}).status_code == 403
    assert api.renamed == []


def test_rename_session_sets_only_the_topic(monkeypatch):
    import src.storage.qa_store as qs

    calls = []

    class _Sessions:
        def update_one(self, query, update):
            calls.append((query, update))
            return SimpleNamespace(matched_count=1 if query["session_id"] == "s1" else 0)

    monkeypatch.setattr(qs, "_sessions_coll", lambda: _Sessions())
    assert qs.rename_session("s1", "New title") is True
    assert qs.rename_session("nope", "x") is False
    # updated_at is not touched: renaming does not move the chat to the top of the list
    assert calls[0] == ({"session_id": "s1"}, {"$set": {"topic": "New title"}})


# --------------------------------------------------------------------------- #
# History keeps turn metadata (qa_store, with a fake collection)
# --------------------------------------------------------------------------- #

class _Cursor(list):
    def sort(self, *a, **k):
        return self


class _Turns:
    def __init__(self, docs):
        self.docs = docs

    def find(self, query):
        return _Cursor(d for d in self.docs if d["session_id"] == query["session_id"])


def test_history_carries_client_turn_meta(monkeypatch):
    import src.storage.qa_store as qs

    meta = {"route": "diagnose", "route_meta": {"tier": 1}, "timing": {"ttft_ms": 3000.0, "total_ms": 9000.0},
            "mastery_write_errors": [], "pipeline_warnings": [], "crag_trace": {"secret": "server-only"},
            "retrieval": {"concept_ids": ["x"]}, "check_grade": {"ran": True}}
    docs = [{"session_id": "s1", "timestamp": "t1", "user_input": "q1", "final_response": "a1", "turn_meta": meta},
            {"session_id": "s1", "timestamp": "t2", "user_input": "q2", "final_response": "a2"},
            {"session_id": "s2", "timestamp": "t3", "user_input": "other", "final_response": "x"}]
    monkeypatch.setattr(qs, "_turns_coll", lambda: _Turns(docs))
    h = qs.get_session_history("s1")
    assert [(m["role"], m["content"], m["timestamp"]) for m in h] == [
        ("user", "q1", "t1"), ("assistant", "a1", "t1"), ("user", "q2", "t2"), ("assistant", "a2", "t2")]
    assert h[1]["meta"] == {"route": "diagnose", "route_meta": {"tier": 1},
                            "timing": {"ttft_ms": 3000.0, "total_ms": 9000.0},
                            "mastery_write_errors": [], "pipeline_warnings": [], "check_grade": {"ran": True}}
    assert "meta" not in h[0] and "meta" not in h[3]
