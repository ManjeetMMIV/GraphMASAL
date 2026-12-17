"""Per-chat document selection, single-document delete and the scoped reset (KNOWN_DATA_ISSUES S2, S7).

Offline: Neo4j and MongoDB are fakes, the auth dependency is overridden, no model is loaded.
"""
from __future__ import annotations

from types import SimpleNamespace

import networkx as nx
import pytest
from fastapi import HTTPException

from src.retrieval import document_scope
from src.retrieval.document_scope import compute_excluded

RAG, PYPSA, OTHER = "pdf-rag-notes", "pdf-pypsa-bd", "pdf-someone-else"


# --------------------------------------------------------------------------- #
# Which uploads a chat may not see
# --------------------------------------------------------------------------- #

OWNERS = [{"id": RAG, "owners": ["me"]}, {"id": PYPSA, "owners": ["me"]}, {"id": OTHER, "owners": ["bob"]},
          {"id": "pdf-shared", "owners": ["bob", "me"]}]


@pytest.mark.parametrize("selection,expected", [
    (None, [OTHER]),                                   # default: all my uploads, never anyone else's
    ([RAG, "pdf-shared"], sorted([OTHER, PYPSA])),     # "I don't want PyPSA-BD"
    ([], sorted([OTHER, PYPSA, RAG, "pdf-shared"])),   # course material only
])
def test_excluded_documents(selection, expected):
    assert compute_excluded(OWNERS, "me", selection) == expected


COURSE_ROWS = [{"id": "pdf-net-notes", "courses": ["c-net"]}, {"id": "pdf-db-notes", "courses": ["c-db"]},
               {"id": RAG, "courses": ["c-db"]}]      # a course PDF that is also one of my uploads


@pytest.mark.parametrize("allowed,expected", [
    ([], ["pdf-db-notes", "pdf-net-notes"]),                    # not enrolled: no course material
    (["c-net", "c-db"], []),                                    # untagged chat: every enrolled course
    (["c-net"], ["pdf-db-notes"]),                              # chat tagged with the networks course
])
def test_course_materials_follow_enrollment(allowed, expected):
    rows = [{"id": RAG, "owners": ["me"]}]
    assert compute_excluded(rows, "me", None, COURSE_ROWS, allowed) == expected


def test_a_course_pdf_is_hidden_from_students_outside_the_course_even_if_another_student_uploaded_it():
    rows = [{"id": "pdf-net-notes", "owners": ["bob"]}]
    assert compute_excluded(rows, "me", None, COURSE_ROWS, ["c-db"]) == ["pdf-net-notes"]
    assert "pdf-net-notes" not in compute_excluded(rows, "me", None, COURSE_ROWS, ["c-net"])


def test_unticking_my_upload_still_leaves_it_visible_through_my_course():
    rows = [{"id": RAG, "owners": ["me"]}]
    assert RAG not in compute_excluded(rows, "me", [], COURSE_ROWS, ["c-db"])
    assert RAG in compute_excluded(rows, "me", [], COURSE_ROWS, [])


def test_chat_scope_uses_the_chats_course_only_while_enrolled(monkeypatch):
    import src.api.dependencies as deps
    from src.api.controllers.chat_controller import _excluded_documents
    from src.courses import store as course_store

    monkeypatch.setattr(course_store, "student_course_ids", lambda sid: ["c-net", "c-db"])
    answers = {document_scope.Q_UPLOAD_OWNERS: [], document_scope.Q_COURSE_MATERIALS: COURSE_ROWS}
    conn = SimpleNamespace(query=lambda q, *a, **k: answers[q], close=lambda: None)
    monkeypatch.setattr(deps, "get_neo4j_connection", lambda: conn)
    assert _excluded_documents("me", None) == []
    assert _excluded_documents("me", None, "c-net") == sorted(["pdf-db-notes", RAG])
    assert _excluded_documents("me", None, "c-gone") == sorted(["pdf-db-notes", "pdf-net-notes", RAG])


def test_course_lookup_failure_fails_closed():
    conn = SimpleNamespace(query=lambda q, *a, **k: [] if q == document_scope.Q_UPLOAD_OWNERS else None)
    with pytest.raises(document_scope.DocumentScopeError):
        document_scope.excluded_for(conn, "me", None, ["c-net"])


def test_scope_is_set_reset_and_seen_by_worker_threads():
    from langchain_core.runnables.config import ContextThreadPoolExecutor

    assert document_scope.excluded_documents() is None
    with document_scope.scoped([PYPSA]):
        assert document_scope.excluded_documents() == frozenset({PYPSA})
        with ContextThreadPoolExecutor(max_workers=1) as pool:   # the Tutor's enrichment workers
            assert pool.submit(document_scope.excluded_documents).result() == frozenset({PYPSA})
        with document_scope.scoped([]):
            assert document_scope.excluded_documents() is None        # empty: no filter
    assert document_scope.excluded_documents() is None


def test_excluded_for_fails_loud_when_the_lookup_fails():
    with pytest.raises(document_scope.DocumentScopeError):
        document_scope.excluded_for(SimpleNamespace(query=lambda *a, **k: None), "me", None)


# --------------------------------------------------------------------------- #
# Retrieval reads the scope (and is unchanged without one)
# --------------------------------------------------------------------------- #

class RecordingConn:
    def __init__(self, rows=None):
        self.calls: list = []
        self.rows = rows if rows is not None else []

    def query(self, cypher, params=None):
        self.calls.append((cypher, dict(params or {})))
        return self.rows


def _searcher(conn):
    from src.retrieval.search import SemanticSearch

    s = SemanticSearch.__new__(SemanticSearch)   # skips loading MiniLM and the reranker
    s.conn, s.use_hyde = conn, False
    s.model = SimpleNamespace(encode=lambda text: SimpleNamespace(tolist=lambda: [0.1, 0.2]))
    s.reranker = SimpleNamespace(rerank=lambda q, sid, cands: cands)
    return s


def test_concept_search_filters_excluded_uploads_only_inside_a_scope():
    from src.retrieval.search import SCOPED_CONCEPT_QUERY

    conn = RecordingConn([{"concept_id": "c1", "name": "C1", "description": "", "similarity": 0.9,
                           "mastery_score": 0.0}])
    _searcher(conn).search_and_personalize("chunking", "me", top_k=3)
    unscoped, params = conn.calls[-1]
    assert "$excluded" not in unscoped and "queryNodes('concept_embedding', $top_k" in unscoped
    assert "excluded" not in params

    with document_scope.scoped([PYPSA, OTHER]):
        out = _searcher(conn).search_and_personalize("chunking", "me", top_k=3)
    cypher, params = conn.calls[-1]
    assert cypher == SCOPED_CONCEPT_QUERY and params["excluded"] == sorted([OTHER, PYPSA])
    assert params["fetch_k"] == document_scope.SCOPED_FETCH_K and params["top_k"] == 3
    assert "NOT concept.source_document IN $excluded" in cypher and out[0]["concept_id"] == "c1"


def test_pdf_excerpt_lookup_filters_excluded_uploads_only_inside_a_scope():
    from src.agents import tools

    conn = RecordingConn()
    tools._top_pdf_chunk(conn, [0.1])
    assert conn.calls[-1] == (tools.Q_TOP_PDF_CHUNK, {"emb": [0.1]})          # unchanged query
    with document_scope.scoped([PYPSA]):
        tools._top_pdf_chunk(conn, [0.1])
    cypher, params = conn.calls[-1]
    assert cypher == tools.Q_TOP_PDF_CHUNK_SCOPED and params["excluded"] == [PYPSA]
    assert "NOT chunk.document_id IN $excluded" in cypher


def test_the_tutor_runs_inside_the_chats_scope(monkeypatch):
    import src.agents.tutor_agent as tutor_mod

    seen = []
    monkeypatch.setattr(tutor_mod, "_tutor_turn", lambda state: seen.append(document_scope.excluded_documents()))
    tutor_mod.tutor_node({"excluded_document_ids": [PYPSA]})
    tutor_mod.tutor_node({})
    assert seen == [frozenset({PYPSA}), None] and document_scope.excluded_documents() is None


def test_initial_state_carries_the_scope():
    from src.agents.workflow import initial_state

    assert initial_state("hi", "me")["excluded_document_ids"] == []
    assert initial_state("hi", "me", excluded_document_ids=[PYPSA])["excluded_document_ids"] == [PYPSA]


def test_chat_scope_lookup_fails_closed(monkeypatch):
    import src.api.dependencies as deps
    from src.api.controllers.chat_controller import _excluded_documents
    from src.courses import store as course_store

    monkeypatch.setattr(course_store, "student_course_ids", lambda sid: [])
    monkeypatch.setattr(deps, "get_neo4j_connection", lambda: None)
    with pytest.raises(HTTPException) as e:
        _excluded_documents("me", None)
    assert e.value.status_code == 503
    conn = SimpleNamespace(query=lambda *a, **k: OWNERS, close=lambda: None)
    monkeypatch.setattr(deps, "get_neo4j_connection", lambda: conn)
    assert _excluded_documents("me", [RAG]) == sorted([OTHER, PYPSA, "pdf-shared"])


# --------------------------------------------------------------------------- #
# Roadmap and plans only offer concepts from the chat's uploads
# --------------------------------------------------------------------------- #

def _graph():
    g = nx.DiGraph()
    g.add_node("chunking", name="Chunking", source_document=RAG)
    g.add_node("decarbonization", name="Decarbonization", source_document=PYPSA)
    g.add_node("energy-model", name="Energy model", source_document=PYPSA)
    g.add_node("legacy", name="No source", source_document=None)
    g.add_edge("decarbonization", "energy-model")
    return g


def test_restrict_to_documents():
    from src.api.controllers.graph_controller import restrict_to_documents

    assert set(restrict_to_documents(_graph(), None)) == {"chunking", "decarbonization", "energy-model", "legacy"}
    assert set(restrict_to_documents(_graph(), [RAG])) == {"chunking", "legacy"}
    assert set(restrict_to_documents(_graph(), [], keep=["energy-model"])) == {"energy-model", "legacy"}


def test_graph_adapter_records_the_source_document(monkeypatch):
    from src.pathing.graph_adapter import GraphAdapter

    rows = [[{"id": "chunking", "name": "Chunking", "desc": "", "doc": RAG}], []]
    conn = SimpleNamespace(query=lambda *a, **k: rows.pop(0))
    GraphAdapter.invalidate_cache("scope-test-student")
    g = GraphAdapter(conn).get_networkx_graph(student_id="scope-test-student")
    GraphAdapter.invalidate_cache("scope-test-student")
    assert g.nodes["chunking"]["source_document"] == RAG


# --------------------------------------------------------------------------- #
# Deleting one upload
# --------------------------------------------------------------------------- #

class ScriptedConn:
    """Answers each controller query by its constant; records every call."""

    def __init__(self, owners, concepts=("decarbonization", "energy-model"), fail=None):
        from src.api.controllers import documents_controller as dc

        self.dc, self.calls, self.fail = dc, [], fail
        self.answers = {dc.Q_DOC_OWNERS: [{"owners": list(owners)}] if owners is not None else [],
                        dc.Q_DOC_CONCEPTS: [{"id": c} for c in concepts]}

    def query(self, cypher, params=None):
        self.calls.append(cypher)
        if self.fail and cypher == self.fail:
            return None
        return self.answers.get(cypher, [{"n": 1}])

    def close(self):
        pass


@pytest.fixture
def side_effects(monkeypatch):
    import src.storage.qa_store as qs
    from src.pathing.graph_adapter import GraphAdapter

    box = SimpleNamespace(forgot=[], invalidated=[])
    monkeypatch.setattr(qs, "forget_documents", lambda sid, docs, cids: box.forgot.append((sid, docs, cids)))
    monkeypatch.setattr(GraphAdapter, "invalidate_cache", classmethod(lambda cls, sid=None: box.invalidated.append(sid)))
    return box


def test_the_owner_deletes_the_document_its_chunks_and_unused_concepts(side_effects):
    conn = ScriptedConn(owners=["me"])
    out = conn.dc.delete_document_for_student(conn, "me", PYPSA)
    dc = conn.dc
    assert conn.calls == [dc.Q_DOC_OWNERS, dc.Q_DOC_CONCEPTS, dc.Q_UNLINK_EXTRACTED, dc.Q_UNLINK_MASTERY,
                          dc.Q_UNLINK_UPLOAD, dc.Q_DELETE_CHUNKS, dc.Q_DELETE_DOCUMENT, dc.Q_DELETE_ORPHAN_CONCEPTS]
    assert out["document_deleted"] is True and out["shared_with_other_students"] is False
    assert side_effects.forgot == [("me", [PYPSA], ["decarbonization", "energy-model"])]
    assert side_effects.invalidated == ["me"]


def test_a_file_another_student_also_uploaded_is_only_unlinked(side_effects):
    conn = ScriptedConn(owners=["me", "bob"])
    out = conn.dc.delete_document_for_student(conn, "me", PYPSA)
    assert conn.dc.Q_DELETE_CHUNKS not in conn.calls and conn.dc.Q_DELETE_DOCUMENT not in conn.calls
    assert out["shared_with_other_students"] is True and out["document_deleted"] is False


@pytest.mark.parametrize("owners", [["bob"], [], None])   # someone else's, a course PDF, no such document
def test_only_your_own_uploads_can_be_deleted(side_effects, owners):
    conn = ScriptedConn(owners=owners)
    with pytest.raises(HTTPException) as e:
        conn.dc.delete_document_for_student(conn, "me", "pdf-dl-df29c63fa7")
    assert e.value.status_code == 404 and conn.calls == [conn.dc.Q_DOC_OWNERS]
    assert side_effects.forgot == []


def test_a_failed_query_stops_the_delete(side_effects):
    from src.api.controllers import documents_controller as dc

    conn = ScriptedConn(owners=["me"], fail=dc.Q_UNLINK_UPLOAD)
    with pytest.raises(HTTPException) as e:
        dc.delete_document_for_student(conn, "me", PYPSA)
    assert e.value.status_code == 503 and dc.Q_DELETE_CHUNKS not in conn.calls


def test_delete_queries_cannot_reach_course_material():
    from src.api.controllers import documents_controller as dc

    for q in (dc.Q_DELETE_CHUNKS, dc.Q_DELETE_DOCUMENT):
        assert "NOT EXISTS { MATCH (:Student)-[:HAS_UPLOADED]->(d) }" in q and "{id: $document_id}" in q
        assert "NOT EXISTS { MATCH (:Course)-[:HAS_MATERIAL]->(d) }" in q   # a teacher's identical course PDF
    assert "NOT EXISTS { MATCH (:Course)-[:HAS_MATERIAL]->(:PDFDocument {id: c.source_document}) }" \
        in dc.Q_DELETE_ORPHAN_CONCEPTS
    assert "c.domain IS NULL" in dc.Q_DELETE_ORPHAN_CONCEPTS
    assert "NOT EXISTS { MATCH (:PDFChunk)-[:COVERS_CONCEPT]->(c) }" in dc.Q_DELETE_ORPHAN_CONCEPTS
    assert "NOT EXISTS { MATCH (:Student)-[:HAS_EXTRACTED]->(c) }" in dc.Q_DELETE_ORPHAN_CONCEPTS


def test_reset_touches_only_the_students_own_data(monkeypatch, side_effects):
    """S7: reset used to run MATCH (c:PDFChunk) DETACH DELETE c over the whole database."""
    import src.storage.qa_store as qs
    from src.api.controllers import documents_controller as dc

    conn = RecordingConn([{"id": PYPSA}])
    monkeypatch.setattr(dc, "get_neo4j_connection", lambda: SimpleNamespace(query=conn.query, close=lambda: None))
    deleted = []
    monkeypatch.setattr(dc, "delete_document_for_student", lambda c, sid, doc: deleted.append((sid, doc)) or {})
    monkeypatch.setattr(qs, "delete_student_history", lambda sid: 3)
    out = dc.reset_data_logic("me")
    assert deleted == [("me", PYPSA)] and "3 chat turns" in out["message"]
    for cypher, params in conn.calls:
        assert "{id: $student_id}" in cypher and params == {"student_id": "me"}, cypher


# --------------------------------------------------------------------------- #
# Session store
# --------------------------------------------------------------------------- #

class FakeSessions:
    def __init__(self):
        self.updates = []

    def update_one(self, flt, upd):
        self.updates.append(("one", flt, upd))
        return SimpleNamespace(matched_count=1)

    def update_many(self, flt, upd):
        self.updates.append(("many", flt, upd))


def test_session_store_selection_and_forgetting(monkeypatch):
    import src.storage.qa_store as qs

    fake = FakeSessions()
    monkeypatch.setattr(qs, "_sessions_coll", lambda: fake)
    assert qs.set_session_documents("s1", [RAG]) is True
    assert fake.updates[0][2]["$set"]["document_ids"] == [RAG]
    qs.set_session_documents("s1", None)
    assert fake.updates[1][2]["$set"]["document_ids"] is None
    qs.forget_documents("me", [PYPSA], ["decarbonization"])
    assert fake.updates[2] == ("many", {"student_id": "me", "document_ids": {"$type": "array"}},
                               {"$pull": {"document_ids": {"$in": [PYPSA]}}})
    assert fake.updates[3] == ("many", {"student_id": "me", "active_plan": {"$type": "array"}},
                               {"$pull": {"active_plan": {"$in": ["decarbonization"]}}})
    assert fake.updates[4] == ("many", {"student_id": "me", "known_concepts": {"$type": "array"}},
                               {"$pull": {"known_concepts": {"$in": ["decarbonization"]}}})


# --------------------------------------------------------------------------- #
# Routes: signed-in student only (S2), selection endpoint, parsing
# --------------------------------------------------------------------------- #

@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    import src.api.controllers.sessions_controller as sc
    import src.api.routes.documents_routes as dr
    import src.api.routes.graph_routes as gr
    from src.api.dependencies import get_current_user
    from src.api.server import app

    box = SimpleNamespace(user={"user_id": "me", "role": "student"}, calls=[], own_docs=[RAG, PYPSA],
                          sessions={"s-me": {"session_id": "s-me", "student_id": "me"},
                                    "s-bob": {"session_id": "s-bob", "student_id": "bob"}})
    rec = lambda name: (lambda *a, **k: box.calls.append((name, a)) or {"ok": name})  # noqa: E731
    for name in ("list_documents_logic", "delete_document_logic", "delete_all_documents_logic", "reset_data_logic",
                 "extract_concepts_logic"):
        monkeypatch.setattr(dr, name, rec(name))
    for name in ("list_concepts_logic", "get_knowledge_graph_logic", "select_plan_logic", "get_videos_logic",
                 "get_roadmap_logic", "compute_path_logic"):
        monkeypatch.setattr(gr, name, rec(name))
    monkeypatch.setattr(sc, "get_session_info", lambda sid: box.sessions.get(sid))
    monkeypatch.setattr(sc, "set_session_documents", lambda sid, ids: box.calls.append(("set", (sid, ids))) or True)
    monkeypatch.setattr(sc, "_check_own_documents", lambda sid, ids: (
        None if not ids or set(ids) <= set(box.own_docs) else (_ for _ in ()).throw(
            HTTPException(status_code=422, detail="Not one of your documents"))))
    app.dependency_overrides[get_current_user] = lambda: box.user
    box.http = TestClient(app)
    yield box
    app.dependency_overrides.pop(get_current_user, None)


def test_delete_one_document_acts_for_the_signed_in_student(client):
    r = client.http.delete(f"/api/documents/{PYPSA}")
    assert r.status_code == 200 and client.calls == [("delete_document_logic", ("me", PYPSA))]


@pytest.mark.parametrize("method,url,body", [
    ("get", "/api/documents?student_id=bob", None),
    ("delete", "/api/documents?student_id=bob", None),
    ("post", "/api/reset", {"student_id": "bob"}),
    ("post", "/api/extract_concepts", {"student_id": "bob"}),
    ("get", "/api/concepts?student_id=bob", None),
    ("get", "/api/knowledge_graph?student_id=bob", None),
    ("post", "/api/compute_path", {"student_id": "bob", "source_ids": [], "sink_ids": []}),
])
def test_another_students_id_is_refused(client, method, url, body):
    r = getattr(client.http, method)(url, **({"json": body} if body else {}))
    assert r.status_code == 403 and client.calls == []


@pytest.mark.parametrize("url", ["/api/knowledge_graph?session_id=s-bob", "/api/videos?session_id=s-bob",
                                 "/api/roadmap?session_id=s-bob", "/api/knowledge_graph?session_id=nope"])
def test_another_students_session_is_not_found(client, url):
    assert client.http.get(url).status_code == 404 and client.calls == []


def test_select_plan_needs_your_own_session(client):
    body = {"student_id": "me", "session_id": "s-bob", "plan_id": "p", "concept_sequence": []}
    assert client.http.post("/api/select_plan", json=body).status_code == 404
    assert client.http.post("/api/select_plan", json={**body, "session_id": "s-me"}).status_code == 200


def test_teachers_cannot_use_student_document_routes(client):
    client.user = {"user_id": "t1", "role": "teacher"}
    assert client.http.get("/api/documents").status_code == 403
    assert client.http.delete(f"/api/documents/{PYPSA}").status_code == 403


@pytest.mark.parametrize("query,expected", [("", None), ("&document_ids=", []),
                                            (f"&document_ids={RAG},%20{PYPSA}", [RAG, PYPSA])])
def test_concepts_take_the_chats_document_selection(client, query, expected):
    assert client.http.get(f"/api/concepts?student_id=me{query}").status_code == 200
    assert client.calls == [("list_concepts_logic", ("me", expected))]


def test_set_a_chats_documents(client):
    r = client.http.put("/api/session/s-me/documents", json={"document_ids": [RAG, RAG]})
    assert r.status_code == 200 and r.json()["document_ids"] == [RAG]
    assert client.http.put("/api/session/s-me/documents", json={"document_ids": None}).status_code == 200
    assert client.calls == [("set", ("s-me", [RAG])), ("set", ("s-me", None))]


@pytest.mark.parametrize("session,body,status", [
    ("s-bob", {"document_ids": [RAG]}, 404),        # someone else's chat
    ("s-me", {"document_ids": [OTHER]}, 422),       # someone else's document
])
def test_set_documents_is_refused(client, session, body, status):
    assert client.http.put(f"/api/session/{session}/documents", json=body).status_code == status
    assert client.calls == []
