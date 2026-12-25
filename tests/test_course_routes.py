"""Course routes end to end over FastAPI with an in-memory store and a scripted graph: role checks, the
teacher comes from the token, downloads need enrollment, upload limits, and tagging a chat."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import fake_mongo

PROF = {"user_id": "prof", "role": "teacher"}
OTHER_PROF = {"user_id": "other-prof", "role": "teacher"}
ALICE = {"user_id": "alice", "role": "student"}
BOB = {"user_id": "bob", "role": "student"}


class FakeConn:
    """Answers the course graph queries; records what was asked."""

    def __init__(self):
        from src.courses import graph

        self.g, self.calls = graph, []

    def query(self, cypher, params=None):
        g = self.g
        self.calls.append(cypher)
        if cypher == g.Q_DOMAINS:
            return [{"domain": "Computer Networks"}, {"domain": "Database Systems"}]
        if cypher == g.Q_STUDENT_MASTERY:
            return [{"student_id": "alice", "concept_id": "tcp", "name": "TCP", "score": 0.9,
                     "updated_at": "2026-12-17T10:00:00Z"}]
        if cypher == g.Q_CONCEPT_NAMES:
            return [{"id": "tcp", "name": "TCP"}]
        return [{"n": 0}]

    def close(self):
        pass


@pytest.fixture
def api(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api.dependencies import get_current_user
    from src.api.server import app
    from src.courses import graph, materials

    db = fake_mongo.install(monkeypatch)
    conn = FakeConn()
    monkeypatch.setattr(graph, "connect", lambda: conn)
    monkeypatch.setattr(graph, "reader", lambda: conn)
    ingested = []
    monkeypatch.setattr(materials, "ingest_material", lambda cid, mid: ingested.append(mid))
    box = SimpleNamespace(user=PROF, db=db, conn=conn, ingested=ingested)
    app.dependency_overrides[get_current_user] = lambda: box.user
    box.client = TestClient(app)

    def as_(user):
        box.user = user
        return box.client

    box.as_ = as_
    yield box
    app.dependency_overrides.pop(get_current_user, None)


def _create(api, **body):
    r = api.as_(PROF).post("/api/teacher/courses", json={"name": "Networks", "domains": ["Computer Networks"], **body})
    assert r.status_code == 200, r.text
    return r.json()


def test_students_cannot_use_teacher_routes_and_teachers_cannot_use_student_routes(api):
    assert api.as_(ALICE).get("/api/teacher/courses").status_code == 403
    assert api.as_(PROF).get("/api/courses").status_code == 403
    assert api.as_(PROF).post("/api/courses/join", json={"code": "ABCDEF"}).status_code == 403


def test_create_validates_domains_against_the_graph(api):
    r = api.as_(PROF).post("/api/teacher/courses", json={"name": "X", "domains": ["Astrology"]})
    assert r.status_code == 422 and "Astrology" in r.json()["detail"]
    assert api.as_(PROF).post("/api/teacher/courses", json={"name": "   "}).status_code == 422


def test_another_teachers_course_is_not_found(api):
    c = _create(api)
    for url in ("", "/analytics", "/students", "/materials"):
        assert api.as_(OTHER_PROF).get(f"/api/teacher/courses/{c['course_id']}{url}").status_code == 404
    assert api.as_(OTHER_PROF).get("/api/teacher/courses").json() == {"courses": []}
    assert [x["course_id"] for x in api.as_(PROF).get("/api/teacher/courses").json()["courses"]] == [c["course_id"]]


def test_join_with_code_then_the_teacher_sees_the_students_analytics(api):
    c = _create(api)
    r = api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"].lower()})
    assert r.status_code == 200 and r.json()["status"] == "joined" and "join_code" not in r.json()["course"]
    assert api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"]}).json()["status"] == "already_enrolled"
    assert api.as_(ALICE).post("/api/courses/join", json={"code": "NOPE99"}).status_code == 404
    assert [x["course_id"] for x in api.as_(ALICE).get("/api/courses").json()["courses"]] == [c["course_id"]]

    out = api.as_(PROF).get(f"/api/teacher/courses/{c['course_id']}/analytics").json()
    assert out["total_students"] == 1 and out["concepts_studied"] == 1 and out["class_avg_mastery"] == 90
    prof = api.as_(PROF).get(f"/api/teacher/courses/{c['course_id']}/students/alice")
    assert prof.status_code == 200 and prof.json()["mastery_rate"] == 90
    assert api.as_(PROF).get(f"/api/teacher/courses/{c['course_id']}/students/bob").status_code == 403


def test_materials_upload_limits_and_download_needs_enrollment(api, monkeypatch):
    from src.courses import materials

    c = _create(api)
    base = f"/api/teacher/courses/{c['course_id']}/materials"
    t = api.as_(PROF)
    assert t.post(base, files={"file": ("virus.exe", b"MZ", "application/octet-stream")}).status_code == 415
    assert t.post(base, files={"file": ("empty.pdf", b"", "application/pdf")}).status_code == 422
    monkeypatch.setattr(materials, "MAX_BYTES", 10)
    assert t.post(base, files={"file": ("big.pdf", b"x" * 11, "application/pdf")}).status_code == 413
    monkeypatch.setattr(materials, "MAX_BYTES", 25 * 1024 * 1024)

    pdf = t.post(base, files={"file": ("notes.pdf", b"%PDF-1.4 fake", "application/pdf")},
                 data={"title": "Week 1"}).json()
    docx = t.post(base, files={"file": ("slides.docx", b"PK..", "application/octet-stream")}).json()
    assert pdf["ingest_status"] == "stored" and pdf["title"] == "Week 1" and "gridfs_id" not in pdf
    assert docx["ingest_status"] == "not_pdf" and api.ingested == [pdf["material_id"]]

    dl = f"/api/courses/{c['course_id']}/materials/{pdf['material_id']}/download"
    assert api.as_(BOB).get(dl).status_code == 403
    api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"]})
    r = api.as_(ALICE).get(dl)
    assert r.status_code == 200 and r.content == b"%PDF-1.4 fake"
    assert 'filename="notes.pdf"' in r.headers["content-disposition"]
    listed = api.as_(ALICE).get(f"/api/courses/{c['course_id']}").json()["materials"]
    assert {m["file_name"] for m in listed} == {"notes.pdf", "slides.docx"}

    assert api.as_(PROF).delete(f"{base}/{docx['material_id']}").status_code == 200
    assert api.db.files and len(api.db.files) == 1
    assert api.as_(ALICE).get(f"/api/courses/{c['course_id']}/materials/{docx['material_id']}/download").status_code == 404


def test_removed_or_leaving_students_lose_access(api):
    c = _create(api)
    api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"]})
    assert api.as_(PROF).delete(f"/api/teacher/courses/{c['course_id']}/students/alice").status_code == 200
    assert api.as_(ALICE).get(f"/api/courses/{c['course_id']}").status_code == 403
    api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"]})
    assert api.as_(ALICE).delete(f"/api/courses/{c['course_id']}").status_code == 200
    assert api.as_(ALICE).get("/api/courses").json() == {"courses": []}


def test_regenerating_the_code_retires_the_old_one(api):
    c = _create(api)
    new = api.as_(PROF).patch(f"/api/teacher/courses/{c['course_id']}", json={"regenerate_code": True}).json()
    assert new["join_code"] != c["join_code"]
    assert api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"]}).status_code == 404


def test_tagging_a_chat_needs_your_session_and_your_course(api):
    c = _create(api)
    api.db.sessions.insert_one({"session_id": "s-alice", "student_id": "alice"})
    url = "/api/session/s-alice/course"
    assert api.as_(ALICE).put(url, json={"course_id": c["course_id"]}).status_code == 403   # not enrolled
    api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"]})
    assert api.as_(ALICE).put(url, json={"course_id": c["course_id"]}).status_code == 200
    assert api.db.sessions.find_one({"session_id": "s-alice"})["course_id"] == c["course_id"]
    assert api.as_(BOB).put(url, json={"course_id": None}).status_code == 404
    assert api.as_(ALICE).put(url, json={"course_id": None}).status_code == 200


def test_deleting_a_course_unlinks_its_materials_in_the_graph(api):
    c = _create(api)
    api.db.course_materials.insert_one({"material_id": "m1", "course_id": c["course_id"], "kg_document_id": "pdf-x",
                                        "gridfs_id": None, "uploaded_at": "1"})
    assert api.as_(PROF).delete(f"/api/teacher/courses/{c['course_id']}").status_code == 200
    g = api.conn.g
    assert api.conn.calls[-5:] == [g.Q_UNLINK_MATERIAL, g.Q_DELETE_MATERIAL_CONCEPTS, g.Q_DELETE_MATERIAL_CHUNKS,
                                   g.Q_DELETE_MATERIAL_DOCUMENT, g.Q_DELETE_COURSE_NODE]
    assert api.as_(PROF).get(f"/api/teacher/courses/{c['course_id']}").status_code == 404


def test_material_delete_queries_keep_documents_someone_else_holds():
    from src.courses import graph as g

    for q in (g.Q_DELETE_MATERIAL_CONCEPTS, g.Q_DELETE_MATERIAL_CHUNKS, g.Q_DELETE_MATERIAL_DOCUMENT):
        assert "NOT EXISTS { MATCH (:Student)-[:HAS_UPLOADED]->(d) }" in q
        assert "NOT EXISTS { MATCH (:Course)-[:HAS_MATERIAL]->(d) }" in q
    assert "c.domain IS NULL" in g.Q_DELETE_MATERIAL_CONCEPTS


def test_a_new_chat_can_start_tagged_with_an_enrolled_course(api, monkeypatch):
    import src.api.controllers.sessions_controller as sc

    monkeypatch.setattr(sc, "bootstrap_student", lambda sid: None)
    c = _create(api)
    body = {"topic": "tcp", "course_id": c["course_id"]}
    assert api.as_(ALICE).post("/api/sessions/new", json=body).status_code == 403
    api.as_(ALICE).post("/api/courses/join", json={"code": c["join_code"]})
    r = api.as_(ALICE).post("/api/sessions/new", json=body)
    assert r.status_code == 200 and r.json()["course_id"] == c["course_id"]
    assert api.db.sessions.find_one({"session_id": r.json()["session_id"]})["course_id"] == c["course_id"]
