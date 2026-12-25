"""Neo4j reads and writes for courses. Each query is a module constant so tests can script answers.

``query`` fails loud: the frozen db layer returns None when a query raised, and a course page built
from a failed read would show made-up zeros.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Sequence

from fastapi import HTTPException

Q_DOMAINS = """
MATCH (c:Concept) WHERE c.domain IS NOT NULL
RETURN DISTINCT c.domain AS domain ORDER BY domain
"""

# Every mastery edge of the course's students, whatever document the concept came from: the dashboard
# groups concepts by name (src.courses.analytics), so a student's own PDF counts as much as the course's.
Q_STUDENT_MASTERY = """
MATCH (s:Student)-[r:HAS_MASTERY_OF]->(c:Concept)
WHERE s.id IN $student_ids
RETURN s.id AS student_id, c.id AS concept_id, c.name AS name, coalesce(r.score, 0.0) AS score,
       toString(r.updated_at) AS updated_at
"""

# Names for the concept ids that doubts and plans mention (an id whose concept is gone is simply absent).
Q_CONCEPT_NAMES = """
MATCH (c:Concept) WHERE c.id IN $ids
RETURN c.id AS id, c.name AS name
"""

# Linked before ingestion starts, so a course PDF is never briefly visible as built-in corpus.
Q_LINK_MATERIAL = """
MERGE (k:Course {id: $course_id})
MERGE (d:PDFDocument {id: $document_id})
ON CREATE SET d.file_name = $file_name, d.created_at = datetime()
MERGE (k)-[:HAS_MATERIAL]->(d)
"""

Q_UNLINK_MATERIAL = """
MATCH (:Course {id: $course_id})-[m:HAS_MATERIAL]->(:PDFDocument {id: $document_id})
DELETE m RETURN count(m) AS n
"""

# The document goes only when no student uploaded the same file and no course still holds it.
_UNHELD = """NOT EXISTS { MATCH (:Student)-[:HAS_UPLOADED]->(d) }
  AND NOT EXISTS { MATCH (:Course)-[:HAS_MATERIAL]->(d) }"""

Q_DELETE_MATERIAL_CONCEPTS = f"""
MATCH (d:PDFDocument {{id: $document_id}}) WHERE {_UNHELD}
MATCH (c:Concept {{source_document: $document_id}})
WHERE c.domain IS NULL
  AND NOT EXISTS {{ MATCH (:Student)-[:HAS_EXTRACTED]->(c) }}
  AND NOT EXISTS {{ MATCH (:PDFChunk)-[:COVERS_CONCEPT]->(c) }}
DETACH DELETE c RETURN count(c) AS n
"""

Q_DELETE_MATERIAL_CHUNKS = f"""
MATCH (d:PDFDocument {{id: $document_id}}) WHERE {_UNHELD}
MATCH (d)-[:HAS_CHUNK]->(c:PDFChunk)
DETACH DELETE c RETURN count(c) AS n
"""

Q_DELETE_MATERIAL_DOCUMENT = f"""
MATCH (d:PDFDocument {{id: $document_id}}) WHERE {_UNHELD}
DETACH DELETE d RETURN count(d) AS n
"""

Q_DELETE_COURSE_NODE = """
MATCH (k:Course {id: $course_id}) WHERE NOT EXISTS { MATCH (k)-[:HAS_MATERIAL]->() }
DELETE k RETURN count(k) AS n
"""


def query(conn, cypher: str, params: Dict[str, Any], what: str) -> List[Dict[str, Any]]:
    rows = conn.query(cypher, params)
    if rows is None:
        raise HTTPException(status_code=503, detail=f"Knowledge graph query failed ({what})")
    return [dict(r) for r in rows]


def connect():
    """A new connection; the caller closes it (writes and ingestion use this)."""
    from src.api.dependencies import get_neo4j_connection

    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=503, detail="Knowledge graph unavailable")
    return conn


class _SharedReader:
    """The teacher dashboard's process-wide connection.

    Opening a driver costs 3-5 s against Aura (measured 2026-12-25) and every dashboard tab paid it. The
    driver is thread-safe and pools its own sessions. A failed query reconnects once and retries (Aura
    drops idle connections); a second failure is returned as None, which ``query`` turns into a 503."""

    def __init__(self):
        self._conn = None
        self._lock = threading.Lock()

    def _current(self):
        with self._lock:
            if self._conn is None:
                self._conn = connect()
            return self._conn

    def _discard(self, conn) -> None:
        with self._lock:
            if self._conn is conn:
                self._conn = None
        try:
            conn.close()
        except Exception:  # noqa: BLE001 - it is being discarded anyway
            pass

    def query(self, cypher, params=None):
        conn = self._current()
        rows = conn.query(cypher, params)
        if rows is None:
            self._discard(conn)
            rows = self._current().query(cypher, params)
        return rows

    def close(self) -> None:
        """Shared: a request never closes it."""


_READER = _SharedReader()


def reader() -> _SharedReader:
    """The shared read connection for the dashboard (do not close it)."""
    return _READER


def domains(conn) -> List[str]:
    return [r["domain"] for r in query(conn, Q_DOMAINS, {}, "domains")]


def mastery_rows(conn, student_ids: Sequence[str]) -> List[Dict[str, Any]]:
    """Every mastery edge of these students: student_id, concept_id, name, score, updated_at."""
    if not student_ids:
        return []
    return query(conn, Q_STUDENT_MASTERY, {"student_ids": list(student_ids)}, "mastery")


def concept_names(conn, concept_ids: Sequence[str]) -> Dict[str, str]:
    ids = sorted({c for c in concept_ids if c})
    if not ids:
        return {}
    return {r["id"]: r["name"] for r in query(conn, Q_CONCEPT_NAMES, {"ids": ids}, "concept names")
            if r.get("name")}


def _n(rows) -> int:
    return int(rows[0]["n"]) if rows else 0


def unlink_material(conn, course_id: str, document_id: str) -> Dict[str, int]:
    """Remove the course's link to a document, then the document itself (with its chunks and the
    concepts nobody else uses) when no student and no other course holds it."""
    ids = {"course_id": course_id, "document_id": document_id}
    out = {"unlinked": _n(query(conn, Q_UNLINK_MATERIAL, ids, "unlink material"))}
    doc = {"document_id": document_id}
    out["concepts_deleted"] = _n(query(conn, Q_DELETE_MATERIAL_CONCEPTS, doc, "delete material concepts"))
    out["chunks_deleted"] = _n(query(conn, Q_DELETE_MATERIAL_CHUNKS, doc, "delete material chunks"))
    out["document_deleted"] = _n(query(conn, Q_DELETE_MATERIAL_DOCUMENT, doc, "delete material document"))
    return out
