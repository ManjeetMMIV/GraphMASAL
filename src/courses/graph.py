"""Neo4j reads and writes for courses. Each query is a module constant so tests can script answers.

``query`` fails loud: the frozen db layer returns None when a query raised, and a course page built
from a failed read would show made-up zeros.
"""
from __future__ import annotations

from typing import Any, Dict, List, Sequence

from fastapi import HTTPException

Q_DOMAINS = """
MATCH (c:Concept) WHERE c.domain IS NOT NULL
RETURN DISTINCT c.domain AS domain ORDER BY domain
"""

Q_COURSE_CONCEPTS = """
MATCH (c:Concept)
WHERE (c.domain IS NOT NULL AND c.domain IN $domains)
   OR (c.source_document IS NOT NULL AND c.source_document IN $document_ids)
RETURN c.id AS id, c.name AS name, c.domain AS domain, c.source_document AS source_document,
       c.description AS desc
"""

Q_MASTERY = """
MATCH (s:Student)-[r:HAS_MASTERY_OF]->(c:Concept)
WHERE s.id IN $student_ids AND c.id IN $concept_ids
RETURN s.id AS student_id, c.id AS concept_id, coalesce(r.score, 0.0) AS score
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
    from src.api.dependencies import get_neo4j_connection

    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=503, detail="Knowledge graph unavailable")
    return conn


def domains(conn) -> List[str]:
    return [r["domain"] for r in query(conn, Q_DOMAINS, {}, "domains")]


def concept_rows(conn, domains: Sequence[str], document_ids: Sequence[str]) -> List[Dict[str, Any]]:
    if not domains and not document_ids:
        return []
    return query(conn, Q_COURSE_CONCEPTS, {"domains": list(domains), "document_ids": list(document_ids)},
                 "course concepts")


def mastery(conn, student_ids: Sequence[str], concept_ids: Sequence[str]) -> Dict[str, Dict[str, float]]:
    out: Dict[str, Dict[str, float]] = {sid: {} for sid in student_ids}
    if not student_ids or not concept_ids:
        return out
    for r in query(conn, Q_MASTERY, {"student_ids": list(student_ids), "concept_ids": list(concept_ids)},
                   "mastery"):
        out.setdefault(r["student_id"], {})[r["concept_id"]] = float(r["score"] or 0.0)
    return out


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
