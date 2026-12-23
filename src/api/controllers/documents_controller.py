from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel
from fastapi import UploadFile
from starlette.concurrency import run_in_threadpool

from src.api.dependencies import get_neo4j_connection, bootstrap_student

# PdfEmbeddingPipeline is intentionally NOT imported here at module level.
# sentence_transformers (and PyTorch) take several seconds to load and consume
# hundreds of MB - importing them at startup causes Render's port-scan to time out.

class ExtractConceptsRequest(BaseModel):
    student_id: Optional[str] = None

class ResetRequest(BaseModel):
    # Defaults to the signed-in student; any other id is refused by the route.
    student_id: Optional[str] = None

Q_LIST_OWN_DOCUMENTS = """
MATCH (:Student {id: $student_id})-[:HAS_UPLOADED]->(d:PDFDocument)
OPTIONAL MATCH (d)-[:HAS_CHUNK]->(c:PDFChunk)
RETURN d.id AS document_id, d.file_name AS file_name, d.page_count AS page_count,
       count(c) AS chunk_count, d.updated_at AS updated_at
ORDER BY d.updated_at DESC
LIMIT $limit
"""


def _query(conn, cypher: str, params: dict, what: str) -> list:
    """``conn.query`` that fails loud: the frozen db layer returns None when a query raised."""
    rows = conn.query(cypher, params)
    if rows is None:
        raise HTTPException(status_code=503, detail=f"Knowledge graph query failed ({what})")
    return list(rows)


def own_document_ids(conn, student_id: str) -> list[str]:
    """Ids of the PDFs this student uploaded (the built-in course corpus has no uploader)."""
    rows = _query(conn, "MATCH (:Student {id: $student_id})-[:HAS_UPLOADED]->(d:PDFDocument) RETURN d.id AS id",
                  {"student_id": student_id}, "own documents")
    return [r["id"] for r in rows]


def list_documents_logic(student_id: str):
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        # A direct query: the ingestion pipeline (and its embedding model) is not needed to list files.
        rows = _query(conn, Q_LIST_OWN_DOCUMENTS, {"student_id": student_id, "limit": 50}, "list documents")
        docs = [{"document_id": r["document_id"], "file_name": r["file_name"], "page_count": r["page_count"],
                 "chunk_count": r["chunk_count"], "updated_at": str(r["updated_at"])} for r in rows]
        return {"documents": docs}
    finally:
        conn.close()


def extract_concepts_logic(student_id: str):
    bootstrap_student(student_id)
    
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        records = conn.query(
            """
            MATCH (s:Student {id: $student_id})-[:HAS_UPLOADED]->(d:PDFDocument)-[:HAS_CHUNK]->(c:PDFChunk)
            RETURN d.id AS doc_id, d.file_name AS file_name,
                   collect(c.content) AS chunks
            """,
            {"student_id": student_id}
        )
        if not records:
            return {"status": "ok", "message": "No PDFDocument nodes found for this student.", "total_concepts": 0}

        from src.ingestion.pdf_pipeline import PdfEmbeddingPipeline
        pipeline = PdfEmbeddingPipeline(conn, student_id=student_id)
        pipeline.initialize_concept_schema()

        total_concepts = 0
        results = []
        for rec in records:
            doc_id = rec["doc_id"]
            file_name = rec["file_name"]
            chunks = rec["chunks"] or []
            count = pipeline._extract_and_store_concepts(doc_id, file_name, chunks)
            total_concepts += count
            results.append({"file": file_name, "concepts_extracted": count})

        from src.pathing.graph_adapter import GraphAdapter
        GraphAdapter.invalidate_cache(student_id)

        return {"status": "ok", "total_concepts": total_concepts, "documents": results}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

async def upload_pdf_logic(student_id: str, file: UploadFile):
    """Read the upload, then ingest it on a worker thread.

    Ingestion is blocking and slow (model load, PyMuPDF, a vision-OCR call per scanned page, one Neo4j
    write per chunk, the concept-extraction LLM call). Run on the event loop it froze every other
    request, the health check included, until it finished.
    """
    bytes_data = await file.read()
    return await run_in_threadpool(ingest_upload, student_id, file.filename, bytes_data)


def ingest_upload(student_id: str, file_name: str, bytes_data: bytes):
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        bootstrap_student(student_id)
        from src.ingestion.pdf_pipeline import PdfEmbeddingPipeline
        pipeline = PdfEmbeddingPipeline(conn, student_id=student_id)
        pipeline.initialize_concept_schema()
        result = pipeline.ingest_pdf_bytes(file_name, bytes_data)
        from src.pathing.graph_adapter import GraphAdapter
        GraphAdapter.invalidate_cache(student_id)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

# --------------------------------------------------------------------------- #
# Deleting uploads (one, all, or as part of a reset): only the requesting student's own
# --------------------------------------------------------------------------- #

Q_DOC_OWNERS = """
MATCH (d:PDFDocument {id: $document_id})
OPTIONAL MATCH (o:Student)-[:HAS_UPLOADED]->(d)
RETURN collect(o.id) AS owners
"""
Q_DOC_CONCEPTS = """
MATCH (:Student {id: $student_id})-[:HAS_EXTRACTED]->(c:Concept)
WHERE c.source_document = $document_id
RETURN c.id AS id
"""
Q_UNLINK_EXTRACTED = """
MATCH (:Student {id: $student_id})-[e:HAS_EXTRACTED]->(c:Concept) WHERE c.id IN $concept_ids
DELETE e RETURN count(e) AS n
"""
Q_UNLINK_MASTERY = """
MATCH (:Student {id: $student_id})-[m:HAS_MASTERY_OF]->(c:Concept) WHERE c.id IN $concept_ids
DELETE m RETURN count(m) AS n
"""
Q_UNLINK_UPLOAD = """
MATCH (:Student {id: $student_id})-[u:HAS_UPLOADED]->(:PDFDocument {id: $document_id})
DELETE u RETURN count(u) AS n
"""
# The document and its chunks go only once nobody has it uploaded and no course holds it as material
# (the same file uploaded twice is one node: the id is a content hash). The guard is in the query itself.
Q_DELETE_CHUNKS = """
MATCH (d:PDFDocument {id: $document_id})
WHERE NOT EXISTS { MATCH (:Student)-[:HAS_UPLOADED]->(d) }
  AND NOT EXISTS { MATCH (:Course)-[:HAS_MATERIAL]->(d) }
MATCH (d)-[:HAS_CHUNK]->(c:PDFChunk)
DETACH DELETE c RETURN count(c) AS n
"""
Q_DELETE_DOCUMENT = """
MATCH (d:PDFDocument {id: $document_id})
WHERE NOT EXISTS { MATCH (:Student)-[:HAS_UPLOADED]->(d) }
  AND NOT EXISTS { MATCH (:Course)-[:HAS_MATERIAL]->(d) }
DETACH DELETE d RETURN count(d) AS n
"""
# Concepts extracted from the file that nobody else uses. Curriculum concepts (with a domain) and
# concepts that course chunks cover are never deleted.
Q_DELETE_ORPHAN_CONCEPTS = """
MATCH (c:Concept) WHERE c.id IN $concept_ids AND c.domain IS NULL
  AND NOT EXISTS { MATCH (:Student)-[:HAS_EXTRACTED]->(c) }
  AND NOT EXISTS { MATCH (:PDFChunk)-[:COVERS_CONCEPT]->(c) }
  AND NOT EXISTS { MATCH (:Course)-[:HAS_MATERIAL]->(:PDFDocument {id: c.source_document}) }
DETACH DELETE c RETURN count(c) AS n
"""


def _count(rows) -> int:
    return int(rows[0]["n"]) if rows else 0


def delete_document_for_student(conn, student_id: str, document_id: str) -> dict:
    """Remove one of ``student_id``'s uploads: the upload link, the student's links to (and progress on)
    the concepts extracted from it, and, when no other student has the same file, the document, its
    chunks and the concepts nobody else uses. 404 unless the student uploaded it (course PDFs never are).
    """
    owners_rows = _query(conn, Q_DOC_OWNERS, {"document_id": document_id}, "document owners")
    owners = set(owners_rows[0]["owners"]) if owners_rows else set()
    if student_id not in owners:
        raise HTTPException(status_code=404, detail="Document not found")
    ids = {"student_id": student_id, "document_id": document_id}
    concept_ids = [r["id"] for r in _query(conn, Q_DOC_CONCEPTS, ids, "document concepts")]
    cids = {**ids, "concept_ids": concept_ids}
    out = {
        "document_id": document_id,
        "concepts_unlinked": _count(_query(conn, Q_UNLINK_EXTRACTED, cids, "unlink concepts")),
        "mastery_removed": _count(_query(conn, Q_UNLINK_MASTERY, cids, "remove progress")),
    }
    _query(conn, Q_UNLINK_UPLOAD, ids, "unlink upload")
    shared = len(owners) > 1
    out["shared_with_other_students"] = shared
    out["chunks_deleted"] = 0 if shared else _count(_query(conn, Q_DELETE_CHUNKS, ids, "delete chunks"))
    out["document_deleted"] = False if shared else _count(_query(conn, Q_DELETE_DOCUMENT, ids, "delete document")) == 1
    out["concepts_deleted"] = _count(_query(conn, Q_DELETE_ORPHAN_CONCEPTS, cids, "delete concepts"))

    from src.storage.qa_store import forget_documents
    forget_documents(student_id, [document_id], concept_ids)
    from src.pathing.graph_adapter import GraphAdapter
    GraphAdapter.invalidate_cache(student_id)
    return out


def _with_connection(fn):
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        return fn(conn)
    finally:
        conn.close()


def delete_document_logic(student_id: str, document_id: str):
    return {"status": "success", **_with_connection(lambda c: delete_document_for_student(c, student_id, document_id))}


def _delete_all_own(conn, student_id: str) -> list[dict]:
    return [delete_document_for_student(conn, student_id, doc_id) for doc_id in own_document_ids(conn, student_id)]


def delete_all_documents_logic(student_id: str):
    results = _with_connection(lambda c: _delete_all_own(c, student_id))
    return {"status": "success", "documents_deleted": len(results), "documents": results}


def reset_data_logic(student_id: str):
    """Clear one student's data: their uploads (as ``delete_document_for_student``), memories, mastery,
    remaining concept links and chat history. The course corpus and other students are untouched
    (KNOWN_DATA_ISSUES S7: this used to delete every PDFChunk and PDFDocument in the database)."""
    def run(conn):
        docs = _delete_all_own(conn, student_id)
        sid = {"student_id": student_id}
        _query(conn, "MATCH (:Student {id: $student_id})-[:REMEMBERS]->(m:Memory) DETACH DELETE m", sid, "memories")
        _query(conn, "MATCH (:Student {id: $student_id})-[r:HAS_MASTERY_OF]->(:Concept) DELETE r", sid, "mastery")
        _query(conn, "MATCH (:Student {id: $student_id})-[r:HAS_EXTRACTED]->(:Concept) DELETE r", sid, "concept links")
        return docs

    docs = _with_connection(run)
    from src.storage.qa_store import delete_student_history
    turns_deleted = delete_student_history(student_id)
    from src.pathing.graph_adapter import GraphAdapter
    GraphAdapter.invalidate_cache(student_id)
    return {"status": "success",
            "message": f"All your data was cleared: memories, mastery, {len(docs)} uploaded PDF(s) "
                       f"and {turns_deleted} chat turns."}
