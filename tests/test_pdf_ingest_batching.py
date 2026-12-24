"""Faster PDF ingestion: batched chunk writes, one embedding pass, parallel OCR, id constraints, and
skipping a re-upload of a document that is already fully stored.

Offline: the PDFs are built with PyMuPDF in memory, ``conn.query`` is scripted, and the embedding model,
the OCR call and the OpenAI client are fakes.
"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import fitz
import numpy as np
import pytest

from src.ingestion import pdf_pipeline
from src.ingestion.pdf_pipeline import (
    Q_EXISTING_INGEST,
    Q_LINK_EXISTING_CONCEPTS,
    Q_PDF_CHUNK_ID_CONSTRAINT,
    Q_PDF_DOCUMENT_ID_CONSTRAINT,
    Q_STORE_DOC_CONCEPTS,
    Q_UPSERT_CHUNKS,
    PdfEmbeddingPipeline,
    _chunk_page_text,
    document_id_for,
)

WORDS = "transport layer congestion window acknowledgement retransmission timeout segment"
CONCEPTS = [{"id": "tcp", "name": "TCP", "description": "A transport protocol."},
            {"id": "congestion", "name": "Congestion control", "description": "Rate adaptation."}]


def make_pdf(pages: list[str]) -> bytes:
    """One page per entry; an empty string makes a page with no text layer (it will be OCR'd)."""
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_textbox(fitz.Rect(36, 36, 576, 806), text, fontsize=7)
    data = doc.tobytes()
    doc.close()
    return data


def long_text(page: int, words: int = 260) -> str:
    return " ".join(f"{w}{page}" for w in (WORDS.split() * words)[:words])


class FakeModel:
    def __init__(self):
        self.calls = []

    def encode(self, texts, batch_size=None, **_):
        self.calls.append((list(texts) if not isinstance(texts, str) else texts, batch_size))
        if isinstance(texts, str):
            return np.array([float(len(texts)), 1.0])
        return np.array([[float(len(t)), float(i)] for i, t in enumerate(texts)])


class FakeConn:
    def __init__(self, existing=None):
        self.calls = []
        self.existing = existing

    def query(self, cypher, params=None):
        self.calls.append((cypher, params or {}))
        if cypher == Q_UPSERT_CHUNKS:
            return [{"n": len(params["rows"])}]
        if cypher == Q_STORE_DOC_CONCEPTS:
            return [{"id": c["id"]} for c in params["concepts"]]
        if cypher == Q_EXISTING_INGEST:
            return [self.existing] if self.existing is not None else []
        return []

    def of(self, cypher):
        return [p for q, p in self.calls if q == cypher]


class FakeOpenAI:
    """Stands in for ``openai.OpenAI``: the only chat call left in the pipeline is concept extraction."""
    instances = 0

    def __init__(self, **_):
        FakeOpenAI.instances += 1
        content = json.dumps(CONCEPTS)
        reply = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **_: reply))


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    import openai

    FakeOpenAI.instances = 0
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.delenv("GRAPHMASAL_FORCE_REINGEST", raising=False)
    monkeypatch.delenv("GRAPHMASAL_OCR_WORKERS", raising=False)
    monkeypatch.setattr(pdf_pipeline, "_ocr_page", lambda client, n, img: f"scanned words of page {n} " * 8)


def pipeline(conn, student_id="stu-1"):
    p = PdfEmbeddingPipeline.__new__(PdfEmbeddingPipeline)  # skip loading the embedding model
    p.conn, p.model, p.model_name, p.student_id = conn, FakeModel(), "fake", student_id
    return p


def expected_rows(data: bytes, document_id: str, ocr: dict[int, str]) -> list[dict]:
    """What the old loop wrote: each page's text (+ its OCR text), chunked per page, numbered from 1."""
    doc = fitz.open(stream=data, filetype="pdf")
    rows = []
    for i in range(len(doc)):
        text = doc[i].get_text("text") or ""
        if i in ocr:
            text += "\n" + ocr[i]
        for idx, chunk in enumerate(_chunk_page_text(text), start=1):
            rows.append({"id": f"{document_id}-p{i + 1}-c{idx}", "page_number": i + 1,
                         "chunk_number": idx, "content": chunk})
    doc.close()
    return rows


def written_rows(conn):
    return [r for params in conn.of(Q_UPSERT_CHUNKS) for r in params["rows"]]


# --------------------------------------------------------------------------- #
# Batched writes and one embedding pass
# --------------------------------------------------------------------------- #

def test_graph_query_count_does_not_grow_with_the_chunk_count():
    counts = {}
    for n_pages in (2, 30):
        conn = FakeConn()
        result = pipeline(conn).ingest_pdf_bytes("notes.pdf", make_pdf([long_text(i) for i in range(n_pages)]))
        assert result["chunk_count"] == len(written_rows(conn)) > n_pages  # several chunks per page
        counts[n_pages] = len(conn.calls)
    assert counts[2] == counts[30]


def test_chunks_are_written_in_batches(monkeypatch):
    monkeypatch.setattr(pdf_pipeline, "CHUNK_WRITE_BATCH", 7)
    conn = FakeConn()
    result = pipeline(conn).ingest_pdf_bytes("notes.pdf", make_pdf([long_text(i) for i in range(10)]))
    batches = conn.of(Q_UPSERT_CHUNKS)
    n = result["chunk_count"]
    assert len(batches) == -(-n // 7) and all(len(b["rows"]) <= 7 for b in batches)
    assert sum(len(b["rows"]) for b in batches) == n


def test_rows_match_the_old_per_page_chunking_and_numbering():
    pages = [long_text(1), "", "Short closing remark on page three about TCP fairness.", "", long_text(5)]
    data = make_pdf(pages)
    doc_id = document_id_for("notes.pdf", data)
    conn = FakeConn()
    p = pipeline(conn)
    result = p.ingest_pdf_bytes("notes.pdf", data)

    ocr = {1: f"scanned words of page 2 " * 8, 3: f"scanned words of page 4 " * 8}
    got = written_rows(conn)
    assert [{k: r[k] for k in ("id", "page_number", "chunk_number", "content")} for r in got] == \
        expected_rows(data, doc_id, {i: t.strip() for i, t in ocr.items()})
    assert all(len(r["embedding"]) == 2 for r in got)
    assert {params["document_id"] for params in conn.of(Q_UPSERT_CHUNKS)} == {doc_id}
    assert {params["file_name"] for params in conn.of(Q_UPSERT_CHUNKS)} == {"notes.pdf"}
    # one embedding pass for all chunks (the concept encodes come after, one per concept)
    assert p.model.calls[0][0] == [r["content"] for r in got]
    assert len(p.model.calls) == 1 + len(CONCEPTS)
    assert result["concept_count"] == len(CONCEPTS) and result["page_count"] == 5
    assert "reused" not in result


def test_failed_chunk_batch_is_not_counted(monkeypatch):
    conn = FakeConn()
    real = conn.query
    conn.query = lambda q, p=None: None if q == Q_UPSERT_CHUNKS else real(q, p)
    result = pipeline(conn).ingest_pdf_bytes("notes.pdf", make_pdf([long_text(1)]))
    assert result["chunk_count"] == 0


# --------------------------------------------------------------------------- #
# Parallel OCR
# --------------------------------------------------------------------------- #

def test_ocr_runs_concurrently_and_text_returns_to_its_own_page(monkeypatch):
    monkeypatch.setenv("GRAPHMASAL_OCR_WORKERS", "4")
    lock, state = threading.Lock(), {"now": 0, "max": 0}

    def slow_ocr(client, page_number, image_b64):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.02 * (10 - page_number))  # earlier pages finish last
        with lock:
            state["now"] -= 1
        return f"ocr page {page_number} " * 6

    monkeypatch.setattr(pdf_pipeline, "_ocr_page", slow_ocr)
    data = make_pdf(["" for _ in range(8)])
    conn = FakeConn()
    pipeline(conn).ingest_pdf_bytes("scan.pdf", data)

    rows = written_rows(conn)
    assert [r["page_number"] for r in rows] == list(range(1, 9))
    for r in rows:
        assert r["content"] == (f"ocr page {r['page_number']} " * 6).strip()
    assert 1 < state["max"] <= 4


def test_a_failed_ocr_page_is_skipped(monkeypatch):
    monkeypatch.setattr(pdf_pipeline, "_ocr_page",
                        lambda client, n, img: None if n == 2 else f"ocr page {n} " * 6)
    conn = FakeConn()
    pipeline(conn).ingest_pdf_bytes("scan.pdf", make_pdf(["", "", ""]))
    assert [r["page_number"] for r in written_rows(conn)] == [1, 3]


def test_ocr_workers_env(monkeypatch):
    for raw, want in (("8", 8), ("0", 1), ("x", pdf_pipeline.DEFAULT_OCR_WORKERS)):
        monkeypatch.setenv("GRAPHMASAL_OCR_WORKERS", raw)
        assert pdf_pipeline._ocr_workers() == want


# --------------------------------------------------------------------------- #
# Id constraints, schema set up once
# --------------------------------------------------------------------------- #

def test_schema_creates_chunk_and_document_id_constraints():
    conn = FakeConn()
    p = pipeline(conn)
    p.initialize_concept_schema()
    queries = [q for q, _ in conn.calls]
    assert Q_PDF_CHUNK_ID_CONSTRAINT in queries and Q_PDF_DOCUMENT_ID_CONSTRAINT in queries
    assert "REQUIRE c.id IS UNIQUE" in Q_PDF_CHUNK_ID_CONSTRAINT
    assert "REQUIRE d.id IS UNIQUE" in Q_PDF_DOCUMENT_ID_CONSTRAINT

    conn.calls.clear()
    p.ingest_pdf_bytes("notes.pdf", make_pdf([long_text(1)]))  # already set up: not run again
    assert Q_PDF_CHUNK_ID_CONSTRAINT not in [q for q, _ in conn.calls]


def test_ingest_without_prior_schema_setup_runs_it_once():
    conn = FakeConn()
    pipeline(conn).ingest_pdf_bytes("notes.pdf", make_pdf([long_text(1)]))
    assert [q for q, _ in conn.calls].count(Q_PDF_CHUNK_ID_CONSTRAINT) == 1


# --------------------------------------------------------------------------- #
# Re-upload of a stored document
# --------------------------------------------------------------------------- #

def test_reupload_of_a_fully_ingested_document_only_links_it():
    data = make_pdf([long_text(1), ""])
    doc_id = document_id_for("notes.pdf", data)
    conn = FakeConn(existing={"chunk_count": 12, "concept_count": 4})
    p = pipeline(conn, student_id="stu-9")
    result = p.ingest_pdf_bytes("notes.pdf", data)

    assert result == {"document_id": doc_id, "file_name": "notes.pdf", "page_count": 2, "chunk_count": 12,
                      "concept_count": 4, "sha256": result["sha256"], "reused": True}
    assert p.model.calls == [] and FakeOpenAI.instances == 0
    assert conn.of(Q_UPSERT_CHUNKS) == [] and conn.of(Q_STORE_DOC_CONCEPTS) == []
    assert conn.of(Q_LINK_EXISTING_CONCEPTS) == [{"student_id": "stu-9", "doc_id": doc_id}]
    uploaded = [p for q, p in conn.calls if "HAS_UPLOADED" in q]
    assert uploaded == [{"student_id": "stu-9", "document_id": doc_id}]


def test_reupload_for_a_course_material_adds_no_student_links():
    conn = FakeConn(existing={"chunk_count": 3, "concept_count": 2})
    result = pipeline(conn, student_id=None).ingest_pdf_bytes("notes.pdf", make_pdf([long_text(1)]))
    assert result["reused"] is True
    assert conn.of(Q_LINK_EXISTING_CONCEPTS) == []
    assert not [q for q, _ in conn.calls if "HAS_UPLOADED" in q]


@pytest.mark.parametrize("existing", [
    None,                                       # never stored
    {"chunk_count": 0, "concept_count": 0},     # document node only
    {"chunk_count": 40, "concept_count": 0},    # interrupted before (or failed at) concept extraction
])
def test_missing_or_partial_document_gets_a_full_ingest(existing):
    conn = FakeConn(existing=existing)
    p = pipeline(conn)
    result = p.ingest_pdf_bytes("notes.pdf", make_pdf([long_text(1)]))
    assert "reused" not in result and result["chunk_count"] > 0
    assert conn.of(Q_UPSERT_CHUNKS) and conn.of(Q_STORE_DOC_CONCEPTS)


def test_force_reingest_env_ignores_the_stored_copy(monkeypatch):
    monkeypatch.setenv("GRAPHMASAL_FORCE_REINGEST", "1")
    conn = FakeConn(existing={"chunk_count": 12, "concept_count": 4})
    result = pipeline(conn).ingest_pdf_bytes("notes.pdf", make_pdf([long_text(1)]))
    assert "reused" not in result
    assert conn.of(Q_EXISTING_INGEST) == [] and conn.of(Q_UPSERT_CHUNKS)
