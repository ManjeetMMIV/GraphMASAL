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
Teachers' course materials are excluded unless the student is enrolled in the course (and, when the chat
is tagged with a course, unless it is that course).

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

# Course materials (a teacher's uploads): ``(:Course)-[:HAS_MATERIAL]->(:PDFDocument)``.
Q_COURSE_MATERIALS = """
MATCH (k:Course)-[:HAS_MATERIAL]->(d:PDFDocument)
RETURN d.id AS id, collect(DISTINCT k.id) AS courses
"""


def _split_documents(rows: Sequence[dict], student_id: str, selection: Optional[Sequence[str]],
                     course_rows: Sequence[dict] = (), allowed_courses: Iterable[str] = ()) -> tuple[list, list]:
    """(excluded, visible) uploaded documents of a chat; see ``compute_excluded`` for the rules."""
    chosen = None if selection is None else set(selection)
    allowed = set(allowed_courses or ())
    owners_of = {row["id"]: set(row.get("owners") or []) for row in rows}
    courses_of = {row["id"]: set(row.get("courses") or []) for row in course_rows}
    excluded, visible = [], []
    for doc_id in set(owners_of) | set(courses_of):
        by_upload = student_id in owners_of.get(doc_id, set()) and (chosen is None or doc_id in chosen)
        by_course = bool(courses_of.get(doc_id, set()) & allowed)
        (visible if by_upload or by_course else excluded).append(doc_id)
    return sorted(excluded), sorted(visible)


def compute_excluded(rows: Sequence[dict], student_id: str, selection: Optional[Sequence[str]],
                     course_rows: Sequence[dict] = (), allowed_courses: Iterable[str] = ()) -> list[str]:
    """Uploaded documents a chat must not see.

    - Student uploads: other students' uploads and, when ``selection`` is a list, the student's own
      uploads that are not in it. ``selection=None`` means all own uploads.
    - Course materials: every course document unless one of its courses is in ``allowed_courses``
      (the student's enrolled courses, or only the chat's course when the chat is tagged with one).

    A document that is both (the same file, so the same content-hash id) is visible when either rule
    allows it."""
    return _split_documents(rows, student_id, selection, course_rows, allowed_courses)[0]


def compute_visible(rows: Sequence[dict], student_id: str, selection: Optional[Sequence[str]],
                    course_rows: Sequence[dict] = (), allowed_courses: Iterable[str] = ()) -> list[str]:
    """The uploaded documents (own uploads, course materials) a chat may use: the complement of
    ``compute_excluded`` among uploaded documents. The built-in corpus (no uploader) is in neither."""
    return _split_documents(rows, student_id, selection, course_rows, allowed_courses)[1]


def _scope_rows(conn) -> tuple[list, list]:
    rows = conn.query(Q_UPLOAD_OWNERS)
    if rows is None:
        raise DocumentScopeError("uploaded-document owner lookup failed (query returned None)")
    course_rows = conn.query(Q_COURSE_MATERIALS)
    if course_rows is None:
        raise DocumentScopeError("course-material lookup failed (query returned None)")
    return [dict(r) for r in rows], [dict(r) for r in course_rows]


def excluded_for(conn, student_id: str, selection: Optional[Sequence[str]],
                 allowed_courses: Iterable[str] = ()) -> list[str]:
    rows, course_rows = _scope_rows(conn)
    return compute_excluded(rows, student_id, selection, course_rows, allowed_courses)


def scope_for(conn, student_id: str, selection: Optional[Sequence[str]],
              allowed_courses: Iterable[str] = ()) -> tuple[list[str], list[str]]:
    """(excluded, visible) uploaded documents of a chat, from one pair of lookups."""
    rows, course_rows = _scope_rows(conn)
    return _split_documents(rows, student_id, selection, course_rows, allowed_courses)


# --------------------------------------------------------------------------- #
# Plan-chat materials (src.agents.turn_intent, policy v2)
# --------------------------------------------------------------------------- #
# A chat with an active plan retrieves only from its materials: the documents and seeded domains of the
# plan's concepts, the chat's visible uploads and course materials, and the chat's course domains. The
# built-in courses outside them are not searched (live 2026-12-25: "ok next" in a quantum-computing PDF
# chat retrieved the built-in "TCP Connection Management" concept). Unset (every chat without a plan,
# benchmarks, the CLI): no filter, and the queries are exactly as before.

# Fetched from the vector index before the materials filter (the concept index holds about 80 nodes).
MATERIALS_FETCH_K = 100


class Materials:
    """The documents and seeded domains a plan chat may retrieve from."""

    __slots__ = ("documents", "domains")

    def __init__(self, documents: Iterable[str] = (), domains: Iterable[str] = ()):
        self.documents = frozenset(d for d in documents if d)
        self.domains = frozenset(d for d in domains if d)

    def __bool__(self) -> bool:
        return bool(self.documents or self.domains)

    def __repr__(self) -> str:
        return f"Materials(documents={sorted(self.documents)}, domains={sorted(self.domains)})"

    def allows(self, *, source_document: Optional[str], domain: Optional[str]) -> bool:
        return bool((source_document and source_document in self.documents) or (domain and domain in self.domains))


_materials: ContextVar[Optional[Materials]] = ContextVar("graphmasal_plan_materials", default=None)


@contextmanager
def materials_only(materials: Optional[Materials]) -> Iterator[None]:
    """Run retrieval restricted to ``materials`` (None or empty: no filter)."""
    token = _materials.set(materials if materials else None)
    try:
        yield
    finally:
        _materials.reset(token)


def active_materials() -> Optional[Materials]:
    """The materials of the active plan-chat scope, or None when retrieval is not restricted."""
    return _materials.get()
