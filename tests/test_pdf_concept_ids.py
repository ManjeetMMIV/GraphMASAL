"""Concepts extracted from an upload never overwrite an existing Concept.

The LLM returns generic ids (``fairness``, ``additive-increase``). Before the fix the pipeline did
``MERGE (:Concept {id}) SET source_document = $doc_id, name = ..., embedding = ...``, so an upload could
rewrite a curriculum concept or another upload's concept. Now ids are ``<document_id>::<slug>`` and the
write only creates a node or refreshes one the same document owns.

Offline: no Neo4j (``conn.query`` is scripted), no embedding model, no OpenAI call.
"""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from src.ingestion import pdf_pipeline
from src.ingestion.pdf_pipeline import (
    Q_STORE_DOC_CONCEPTS,
    PdfEmbeddingPipeline,
    concept_id_for,
)

DOC_A, DOC_B = "pdf-tcp-notes-aaaaaaaaaaaa", "pdf-fair-queueing-bbbbbbbbbbbb"


class _Vec(list):
    def tolist(self):
        return list(self)


class _FakeModel:
    def encode(self, text):
        return _Vec([float(len(text)), 0.0])


class ScriptedConn:
    """Records every query. The concept write is answered by ``store_answer(params)``."""

    def __init__(self, store_answer):
        self.calls = []
        self.store_answer = store_answer

    def query(self, cypher, params=None):
        self.calls.append((cypher, params or {}))
        if cypher == Q_STORE_DOC_CONCEPTS:
            return self.store_answer(params)
        return []

    def calls_after_store(self):
        return [c for c in self.calls if c[0] != Q_STORE_DOC_CONCEPTS]


class GuardedGraph:
    """A tiny in-memory stand-in for the Concept nodes that applies the write's WHERE guard
    (``existing IS NULL OR (existing.source_document = $doc_id AND existing.domain IS NULL)``)."""

    def __init__(self, nodes):
        self.nodes = {n["id"]: dict(n) for n in nodes}

    def __call__(self, params):
        written = []
        for c in params["concepts"]:
            existing = self.nodes.get(c["id"])
            if existing is None or (existing.get("source_document") == params["doc_id"]
                                    and existing.get("domain") is None):
                node = self.nodes.setdefault(c["id"], {"id": c["id"]})
                node.update(name=c["name"], description=c["desc"], source_document=params["doc_id"],
                            embedding=c["embedding"])
                written.append({"id": c["id"]})
        return written


def _pipeline(conn, student_id="stu-1"):
    p = PdfEmbeddingPipeline.__new__(PdfEmbeddingPipeline)  # skip loading the embedding model
    p.conn, p.model, p.model_name, p.student_id = conn, _FakeModel(), "fake", student_id
    return p


CURRICULUM_FAIRNESS = {"id": "fairness", "name": "Fairness", "domain": "networks",
                       "source_document": None, "embedding": [9.9]}


# --------------------------------------------------------------------------- #
# Id namespacing
# --------------------------------------------------------------------------- #

def test_concept_ids_are_namespaced_by_document():
    assert concept_id_for(DOC_A, "fairness") == f"{DOC_A}::fairness"
    assert concept_id_for(DOC_A, "fairness") != concept_id_for(DOC_B, "fairness")
    assert concept_id_for(DOC_A, "fairness") != "fairness"


@pytest.mark.parametrize("raw,slug", [
    ("Additive Increase", "additive-increase"),
    ("  TCP/IP  ", "tcp-ip"),
    ("x::fairness", "x-fairness"),   # an LLM id cannot forge another document's namespace
    ("!!!", "concept"),
])
def test_llm_ids_are_slugified_inside_the_namespace(raw, slug):
    assert concept_id_for(DOC_A, raw) == f"{DOC_A}::{slug}"


# --------------------------------------------------------------------------- #
# The write itself
# --------------------------------------------------------------------------- #

def test_write_query_guards_against_overwriting_foreign_or_curriculum_concepts():
    q = " ".join(Q_STORE_DOC_CONCEPTS.split())
    assert "OPTIONAL MATCH (existing:Concept {id: c.id})" in q
    assert ("WHERE existing IS NULL OR (existing.source_document = $doc_id AND existing.domain IS NULL)"
            in q)
    assert q.index("WHERE existing IS NULL") < q.index("MERGE (node:Concept")
    assert "RETURN node.id AS id" in q


def test_upload_with_a_curriculum_id_leaves_the_curriculum_concept_untouched():
    graph = GuardedGraph([CURRICULUM_FAIRNESS])
    conn = ScriptedConn(graph)
    n = _pipeline(conn)._store_concepts(DOC_A, "a.pdf", [
        {"id": "fairness", "name": "Max-min fairness", "description": "Upload's view."},
    ])
    assert n == 1
    assert graph.nodes["fairness"] == CURRICULUM_FAIRNESS
    assert graph.nodes[f"{DOC_A}::fairness"]["source_document"] == DOC_A


def test_second_upload_with_the_same_llm_id_does_not_overwrite_the_first():
    graph = GuardedGraph([])
    _pipeline(ScriptedConn(graph))._store_concepts(DOC_A, "a.pdf", [
        {"id": "additive-increase", "name": "AIMD", "description": "From A."}])
    before = dict(graph.nodes[f"{DOC_A}::additive-increase"])
    _pipeline(ScriptedConn(graph), student_id="stu-2")._store_concepts(DOC_B, "b.pdf", [
        {"id": "additive-increase", "name": "Additive increase", "description": "From B."}])
    assert graph.nodes[f"{DOC_A}::additive-increase"] == before
    assert graph.nodes[f"{DOC_B}::additive-increase"]["source_document"] == DOC_B


def test_reingesting_the_same_document_refreshes_its_own_concepts():
    graph = GuardedGraph([{"id": f"{DOC_A}::tcp", "name": "old", "source_document": DOC_A}])
    n = _pipeline(ScriptedConn(graph))._store_concepts(DOC_A, "a.pdf", [
        {"id": "tcp", "name": "TCP", "description": "new"}])
    assert n == 1 and graph.nodes[f"{DOC_A}::tcp"]["name"] == "TCP"


@pytest.mark.parametrize("existing", [
    {"source_document": DOC_B},                               # another upload owns that exact id
    {"source_document": DOC_A, "domain": "networks"},         # promoted into the curriculum
    {"source_document": None},                                # built-in concept, no uploader
])
def test_existing_node_with_the_namespaced_id_but_another_owner_is_skipped(existing):
    node = {"id": f"{DOC_A}::tcp", "name": "keep", **existing}
    graph = GuardedGraph([node])
    conn = ScriptedConn(graph)
    n = _pipeline(conn)._store_concepts(DOC_A, "a.pdf", [
        {"id": "tcp", "name": "TCP", "description": "x"},
        {"id": "udp", "name": "UDP", "description": "y"}])
    assert n == 1
    assert graph.nodes[f"{DOC_A}::tcp"] == node
    # links and edges use only the concept that was written
    link = next(p for q, p in conn.calls_after_store() if "HAS_EXTRACTED" in q)
    assert link["concept_ids"] == [f"{DOC_A}::udp"]
    assert not any("IS_PREREQUISITE_FOR" in q for q, _ in conn.calls_after_store())


def test_links_and_edges_are_restricted_to_this_documents_concepts():
    conn = ScriptedConn(GuardedGraph([]))
    n = _pipeline(conn)._store_concepts(DOC_A, "a.pdf", [
        {"id": "a", "name": "A", "description": ""},
        {"id": "b", "name": "B", "description": ""},
        {"id": "c", "name": "C", "description": ""}])
    assert n == 3
    (link_q, link_p), (edge_q, edge_p) = conn.calls_after_store()
    assert "source_document: $doc_id" in link_q and link_p["doc_id"] == DOC_A
    assert link_p["concept_ids"] == [f"{DOC_A}::a", f"{DOC_A}::b", f"{DOC_A}::c"]
    assert "source_document: $doc_id" in edge_q and edge_p["doc_id"] == DOC_A
    assert edge_p["edges"] == [{"from_id": f"{DOC_A}::a", "to_id": f"{DOC_A}::b"},
                               {"from_id": f"{DOC_A}::b", "to_id": f"{DOC_A}::c"}]


def test_duplicate_llm_ids_are_written_once_and_make_no_self_edge():
    conn = ScriptedConn(GuardedGraph([]))
    n = _pipeline(conn)._store_concepts(DOC_A, "a.pdf", [
        {"id": "tcp", "name": "TCP", "description": ""},
        {"id": "TCP", "name": "TCP again", "description": ""},
        {"id": "udp", "name": "UDP", "description": ""}])
    assert n == 2
    store_params = conn.calls[0][1]
    assert [c["id"] for c in store_params["concepts"]] == [f"{DOC_A}::tcp", f"{DOC_A}::udp"]
    edge_p = next(p for q, p in conn.calls_after_store() if "IS_PREREQUISITE_FOR" in q)
    assert edge_p["edges"] == [{"from_id": f"{DOC_A}::tcp", "to_id": f"{DOC_A}::udp"}]


def test_failed_write_stores_nothing_and_links_nothing():
    conn = ScriptedConn(lambda params: None)
    assert _pipeline(conn)._store_concepts(DOC_A, "a.pdf", [
        {"id": "tcp", "name": "TCP", "description": ""}]) == 0
    assert conn.calls_after_store() == []


def test_no_student_means_no_has_extracted_link():
    conn = ScriptedConn(GuardedGraph([]))
    _pipeline(conn, student_id=None)._store_concepts(DOC_A, "a.pdf", [
        {"id": "tcp", "name": "TCP", "description": ""}])
    assert not any("HAS_EXTRACTED" in q for q, _ in conn.calls)


# --------------------------------------------------------------------------- #
# End to end through _extract_and_store_concepts (OpenAI scripted)
# --------------------------------------------------------------------------- #

def test_extract_and_store_namespaces_llm_output(monkeypatch):
    llm_json = json.dumps([
        {"id": "fairness", "name": "Fairness", "description": "Share bandwidth."},
        {"id": "additive-increase", "name": "Additive increase", "description": "Grow cwnd."},
    ])

    class FakeOpenAI:
        def __init__(self, **kw):
            msg = SimpleNamespace(content=llm_json)
            self.chat = SimpleNamespace(completions=SimpleNamespace(
                create=lambda **k: SimpleNamespace(choices=[SimpleNamespace(message=msg)])))

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=FakeOpenAI))
    graph = GuardedGraph([CURRICULUM_FAIRNESS])
    n = _pipeline(ScriptedConn(graph))._extract_and_store_concepts(DOC_A, "a.pdf", ["some text"])
    assert n == 2
    assert graph.nodes["fairness"] == CURRICULUM_FAIRNESS
    assert set(graph.nodes) == {"fairness", f"{DOC_A}::fairness", f"{DOC_A}::additive-increase"}
    assert pdf_pipeline.CONCEPT_ID_SEPARATOR == "::"
