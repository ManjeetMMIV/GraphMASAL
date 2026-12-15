"""
Per-chat document scope for the Tutor's retrieval.

Students upload PDFs; each upload becomes a ``PDFDocument`` with ``PDFChunk`` children, and the concepts
extracted from it carry ``Concept.source_document``. Retrieval used to search every concept and every
chunk in the database, so a chat about RAG could pull in an unrelated upload (or another student's).

A chat stores the uploads it uses (``sessions.document_ids``; ``None`` = all of the student's uploads).
For a turn, the API turns that into the set of *excluded* uploaded documents (other students' uploads
plus the student's own unselected ones) and the Tutor runs retrieval inside ``scoped(excluded)``.
``SemanticSearch`` and the PDF-excerpt lookup read ``excluded_documents()`` and skip concepts and chunks
of excluded documents. The built-in course corpus is never excluded (its documents have no uploader).

Outside ``scoped`` (benchmarks, the CLI) nothing is filtered and the queries are exactly as before.
The scope is a ``ContextVar``, so the Tutor's enrichment worker threads (``ContextThreadPoolExecutor``)
see it too.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterable, Iterator, Optional, Sequence

# With a scope the vector indexes are asked for more candidates, filtered, then cut back to the usual k.
SCOPED_FETCH_K = 25

_excluded: ContextVar[Optional[frozenset]] = ContextVar("graphmasal_excluded_documents", default=None)


class DocumentScopeError(RuntimeError):
    """The uploaded-document owners could not be read (``Neo4jConnection.query`` returned None)."""


@contextmanager
def scoped(excluded: Optional[Iterable[str]]) -> Iterator[None]:
    """Run retrieval with ``excluded`` document ids filtered out (None or empty: no filter)."""
    token = _excluded.set(frozenset(excluded) if excluded else None)
    try:
        yield
    finally:
        _excluded.reset(token)


def excluded_documents() -> Optional[frozenset]:
    """The excluded document ids of the active scope, or None when retrieval is unscoped."""
    return _excluded.get()


Q_UPLOAD_OWNERS = """
MATCH (s:Student)-[:HAS_UPLOADED]->(d:PDFDocument)
RETURN d.id AS id, collect(DISTINCT s.id) AS owners
"""


def compute_excluded(rows: Sequence[dict], student_id: str, selection: Optional[Sequence[str]]) -> list[str]:
    """Uploaded documents a chat must not see: other students' uploads and, when ``selection`` is a
    list, the student's own uploads that are not in it. ``selection=None`` means all own uploads."""
    chosen = None if selection is None else set(selection)
    excluded = []
    for row in rows:
        doc_id, owners = row["id"], set(row.get("owners") or [])
        if student_id not in owners or (chosen is not None and doc_id not in chosen):
            excluded.append(doc_id)
    return sorted(excluded)


def excluded_for(conn, student_id: str, selection: Optional[Sequence[str]]) -> list[str]:
    rows = conn.query(Q_UPLOAD_OWNERS)
    if rows is None:
        raise DocumentScopeError("uploaded-document owner lookup failed (query returned None)")
    return compute_excluded([dict(r) for r in rows], student_id, selection)
