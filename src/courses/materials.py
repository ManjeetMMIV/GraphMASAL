"""Course materials: the file bytes live in GridFS; PDFs are also ingested into the knowledge graph as
``(:Course)-[:HAS_MATERIAL]->(:PDFDocument)`` so the Tutor can use them for enrolled students.

Ingestion is slow (embeddings + an LLM concept-extraction call), so the upload returns once the file is
stored and ``ingest_material`` runs afterwards as a background task; the page polls ``ingest_status``
(stored -> ingesting -> ingested | failed; non-PDF files are ``not_pdf``).

A background task dies with the process, so an ingestion the server restarted in the middle of (on
Render: an out-of-memory kill, a deploy, a free-tier spin-down) would stay ``stored``/``ingesting``
for ever. ``fail_interrupted_ingests`` runs at start-up and marks those failed, so the teacher sees it
and can upload the file again.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict

from fastapi import HTTPException

from src.courses import graph, store

logger = logging.getLogger(__name__)

MAX_BYTES = 25 * 1024 * 1024
ALLOWED_EXTENSIONS = {
    ".pdf": "application/pdf",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
MAX_TITLE_CHARS = 200


def check_upload(file_name: str, size: int) -> str:
    """The file's content type, or 4xx for an empty, too large or unsupported file."""
    name = os.path.basename((file_name or "").replace("\\", "/")).strip()
    ext = os.path.splitext(name)[1].lower()
    if not name or ext not in ALLOWED_EXTENSIONS:
        allowed = ", ".join(sorted(e.lstrip(".") for e in ALLOWED_EXTENSIONS))
        raise HTTPException(status_code=415, detail=f"Unsupported file type. Allowed: {allowed}")
    if size <= 0:
        raise HTTPException(status_code=422, detail="The file is empty")
    if size > MAX_BYTES:
        raise HTTPException(status_code=413, detail=f"Files can be at most {MAX_BYTES // (1024 * 1024)} MB")
    return ALLOWED_EXTENSIONS[ext]


def public_material(m: Dict[str, Any]) -> Dict[str, Any]:
    """The material as the API shows it (no GridFS id)."""
    keep = ("material_id", "course_id", "title", "file_name", "content_type", "size", "ingest_status",
            "ingest_error", "uploaded_at", "uploaded_by")
    return {k: m.get(k) for k in keep}


def store_material(course_id: str, teacher_id: str, file_name: str, data: bytes, title: str = "") -> Dict[str, Any]:
    content_type = check_upload(file_name, len(data))
    name = os.path.basename(file_name.replace("\\", "/")).strip()
    title = " ".join((title or "").split())[:MAX_TITLE_CHARS] or name
    gridfs_id = store.put_file(name, data, content_type)
    is_pdf = content_type == "application/pdf"
    return store.add_material({
        "course_id": course_id,
        "title": title,
        "file_name": name,
        "content_type": content_type,
        "size": len(data),
        "gridfs_id": gridfs_id,
        "kg_document_id": None,
        "ingest_status": "stored" if is_pdf else "not_pdf",
        "ingest_error": None,
        "uploaded_by": teacher_id,
    })


UNFINISHED_STATUSES = ("stored", "ingesting")
INTERRUPTED_ERROR = "Interrupted: the server restarted during ingestion. Delete the file and upload it again."


def fail_interrupted_ingests() -> int:
    """Start-up: no ingestion of this process can be running yet, so every unfinished one was cut off.

    Only safe with a single server process (Render runs one: ``WEB_CONCURRENCY=1``); with several, a
    starting worker could not tell another worker's live ingestion from a dead one, so it does nothing.
    """
    if int(os.getenv("WEB_CONCURRENCY", "1") or "1") != 1:
        logger.info("skipping interrupted-ingestion recovery: more than one server process")
        return 0
    n = store.fail_unfinished_ingests(list(UNFINISHED_STATUSES), INTERRUPTED_ERROR)
    if n:
        logger.warning("marked %d interrupted course-material ingestion(s) as failed", n)
    return n


def ingest_material(course_id: str, material_id: str) -> None:
    """Background task: ingest a stored PDF into the knowledge graph and record the outcome."""
    m = store.get_material(course_id, material_id)
    if not m or m.get("content_type") != "application/pdf":
        return
    store.update_material(material_id, {"ingest_status": "ingesting", "ingest_error": None})
    conn = None
    try:
        data = store.read_file(m["gridfs_id"])
        from src.ingestion.pdf_pipeline import PdfEmbeddingPipeline, document_id_for

        document_id = document_id_for(m["file_name"], data)
        conn = graph.connect()
        graph.query(conn, graph.Q_LINK_MATERIAL, {"course_id": course_id, "document_id": document_id,
                                                  "file_name": m["file_name"]}, "link material")
        store.update_material(material_id, {"kg_document_id": document_id})
        pipeline = PdfEmbeddingPipeline(conn, student_id=None)
        pipeline.initialize_concept_schema()
        result = pipeline.ingest_pdf_bytes(m["file_name"], data)
        store.update_material(material_id, {
            "ingest_status": "ingested",
            "chunk_count": result.get("chunk_count"),
            "concept_count": result.get("concept_count"),
        })
    except Exception as exc:  # recorded on the material and shown to the teacher
        logger.exception("course material ingestion failed (course=%s material=%s)", course_id, material_id)
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        store.update_material(material_id, {"ingest_status": "failed", "ingest_error": str(detail)[:500]})
    finally:
        if conn is not None:
            conn.close()


def delete_material(course_id: str, material: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"material_id": material["material_id"]}
    doc_id = material.get("kg_document_id")
    if doc_id:
        still_used = any(m.get("kg_document_id") == doc_id and m["material_id"] != material["material_id"]
                         for m in store.list_materials(course_id))
        if not still_used:
            conn = graph.connect()
            try:
                out.update(graph.unlink_material(conn, course_id, doc_id))
            finally:
                conn.close()
    if material.get("gridfs_id") is not None:
        store.delete_file(material["gridfs_id"])
    store.delete_material_record(material["material_id"])
    return out
