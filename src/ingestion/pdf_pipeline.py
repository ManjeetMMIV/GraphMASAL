import base64
import hashlib
import logging
import os
import re
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import redirect_stderr, redirect_stdout
from functools import lru_cache
from io import BytesIO, StringIO
from typing import Any

from pypdf import PdfReader

from src.graph.db import Neo4jConnection
from src.retrieval.onnx_models import get_model_backend, get_onnx_sentence_encoder, log_model_load


def _verbose_pdf_ingestion() -> bool:
    return os.getenv("GRAPHMASAL_VERBOSE_INGESTION", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


OCR_MIN_TEXT_CHARS = 50     # a page with less text than this is treated as scanned and OCR'd
DEFAULT_OCR_WORKERS = 4     # concurrent vision-OCR calls (env GRAPHMASAL_OCR_WORKERS)
EMBED_BATCH_SIZE = 32       # the ONNX encoder caps this at its own (memory-bound) batch size
CHUNK_WRITE_BATCH = 200     # chunks per UNWIND write


def _env_flag(name: str) -> bool:
    return os.getenv(name, "0").strip().lower() in {"1", "true", "yes", "on"}


def _force_reingest() -> bool:
    """``GRAPHMASAL_FORCE_REINGEST=1``: re-ingest an upload even when the same document is already stored."""
    return _env_flag("GRAPHMASAL_FORCE_REINGEST")


def _ocr_workers() -> int:
    try:
        return max(1, int(os.getenv("GRAPHMASAL_OCR_WORKERS", str(DEFAULT_OCR_WORKERS))))
    except ValueError:
        return DEFAULT_OCR_WORKERS


def _slugify(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value.strip().lower()).strip("-")
    return value or "pdf"


def document_id_for(file_name: str, file_bytes: bytes) -> str:
    """The ``PDFDocument`` id a file gets: slug of its name + the first 12 hex digits of its sha256."""
    file_hash = hashlib.sha256(file_bytes).hexdigest()
    return f"pdf-{_slugify(PathSafe.stem(file_name))}-{file_hash[:12]}"


CONCEPT_ID_SEPARATOR = "::"


def concept_id_for(document_id: str, raw_id: str) -> str:
    """Id of a concept extracted from an upload: ``<document_id>::<slug>``.

    The LLM's ids are generic (``fairness``, ``tcp``), so without the prefix two uploads, or an upload
    and a curriculum concept, would share one node and the later write would overwrite the earlier.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", str(raw_id).strip().lower()).strip("-") or "concept"
    return f"{document_id}{CONCEPT_ID_SEPARATOR}{slug}"


# Creates each concept, or refreshes it only when this same document already owns it and it is not a
# curriculum concept. A node with that id from anywhere else is skipped, not overwritten. Returns the
# ids actually written.
Q_STORE_DOC_CONCEPTS = """
UNWIND $concepts AS c
OPTIONAL MATCH (existing:Concept {id: c.id})
WITH c, existing
WHERE existing IS NULL OR (existing.source_document = $doc_id AND existing.domain IS NULL)
MERGE (node:Concept {id: c.id})
SET node.name = c.name,
    node.description = c.desc,
    node.source_document = $doc_id,
    node.embedding = c.embedding,
    node.updated_at = datetime(),
    node.created_at = coalesce(node.created_at, datetime())
RETURN node.id AS id
"""


# Unique ids for chunks and documents: without them every ``MERGE (:PDFChunk {id})`` scans all chunks.
Q_PDF_CHUNK_ID_CONSTRAINT = "CREATE CONSTRAINT pdf_chunk_id IF NOT EXISTS FOR (c:PDFChunk) REQUIRE c.id IS UNIQUE"
Q_PDF_DOCUMENT_ID_CONSTRAINT = (
    "CREATE CONSTRAINT pdf_document_id IF NOT EXISTS FOR (d:PDFDocument) REQUIRE d.id IS UNIQUE"
)

# One write per batch of chunks (properties exactly as the old one-chunk-per-query write set them).
Q_UPSERT_CHUNKS = """
MATCH (d:PDFDocument {id: $document_id})
UNWIND $rows AS r
MERGE (c:PDFChunk {id: r.id})
SET c.document_id = $document_id,
    c.file_name = $file_name,
    c.page_number = r.page_number,
    c.chunk_number = r.chunk_number,
    c.content = r.content,
    c.embedding = r.embedding,
    c.updated_at = datetime(),
    c.created_at = coalesce(c.created_at, datetime())
MERGE (d)-[:HAS_CHUNK]->(c)
RETURN count(c) AS n
"""

# Is this document already stored, and how much of it: chunks, and the concepts it owns.
Q_EXISTING_INGEST = """
MATCH (d:PDFDocument {id: $document_id})
OPTIONAL MATCH (d)-[:HAS_CHUNK]->(ch:PDFChunk)
WITH d, count(ch) AS chunk_count
OPTIONAL MATCH (k:Concept {source_document: $document_id})
WHERE k.domain IS NULL
RETURN chunk_count, count(k) AS concept_count
"""

# A re-upload of a stored document: link the uploader to the concepts that document owns.
Q_LINK_EXISTING_CONCEPTS = """
MERGE (s:Student {id: $student_id})
WITH s
MATCH (node:Concept {source_document: $doc_id})
WHERE node.domain IS NULL
MERGE (s)-[:HAS_EXTRACTED]->(node)
"""


def _get_embedding_model(model_name: str) -> Any:
    """Ingestion's bi-encoder: under ``GRAPHMASAL_MODEL_BACKEND=onnx`` the shared ONNX copy (thread-safe,
    no torch); otherwise its own sentence-transformers copy, as before."""
    if get_model_backend() == "onnx":
        return get_onnx_sentence_encoder(model_name)
    return _get_torch_embedding_model(model_name)


@lru_cache(maxsize=2)
def _get_torch_embedding_model(model_name: str) -> Any:
    with log_model_load("sentence-encoder (ingestion)", model_name, "torch"):
        return _load_torch_embedding_model(model_name)


def _load_torch_embedding_model(model_name: str) -> Any:
    from sentence_transformers import SentenceTransformer

    verbose = _verbose_pdf_ingestion()
    if verbose:
        return SentenceTransformer(model_name)

    logging.getLogger("transformers").setLevel(logging.ERROR)
    logging.getLogger("sentence_transformers").setLevel(logging.ERROR)
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        return SentenceTransformer(model_name)


def _chunk_page_text(text: str, chunk_size: int = 900, overlap: int = 150) -> list[str]:
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if not cleaned:
        return []

    chunks: list[str] = []
    start = 0
    while start < len(cleaned):
        end = min(len(cleaned), start + chunk_size)
        if end < len(cleaned):
            split_at = cleaned.rfind(" ", start, end)
            if split_at > start + (chunk_size // 2):
                end = split_at

        chunk = cleaned[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(cleaned):
            break
        start = max(end - overlap, start + 1)

    return chunks


def _ocr_page(client: Any, page_number: int, image_b64: str) -> str | None:
    """Text of one page image from gpt-4o-mini vision, or None if the call failed (the page is then skipped)."""
    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Extract all readable text from this scanned document page. Return ONLY the extracted text, formatting it as cleanly as possible. If there is no text, return nothing."},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_b64}"}}
                    ]
                }
            ],
            max_tokens=2000
        )
        return (response.choices[0].message.content or "").strip()
    except Exception as e:
        print(f"DEBUG: OCR failed for Page {page_number}: {e}")
        return None


def _log_ingest_timing(file_name: str, pages: int, chunks: int, ocr_pages: int,
                       timings: dict, total: float, reused: bool = False) -> None:
    """One ``[ingest]`` line per document: sizes and wall-clock seconds per stage."""
    stages = " ".join(f"{k}={v:.2f}s" for k, v in timings.items())
    print(f"[ingest] file={file_name!r} pages={pages} chunks={chunks} ocr_pages={ocr_pages} "
          f"reused={reused} {stages} total={total:.2f}s", flush=True)


import fitz  # PyMuPDF

class PdfEmbeddingPipeline:
    def __init__(self, conn: Neo4jConnection, model_name: str = "all-MiniLM-L6-v2", student_id: str = None):
        self.conn = conn
        self.model_name = model_name
        self.student_id = student_id
        self.model = _get_embedding_model(model_name)

    def initialize_concept_schema(self) -> None:
        """Create the id constraints and the vector indexes for Concept and PDFChunk nodes."""
        self.conn.query(
            "CREATE CONSTRAINT concept_id IF NOT EXISTS FOR (c:Concept) REQUIRE c.id IS UNIQUE;"
        )
        self.conn.query(Q_PDF_DOCUMENT_ID_CONSTRAINT)
        self.conn.query(Q_PDF_CHUNK_ID_CONSTRAINT)
        self.conn.query(
            """
            CREATE VECTOR INDEX concept_embedding IF NOT EXISTS
            FOR (c:Concept) ON (c.embedding)
            OPTIONS {indexConfig: {
             `vector.dimensions`: 384,
             `vector.similarity_function`: 'cosine'
            }}
            """
        )
        # Bug 2 fix: index PDFChunk nodes so they can be retrieved semantically
        self.conn.query(
            """
            CREATE VECTOR INDEX pdf_chunk_embedding IF NOT EXISTS
            FOR (c:PDFChunk) ON (c.embedding)
            OPTIONS {indexConfig: {
             `vector.dimensions`: 384,
             `vector.similarity_function`: 'cosine'
            }}
            """
        )
        self._schema_ready = True  # ingest_pdf_bytes then skips it (callers already run it first)

    def _extract_and_store_concepts(
        self, document_id: str, file_name: str, all_chunks: list[str]
    ) -> int:
        """
        Use GPT to extract an ordered list of key concepts from the document chunks,
        then store them as Concept nodes with IS_PREREQUISITE_FOR edges in Neo4j.
        Returns the number of concepts created.
        """
        import os
        from openai import OpenAI

        if not all_chunks:
            return 0

        # Concatenate a representative sample of the document (max 6000 chars)
        sample_text = "\n\n".join(all_chunks)[:6000]

        client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))
        try:
            response = client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are an expert curriculum designer. Extract the key learning concepts "
                            "from the following document text. Return ONLY a JSON array of objects in "
                            "learning order (foundational first), where each object has:\n"
                            '  "id": a slugified lowercase string (e.g. "von-neumann-architecture"),\n'
                            '  "name": the human-readable concept name,\n'
                            '  "description": one sentence describing the concept.\n'
                            "Return 5–15 concepts. No markdown, just raw JSON."
                        ),
                    },
                    {"role": "user", "content": f"Document: {file_name}\n\n{sample_text}"},
                ],
                max_tokens=1200,
                temperature=0,
            )
        except Exception as e:
            logging.warning(f"Concept extraction LLM call failed: {e}")
            return 0

        raw = (response.choices[0].message.content or "").strip()

        import json
        try:
            # Strip optional markdown code fences
            if raw.startswith("```"):
                raw = raw.split("```")[1]
                if raw.startswith("json"):
                    raw = raw[4:]
            concepts: list[dict] = json.loads(raw)
        except Exception as e:
            logging.warning(f"Failed to parse concept JSON: {e}\nRaw: {raw[:300]}")
            return 0

        if not isinstance(concepts, list) or not concepts:
            return 0

        return self._store_concepts(document_id, file_name, concepts)

    def _store_concepts(self, document_id: str, file_name: str, concepts: list) -> int:
        """Write the LLM's concepts for ``document_id`` without touching any other Concept.

        Ids are namespaced (``concept_id_for``), and ``Q_STORE_DOC_CONCEPTS`` only creates a node or
        rewrites one this document already owns, so a curriculum concept or another upload's concept is
        never overwritten. Links and prerequisite edges use only the ids the write returned.
        """
        valid_concepts = []
        seen: set[str] = set()
        for concept in concepts:
            if not isinstance(concept, dict):
                continue
            raw_id = str(concept.get("id") or "").strip()
            c_name = str(concept.get("name") or "").strip()
            c_desc = str(concept.get("description") or "").strip()
            if not raw_id or not c_name:
                continue
            c_id = concept_id_for(document_id, raw_id)
            if c_id in seen:  # the LLM repeated an id: keep the first
                continue
            seen.add(c_id)
            embedding = self.model.encode(f"{c_name}. {c_desc}").tolist()
            valid_concepts.append({"id": c_id, "name": c_name, "desc": c_desc, "embedding": embedding})

        if not valid_concepts:
            return 0

        # 1. Create the concepts (or refresh this document's own); anything else is left alone.
        rows = self.conn.query(Q_STORE_DOC_CONCEPTS, {"concepts": valid_concepts, "doc_id": document_id})
        if rows is None:
            logging.warning(f"Storing concepts for '{file_name}' failed (query returned None).")
            return 0
        stored_ids = {r["id"] for r in rows}
        skipped = [c["id"] for c in valid_concepts if c["id"] not in stored_ids]
        if skipped:
            logging.warning(
                f"Skipped {len(skipped)} concept id(s) for '{file_name}' that belong to another "
                f"document or the curriculum: {skipped}"
            )
        stored = [c for c in valid_concepts if c["id"] in stored_ids]
        if not stored:
            return 0
        stored_list = [c["id"] for c in stored]

        # 2. Link the stored concepts to the student
        if self.student_id:
            self.conn.query(
                """
                MERGE (s:Student {id: $student_id})
                WITH s
                UNWIND $concept_ids AS cid
                MATCH (node:Concept {id: cid, source_document: $doc_id})
                MERGE (s)-[:HAS_EXTRACTED]->(node)
                """,
                {"student_id": self.student_id, "concept_ids": stored_list, "doc_id": document_id},
            )

        # 3. Prerequisite edges between consecutive stored concepts
        edges = [
            {"from_id": stored_list[i], "to_id": stored_list[i + 1]}
            for i in range(len(stored_list) - 1)
        ]
        if edges:
            self.conn.query(
                """
                UNWIND $edges AS edge
                MATCH (a:Concept {id: edge.from_id, source_document: $doc_id}),
                      (b:Concept {id: edge.to_id, source_document: $doc_id})
                MERGE (a)-[:IS_PREREQUISITE_FOR]->(b)
                """,
                {"edges": edges, "doc_id": document_id},
            )

        logging.info(f"Extracted and stored {len(stored)} concepts from '{file_name}'.")
        return len(stored)

    def _existing_ingest(self, document_id: str) -> dict | None:
        """Chunk and owned-concept counts of an already stored document, or None if it is not stored."""
        rows = self.conn.query(Q_EXISTING_INGEST, {"document_id": document_id})
        return dict(rows[0]) if rows else None

    def _link_existing_document(self, document_id: str) -> None:
        """Give this uploader the document's concepts, as a full ingest would (HAS_UPLOADED is already set)."""
        if self.student_id:
            self.conn.query(Q_LINK_EXISTING_CONCEPTS, {"student_id": self.student_id, "doc_id": document_id})

    def _ocr_pages(self, client: Any, doc: Any, page_indexes: list[int]) -> dict[int, str]:
        """Vision-OCR the given pages concurrently; returns page index -> text for the pages that succeeded.

        Pixmaps are rendered here, on the calling thread (PyMuPDF documents are not thread-safe), and at
        most ``2 * workers`` rendered pages are held at once, so a long scanned book does not sit in memory.
        """
        results: dict[int, str] = {}
        if not page_indexes:
            return results
        workers = _ocr_workers()
        pending: dict[Future, int] = {}

        def collect(done) -> None:
            for fut in done:
                page_index = pending.pop(fut)
                text = fut.result()
                if text is not None:
                    results[page_index] = text

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pdf-ocr") as pool:
            for page_index in page_indexes:
                if len(pending) >= 2 * workers:
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    collect(done)
                pix = doc[page_index].get_pixmap(dpi=150)
                image_b64 = base64.b64encode(pix.tobytes("png")).decode("utf-8")
                del pix
                pending[pool.submit(_ocr_page, client, page_index + 1, image_b64)] = page_index
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                collect(done)
        return results

    def _write_chunks(self, document_id: str, file_name: str, rows: list[dict]) -> int:
        """Upsert the chunks in batches of ``CHUNK_WRITE_BATCH``; returns how many were written."""
        written = 0
        for start in range(0, len(rows), CHUNK_WRITE_BATCH):
            batch = rows[start:start + CHUNK_WRITE_BATCH]
            result = self.conn.query(
                Q_UPSERT_CHUNKS, {"document_id": document_id, "file_name": file_name, "rows": batch}
            )
            if result is None:
                logging.warning(f"Writing chunks {start + 1}-{start + len(batch)} of '{file_name}' failed.")
                continue
            written += int(result[0]["n"]) if result else 0
        return written

    def ingest_pdf_bytes(self, file_name: str, file_bytes: bytes) -> dict:
        t_start = time.perf_counter()
        timings = {"parse_ocr": 0.0, "embed": 0.0, "write": 0.0, "concepts": 0.0}
        if not getattr(self, "_schema_ready", False):
            self.initialize_concept_schema()

        doc = fitz.open(stream=file_bytes, filetype="pdf")
        file_hash = hashlib.sha256(file_bytes).hexdigest()
        document_id = document_id_for(file_name, file_bytes)
        page_count_total = len(doc)

        self.conn.query(
            """
            MERGE (d:PDFDocument {id: $id})
            SET d.file_name = $file_name,
                d.sha256 = $sha256,
                d.page_count = $page_count,
                d.embedding_model = $embedding_model,
                d.updated_at = datetime(),
                d.created_at = coalesce(d.created_at, datetime())
            """,
            {
                "id": document_id,
                "file_name": file_name,
                "sha256": file_hash,
                "page_count": page_count_total,
                "embedding_model": self.model_name,
            },
        )

        if self.student_id:
            self.conn.query(
                """
                MERGE (s:Student {id: $student_id})
                WITH s
                MATCH (d:PDFDocument {id: $document_id})
                MERGE (s)-[:HAS_UPLOADED]->(d)
                """,
                {"student_id": self.student_id, "document_id": document_id}
            )

        # The same bytes under the same name were already fully ingested (chunks, then concepts: concepts
        # are written last, so having them means the chunk writes finished): link, don't redo.
        existing = None if _force_reingest() else self._existing_ingest(document_id)
        if existing and existing.get("chunk_count") and existing.get("concept_count"):
            doc.close()
            self._link_existing_document(document_id)
            _log_ingest_timing(file_name, page_count_total, int(existing["chunk_count"]), 0, timings,
                               time.perf_counter() - t_start, reused=True)
            return {
                "document_id": document_id,
                "file_name": file_name,
                "page_count": page_count_total,
                "chunk_count": int(existing["chunk_count"]),
                "concept_count": int(existing["concept_count"]),
                "sha256": file_hash,
                "reused": True,
            }

        from openai import OpenAI

        client = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))

        # Pass 1: text layer of every page; pages with negligible text go to vision OCR.
        t0 = time.perf_counter()
        page_texts: list[str] = []
        ocr_indexes: list[int] = []
        for page_index in range(page_count_total):
            page = doc[page_index]
            page_text = page.get_text("text") or ""
            page_texts.append(page_text)
            if len(page_text.strip()) < OCR_MIN_TEXT_CHARS:
                logging.warning(
                    f"DEBUG: Triggering OCR fallback for Page {page_index + 1} "
                    f"(text length: {len(page_text.strip())}, images: {len(page.get_images(full=True))})"
                )
                ocr_indexes.append(page_index)

        # Pass 2: OCR those pages concurrently, then put the text back on its own page.
        for page_index, ocr_text in self._ocr_pages(client, doc, ocr_indexes).items():
            page_texts[page_index] += "\n" + ocr_text
        doc.close()

        rows: list[dict] = []
        for page_index, page_text in enumerate(page_texts):
            for idx, chunk_text in enumerate(_chunk_page_text(page_text), start=1):
                rows.append({
                    "id": f"{document_id}-p{page_index + 1}-c{idx}",
                    "page_number": page_index + 1,
                    "chunk_number": idx,
                    "content": chunk_text,
                })
        all_chunk_texts = [r["content"] for r in rows]  # for concept extraction
        timings["parse_ocr"] = time.perf_counter() - t0

        # One embedding pass over the whole document.
        t0 = time.perf_counter()
        if rows:
            embeddings = self.model.encode(all_chunk_texts, batch_size=EMBED_BATCH_SIZE)
            for row, embedding in zip(rows, embeddings):
                row["embedding"] = embedding.tolist()
        timings["embed"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        chunk_count = self._write_chunks(document_id, file_name, rows)
        timings["write"] = time.perf_counter() - t0

        # Extract and store concepts from all collected chunks
        t0 = time.perf_counter()
        concept_count = self._extract_and_store_concepts(document_id, file_name, all_chunk_texts)
        timings["concepts"] = time.perf_counter() - t0
        _log_ingest_timing(file_name, page_count_total, chunk_count, len(ocr_indexes), timings,
                           time.perf_counter() - t_start)
        logging.info(f"Ingestion complete: {chunk_count} chunks, {concept_count} concepts for '{file_name}'")

        return {
            "document_id": document_id,
            "file_name": file_name,
            "page_count": page_count_total,
            "chunk_count": chunk_count,
            "concept_count": concept_count,
            "sha256": file_hash,
        }


    def list_recent_documents(self, limit: int = 10) -> list[dict]:
        match_clause = "MATCH (d:PDFDocument)"
        params = {"limit": limit}
        
        if self.student_id:
            match_clause = "MATCH (s:Student {id: $student_id})-[:HAS_UPLOADED]->(d:PDFDocument)"
            params["student_id"] = self.student_id

        records = self.conn.query(
            f"""
            {match_clause}
            OPTIONAL MATCH (d)-[:HAS_CHUNK]->(c:PDFChunk)
            RETURN d.id AS document_id,
                   d.file_name AS file_name,
                   d.page_count AS page_count,
                   count(c) AS chunk_count,
                   d.updated_at AS updated_at
            ORDER BY d.updated_at DESC
            LIMIT $limit
            """,
            params,
        )
        if not records:
            return []
            
        return [
            {
                "document_id": record["document_id"],
                "file_name": record["file_name"],
                "page_count": record["page_count"],
                "chunk_count": record["chunk_count"],
                "updated_at": str(record["updated_at"]),
            }
            for record in records
        ]


class PathSafe:
    @staticmethod
    def stem(file_name: str) -> str:
        normalized = file_name.replace("\\", "/").rsplit("/", 1)[-1]
        if "." in normalized:
            return normalized.rsplit(".", 1)[0]
        return normalized