"""
Plan-chat retrieval: materials-only concept search, document-aware excerpts, plan-concept dedupe, the gate.
Offline and deterministic: injected retriever, encoder and scorer, a scripted connection, no models.

Regression (live 2026-12-25, a QC10th-PDF plan, student s01):
- "ok next" retrieved the built-in "TCP Connection Management and Handshakes" concept: built-in courses were
  searchable in a chat whose plan comes from a PDF;
- no turn received a PDF excerpt (ledger R8: ``chunk_ids: []``), although the plan's PDF has 2,665
  embedded chunks; the uploaded concepts and chunks have ``domain = null``, so gate v2 found no excerpts either;
- the context repeated "Quantum Bits" from another copy of the same book (course copy vs the student's copy).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.retrieval import document_scope, tutor_retrieval as tr
from src.retrieval.document_scope import Materials

DOC = "pdf-qc10th-quantum-computing-1-a7010b2cf36c"          # the student's copy (the plan's)
COPY = "pdf-qc10th-quantum-computing-a7010b2cf36c"           # the course copy of the same book
QB = f"{DOC}::quantum-bits"
QB_COPY = f"{COPY}::quantum-bits"
QCIRC = f"{DOC}::quantum-circuits"
TCP = "net-tcp-connection"

PLAN = [tr.PlanConcept(QB, "Quantum Bits", "Qubits are the units of quantum information.", source_document=DOC),
        tr.PlanConcept(QCIRC, "Quantum Circuits", "Circuits of quantum gates.", source_document=DOC)]

MATERIALS = {QB: (None, DOC), QB_COPY: (None, COPY), QCIRC: (None, DOC), TCP: ("Computer Networks", None),
             "qc-qubits-superposition": ("Quantum Computing", None)}


def result(cid, name, sim=0.8, mastery=0.0):
    return {"concept_id": cid, "concept": name, "name": name, "description": f"{name} description",
            "similarity": sim, "mastery": mastery, "hybrid_score": sim,
            "graph_neighborhood": {"prerequisites": [], "downstream": []}}


class Retriever:
    def __init__(self, results):
        self.results = results
        self.calls: list = []

    def retrieve(self, query, student_id, top_k=3):
        self.calls.append((query, student_id, top_k))
        return [dict(r) for r in self.results]


class Conn:
    """Scripted answers by query constant; records every call."""

    def __init__(self, chunks=None, mastery=None, fail=()):
        self.chunks = chunks if chunks is not None else [
            {"id": "c-1", "content": "A qubit is a two-level quantum system |0> and |1> in superposition.", "score": .9},
            {"id": "c-2", "content": "Measurement of a qubit yields 0 or 1 with probabilities.", "score": .8}]
        self.mastery = mastery or {}
        self.fail = set(fail)
        self.calls: list = []

    def query(self, q, params=None):
        self.calls.append((q, dict(params or {})))
        if q in self.fail:
            return None
        if q == tr.Q_PLAN_MASTERY:
            return [{"id": i, "score": self.mastery[i]} for i in params["ids"] if i in self.mastery]
        if q == tr.Q_CONCEPT_MATERIALS:
            return [{"id": i, "domain": MATERIALS[i][0], "source_document": MATERIALS[i][1]}
                    for i in params["ids"] if i in MATERIALS]
        if q in (tr.Q_DOCUMENT_CHUNKS, tr.Q_DOMAIN_CHUNKS, tr.Q_DOMAIN_CHUNKS_SCOPED):
            return self.chunks
        raise AssertionError(f"unexpected query: {q[:60]}")

    def queried(self, q):
        return [p for c, p in self.calls if c == q]


def run(results, *, conn=None, anchor=PLAN[0], enforce_gate=False, tau=None, scores=0.9, excluded=None):
    conn = conn or Conn()
    out = tr.retrieve_for_plan_chat(
        conn, "Quantum Bits. Qubits are the units", "stu", plan=PLAN, anchor=anchor, retriever=Retriever(results),
        encode=lambda q: [0.1, 0.2], scorer=lambda q, texts: [scores] * len(texts), tau_gate=tau,
        enforce_gate=enforce_gate, excluded=excluded)
    return out, conn


# --------------------------------------------------------------------------- #
# Excerpts from the plan's own PDF (R8)
# --------------------------------------------------------------------------- #

def test_regression_an_uploaded_plan_concept_gets_excerpts_from_its_own_document():
    out, conn = run([result(QB, "Quantum Bits"), result(QCIRC, "Quantum Circuits")])
    assert conn.queried(tr.Q_DOCUMENT_CHUNKS) == [{"emb": [0.1, 0.2], "limit": tr.CHUNKS_SCORED, "document_id": DOC}]
    assert out.chunk_ids == ["c-1", "c-2"] and out.material_kind == "document" and out.domain == DOC
    assert "Course excerpts" in out.context and "two-level quantum system" in out.context
    assert out.trace()["policy"] == "plan_v2" and out.trace()["chunk_ids"] == ["c-1", "c-2"]



def test_plan_excerpts_keep_whole_chunks_up_to_their_own_cap():
    """Scenario bench 2026-12-25: the 800-character v2 cut stopped right before the superposition sentence."""
    whole = "A" * 950 + " superposition."
    long_ = "B" * (tr.PLAN_EXCERPT_CHARS + 200)
    out, _ = run([result(QB, "Quantum Bits")], conn=Conn(chunks=[{"id": "c-1", "content": whole, "score": .9},
                                                                    {"id": "c-2", "content": long_, "score": .8}]))
    assert tr.PLAN_EXCERPT_CHARS > tr.EXCERPT_CHARS and len(whole) < tr.PLAN_EXCERPT_CHARS
    assert whole in out.context
    assert "B" * tr.PLAN_EXCERPT_CHARS in out.context and "B" * (tr.PLAN_EXCERPT_CHARS + 1) not in out.context

def test_the_document_chunk_query_scores_exactly_over_that_documents_chunks():
    q = tr.Q_DOCUMENT_CHUNKS
    assert "(:PDFDocument {id: $document_id})-[:HAS_CHUNK]->(chunk:PDFChunk)" in q
    assert "vector.similarity.cosine(chunk.embedding, $emb)" in q and "queryNodes" not in q


def test_a_seeded_domain_plan_uses_the_domain_chunks_and_the_scoped_query_only_with_exclusions():
    seeded = tr.PlanConcept("qc-qubits-superposition", "Qubits, State Vectors, and Quantum Superposition",
                            domain="Quantum Computing")
    out, conn = run([result(seeded.id, seeded.name)], anchor=seeded)
    assert conn.queried(tr.Q_DOMAIN_CHUNKS)[0]["domain"] == "Quantum Computing" and out.material_kind == "domain"
    out, conn = run([result(seeded.id, seeded.name)], anchor=seeded, excluded=[COPY])
    assert conn.queried(tr.Q_DOMAIN_CHUNKS_SCOPED)[0]["excluded"] == [COPY]
    assert "NOT chunk.document_id IN $excluded" in tr.Q_DOMAIN_CHUNKS_SCOPED


def test_an_excluded_plan_document_gives_no_excerpts_and_says_so():
    out, conn = run([result(QB, "Quantum Bits")], excluded=[DOC])
    assert not conn.queried(tr.Q_DOCUMENT_CHUNKS) and out.chunk_ids == []
    assert any("excluded from this chat" in w for w in out.warnings)


def test_a_failed_chunk_lookup_is_a_warning_not_a_silent_empty_context():
    out, _ = run([result(QB, "Quantum Bits")], conn=Conn(fail={tr.Q_DOCUMENT_CHUNKS}))
    assert out.chunk_ids == [] and any("chunk lookup failed" in w for w in out.warnings)


# --------------------------------------------------------------------------- #
# Look-alike copies, anchor first, material coherence
# --------------------------------------------------------------------------- #

def test_regression_a_copy_of_a_plan_concept_is_replaced_by_the_plan_concept():
    conn = Conn(mastery={QB: 0.6927})
    out, conn = run([result(QB_COPY, "Quantum Bits", mastery=0.0), result(QB, "Quantum Bits"),
                     result(QCIRC, "Quantum Circuits")], conn=conn)
    assert out.concept_ids == [QB, QCIRC] and out.replaced_concept_ids == [QB_COPY]
    assert out.context.count("--- Concept: Quantum Bits ---") == 1
    assert conn.queried(tr.Q_PLAN_MASTERY) == [{"student_id": "stu", "ids": [QB]}]
    assert "Student Mastery: 69%" in out.context      # the plan concept's own score, not the copy's 0%


def test_the_anchor_comes_first_and_is_added_when_not_retrieved():
    out, _ = run([result(QCIRC, "Quantum Circuits"), result(QB, "Quantum Bits")])
    assert out.concept_ids[0] == QB and not out.anchor_added and out.anchor_concept_id == QB
    out, _ = run([result(QCIRC, "Quantum Circuits")])
    assert out.concept_ids == [QB, QCIRC] and out.anchor_added


def test_concepts_of_another_material_are_dropped():
    out, _ = run([result(QB, "Quantum Bits"), result(TCP, "TCP Connection Management and Handshakes")])
    assert out.concept_ids == [QB] and out.dropped_concept_ids == [TCP]
    assert "TCP" not in out.context


def test_a_free_question_follows_the_top_concepts_material():
    out, conn = run([result(QCIRC, "Quantum Circuits"), result(QB, "Quantum Bits")], anchor=None)
    assert out.concept_ids == [QCIRC, QB] and out.anchor_concept_id is None
    assert conn.queried(tr.Q_DOCUMENT_CHUNKS)[0]["document_id"] == DOC


def test_the_plan_materials_are_used_when_the_material_lookup_fails():
    out, _ = run([result(QB, "Quantum Bits")], conn=Conn(fail={tr.Q_CONCEPT_MATERIALS}))
    assert out.chunk_ids == ["c-1", "c-2"] and any("plan materials used" in w for w in out.warnings)


# --------------------------------------------------------------------------- #
# The gate
# --------------------------------------------------------------------------- #

def test_the_gate_fails_an_off_material_question_with_an_empty_context():
    out, _ = run([result(QB, "Quantum Bits")], anchor=None, enforce_gate=True, tau=0.5, scores=0.01)
    assert not out.passed and out.context == "" and out.gate_score == pytest.approx(0.01)
    out, _ = run([result(QB, "Quantum Bits")], anchor=None, enforce_gate=True, tau=0.5, scores=0.9)
    assert out.passed and out.context


def test_without_the_gate_no_tau_is_needed_and_with_it_one_is_required():
    out, _ = run([result(QB, "Quantum Bits")], scores=0.0)
    assert out.passed and out.tau_gate is None
    with pytest.raises(tr.GateNotCalibratedError):
        run([result(QB, "Quantum Bits")], enforce_gate=True, tau=None)


def test_no_retrieved_concept_and_no_anchor():
    out, _ = run([], anchor=None, enforce_gate=True, tau=0.5)
    assert not out.passed and out.warnings == ["no concepts retrieved"]


def test_the_live_wiring_reads_tau_only_when_the_gate_is_enforced(monkeypatch):
    monkeypatch.undo()  # the real retrieve_for_plan_chat_live (conftest serves it from the test's fake)
    import src.retrieval.hybrid as hybrid

    seen = {}
    monkeypatch.setattr(tr, "load_tau_gate", lambda: seen.setdefault("loaded", 0.4))
    monkeypatch.setattr(tr, "default_scorer", lambda: SimpleNamespace(score=lambda q, t, purpose: [0.9] * len(t)))
    monkeypatch.setattr(tr, "retrieve_for_plan_chat", lambda *a, **k: k)
    monkeypatch.setattr(hybrid, "HybridRetriever", lambda conn: "retriever")
    with document_scope.scoped([COPY]):
        kw = tr.retrieve_for_plan_chat_live(None, "q", "s", plan=PLAN, anchor=None, enforce_gate=False)
    assert kw["tau_gate"] is None and "loaded" not in seen and kw["excluded"] == [COPY]
    assert kw["retriever"] == "retriever" and kw["scorer"]("q", ["a", "b"]) == [0.9, 0.9]
    kw = tr.retrieve_for_plan_chat_live(None, "q", "s", plan=PLAN, anchor=None, enforce_gate=True)
    assert kw["tau_gate"] == 0.4 and kw["enforce_gate"] is True and kw["excluded"] == []


# --------------------------------------------------------------------------- #
# Materials-only concept search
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


def test_regression_concept_search_skips_built_in_courses_only_inside_a_plan_chats_materials():
    from src.retrieval.search import MATERIALS_CONCEPT_QUERY, SCOPED_CONCEPT_QUERY

    conn = RecordingConn()
    _searcher(conn).search_and_personalize("ok next", "me", top_k=3)
    plain, params = conn.calls[-1]
    assert "material" not in plain and "material_documents" not in params          # unchanged without a plan
    with document_scope.scoped([COPY]):
        _searcher(conn).search_and_personalize("ok next", "me", top_k=3)
    assert conn.calls[-1][0] == SCOPED_CONCEPT_QUERY                                # scope only: unchanged
    with document_scope.scoped([COPY]), document_scope.materials_only(Materials([DOC], ["Quantum Computing"])):
        _searcher(conn).search_and_personalize("ok next", "me", top_k=3)
    cypher, params = conn.calls[-1]
    assert cypher == MATERIALS_CONCEPT_QUERY and params["material_documents"] == [DOC]
    assert params["material_domains"] == ["Quantum Computing"] and params["excluded"] == [COPY]
    assert params["fetch_k"] == document_scope.MATERIALS_FETCH_K and params["top_k"] == 3
    assert "concept.source_document IN $material_documents" in cypher
    assert "concept.domain IN $material_domains" in cypher


def test_materials_without_a_scope_pass_an_empty_exclusion_list():
    conn = RecordingConn()
    with document_scope.materials_only(Materials([DOC])):
        _searcher(conn).search_and_personalize("q", "me", top_k=3)
    assert conn.calls[-1][1]["excluded"] == [] and conn.calls[-1][1]["material_domains"] == []


def test_materials_scope_is_set_reset_and_empty_means_no_filter():
    from langchain_core.runnables.config import ContextThreadPoolExecutor

    assert document_scope.active_materials() is None
    with document_scope.materials_only(Materials([DOC], [None, ""])):
        m = document_scope.active_materials()
        assert m.documents == frozenset({DOC}) and m.domains == frozenset()
        with ContextThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(document_scope.active_materials).result() is m
        with document_scope.materials_only(Materials()):
            assert document_scope.active_materials() is None
    assert document_scope.active_materials() is None
    assert Materials([DOC]).allows(source_document=DOC, domain=None)
    assert not Materials([DOC]).allows(source_document=None, domain="Computer Networks")


# --------------------------------------------------------------------------- #
# Visible documents (the API's materials) mirror the exclusions
# --------------------------------------------------------------------------- #

OWNERS = [{"id": DOC, "owners": ["me"]}, {"id": "pdf-other", "owners": ["you"]}, {"id": "pdf-mine-2", "owners": ["me"]}]
COURSES = [{"id": COPY, "courses": ["c-qc"]}, {"id": "pdf-db", "courses": ["c-db"]}]


@pytest.mark.parametrize("selection,allowed", [(None, ["c-qc"]), ([DOC], ["c-qc"]), ([], []), (None, [])])
def test_visible_documents_are_the_complement_of_the_excluded_ones(selection, allowed):
    excluded = document_scope.compute_excluded(OWNERS, "me", selection, COURSES, allowed)
    visible = document_scope.compute_visible(OWNERS, "me", selection, COURSES, allowed)
    assert set(excluded) | set(visible) == {r["id"] for r in OWNERS + COURSES}
    assert not set(excluded) & set(visible)


def test_scope_for_reads_once_and_fails_closed():
    answers = {document_scope.Q_UPLOAD_OWNERS: OWNERS, document_scope.Q_COURSE_MATERIALS: COURSES}
    conn = SimpleNamespace(query=lambda q, *a, **k: answers[q])
    excluded, visible = document_scope.scope_for(conn, "me", None, ["c-qc"])
    assert visible == sorted([DOC, "pdf-mine-2", COPY]) and excluded == sorted(["pdf-other", "pdf-db"])
    with pytest.raises(document_scope.DocumentScopeError):
        document_scope.scope_for(SimpleNamespace(query=lambda *a, **k: None), "me", None)


def test_chat_scope_adds_the_course_domains_only_while_enrolled(monkeypatch):
    import src.api.dependencies as deps
    from src.api.controllers.chat_controller import _chat_scope
    from src.courses import store as course_store

    answers = {document_scope.Q_UPLOAD_OWNERS: OWNERS, document_scope.Q_COURSE_MATERIALS: COURSES}
    monkeypatch.setattr(deps, "get_neo4j_connection",
                        lambda: SimpleNamespace(query=lambda q, *a, **k: answers[q], close=lambda: None))
    monkeypatch.setattr(course_store, "student_course_ids", lambda sid: ["c-qc"])
    monkeypatch.setattr(course_store, "get_course", lambda cid: {"domains": ["Quantum Computing"]})
    scope = _chat_scope("me", None, "c-qc")
    assert scope["material_domains"] == ["Quantum Computing"]
    assert scope["material_document_ids"] == sorted([DOC, "pdf-mine-2", COPY])
    assert scope["excluded"] == sorted(["pdf-other", "pdf-db"])
    assert _chat_scope("me", None, "c-gone")["material_domains"] == []          # not enrolled
    assert _chat_scope("me", None)["material_domains"] == []                     # untagged chat

    def down(cid):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(course_store, "get_course", down)
    assert _chat_scope("me", None, "c-qc")["material_domains"] == []             # logged, not refused


def test_initial_state_carries_the_materials():
    from src.agents.workflow import initial_state

    s = initial_state("hi", "me", material_document_ids=[DOC], material_domains=["Quantum Computing"])
    assert s["material_document_ids"] == [DOC] and s["material_domains"] == ["Quantum Computing"]
    assert initial_state("hi", "me")["material_document_ids"] == [] and initial_state("hi", "me")["material_domains"] == []
