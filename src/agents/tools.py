import atexit
import os
import threading
from contextlib import contextmanager
from typing import Literal

from dotenv import load_dotenv
from langchain_core.runnables.config import ContextThreadPoolExecutor
from langchain_core.tools import tool

from src.agents.guardrails import report_pipeline_warning

from src.graph.db import Neo4jConnection
from src.graph.student import StudentManager
from src.mastery.store import MasteryStore, describe_update
from src.mastery.tracker import Observation
from src.retrieval.hybrid import HybridRetriever
from src.retrieval.search import SemanticSearch
from src.retrieval import document_scope
from src.retrieval.tutor_retrieval import record_retrieval
from src.pathing.graph_adapter import GraphAdapter
from src.pathing.roadmap import compute_student_roadmap, format_roadmap_lines
from src.pathing.state import StateModeler
from src.pathing.msms import MSMSOptimizer

# ---------------------------------------------------------
# Global Initialization (for demo purposes)
# ---------------------------------------------------------
load_dotenv()
URI = os.getenv("NEO4J_URI", "")
USER = os.getenv("NEO4J_USERNAME", "")
PWD = os.getenv("NEO4J_PASSWORD", "")


_shared_lock = threading.Lock()
_shared_conn: Neo4jConnection | None = None


def get_connection():
    """The process-wide Neo4j connection (Phase 4).

    v1 built a new driver for every tool call, and ``Neo4jConnection.__init__`` runs
    ``verify_connectivity()``, so each call paid a full connection round trip to Aura (about 5-7 per
    turn). The driver is thread-safe and ``Neo4jConnection.query`` opens a session per call, so one
    connection is shared. A failed connection (``driver is None``) is returned but never cached, so
    the next call retries and callers fail exactly as before.
    """
    global _shared_conn
    with _shared_lock:
        if _shared_conn is not None and _shared_conn.driver is not None:
            return _shared_conn
        conn = Neo4jConnection(URI, USER, PWD)
        if conn.driver is not None:
            _shared_conn = conn
        return conn


def close_shared_connection() -> None:
    """Close the shared driver (registered with ``atexit``)."""
    global _shared_conn
    with _shared_lock:
        conn, _shared_conn = _shared_conn, None
    if conn is not None:
        conn.close()


atexit.register(close_shared_connection)


@contextmanager
def _managed_connection():
    """Yield the shared connection. It is no longer closed after each use: closing it would tear
    down the pool every other caller shares."""
    yield get_connection()


# ---------------------------------------------------------
# LangChain Tools
# ---------------------------------------------------------

# Absolute score write through the v1 path (StudentManager). Since Phase 3 no agent binds it: the
# Diagnoser and Tutor record evidence with the two tools below, and the mastery policy
# (GRAPHMASAL_MASTERY_POLICY, see src/mastery) turns evidence into scores with fail-loud writes.
@tool
def update_mastery_tool(student_id: str, concept_id: str, mastery_score: float) -> str:
    """
    Updates the Neo4j Graph with a new mastery score (0.0 to 1.0) for a specific concept.
    Call this when a student demonstrates understanding or misunderstanding of a concept.
    """
    with _managed_connection() as conn:
        manager = StudentManager(conn)
        manager.update_mastery(student_id, concept_id, mastery_score)
    return f"Successfully updated mastery for {student_id} on {concept_id} to {mastery_score}"


@tool
def record_misconception_tool(student_id: str, concept_id: str,
                              severity: Literal["minor", "moderate", "severe"]) -> str:
    """
    Records that the student asserted a misconception about one Knowledge Graph concept.
    severity: "minor" = a careless slip or a local inaccuracy in an otherwise sound statement;
    "moderate" = a clear misconception about one aspect of the concept;
    "severe" = a claim that contradicts the concept's core definition or a fundamental principle.
    """
    with _managed_connection() as conn:
        update = MasteryStore(conn).record_observation(student_id, concept_id, Observation.misconception(severity))
    return f"Recorded. {describe_update(update, student_id)}"


@tool
def record_correct_check_tool(student_id: str, concept_id: str) -> str:
    """
    Records that the student answered your Quick Check on this concept CORRECTLY.
    Use the exact concept_id of the concept the Quick Check was about.
    """
    with _managed_connection() as conn:
        update = MasteryStore(conn).record_observation(student_id, concept_id, Observation.correct_check())
    return f"Recorded. {describe_update(update, student_id)}"


@tool
def semantic_search_tool(query: str, student_id: str) -> str:
    """
    Searches the Neo4j knowledge graph using vector embeddings to find concepts relevant to a natural language query.
    Also retrieves the student's mastery of those concepts.
    """
    with _managed_connection() as conn:
        searcher = SemanticSearch(conn)
        results = searcher.search_and_personalize(query, student_id, top_k=3)

    if not results:
        return "No relevant concepts found."

    summary = "Found the following related concepts:\n"
    for r in results:
        graph_context = r.get("graph_context", {})
        prerequisites = ", ".join(graph_context.get("prerequisites", [])) or "None"
        unlocks = ", ".join(graph_context.get("unlocks", [])) or "None"
        summary += (
            f"- {r['concept']} (Similarity: {r['similarity']:.2f}, Student Mastery: {r['mastery']:.2f}, "
            f"Rerank: {r.get('rerank_score', 0.0):.2f}, Prerequisites: {prerequisites}, Unlocks: {unlocks})\n"
        )
    return summary


@tool
def hybrid_retrieval_tool(query: str, student_id: str) -> str:
    """
    Runs hybrid retrieval by combining vector search with graph neighborhood expansion and reranking.
    Returns enriched context including concept descriptions and relevant PDF chunk snippets
    so the tutor has real, grounded teaching material.
    """
    with _managed_connection() as conn:
        searcher = HybridRetriever(conn)
        results = searcher.retrieve(query, student_id, top_k=3)

        if not results:
            return "No relevant concepts found."

        # Phase 4: each result's enrichment (description compression, PDF-chunk lookup, snippet
        # compression) is independent, so the results are enriched concurrently instead of one
        # after another. Queries, prompts, thresholds and the output order are unchanged.
        # ContextThreadPoolExecutor copies contextvars, so LangChain callbacks (LangGraph streaming,
        # the eval usage tracker) still see every LLM call made in the worker threads.
        if len(results) == 1:
            blocks = [_enrich_result(conn, query, results[0])]
        else:
            with ContextThreadPoolExecutor(max_workers=min(ENRICH_WORKERS, len(results))) as pool:
                futures = [pool.submit(_enrich_result, conn, query, result) for result in results]
                blocks = [f.result() for f in futures]

        return "\n".join(["=== Retrieved Knowledge Context ===", *blocks])


ENRICH_WORKERS = 3
ENRICH_STAGE = "retrieval_enrichment"
Q_TOP_PDF_CHUNK = """
                        CALL db.index.vector.queryNodes('pdf_chunk_embedding', 3, $emb)
                        YIELD node AS chunk, score
                        WHERE score > 0.6
                        RETURN chunk.content AS content, chunk.id AS id
                        ORDER BY score DESC
                        LIMIT 1
                        """


# Per-chat document scope (src.retrieval.document_scope): the same lookup without excluded uploads.
Q_TOP_PDF_CHUNK_SCOPED = """
                        CALL db.index.vector.queryNodes('pdf_chunk_embedding', $fetch_k, $emb)
                        YIELD node AS chunk, score
                        WHERE score > 0.6
                          AND (chunk.document_id IS NULL OR NOT chunk.document_id IN $excluded)
                        RETURN chunk.content AS content, chunk.id AS id
                        ORDER BY score DESC
                        LIMIT 1
                        """


def _top_pdf_chunk(conn, embedding):
    excluded = document_scope.excluded_documents()
    if excluded:
        return conn.query(Q_TOP_PDF_CHUNK_SCOPED, {"emb": embedding, "fetch_k": document_scope.SCOPED_FETCH_K,
                                                   "excluded": sorted(excluded)})
    return conn.query(Q_TOP_PDF_CHUNK, {"emb": embedding})


def _enrich_result(conn, query: str, result: dict) -> str:
    """One retrieved concept as a context block (the v1 per-result loop body).

    Each enrichment step still falls back as in v1 (full description, no excerpt), but a failure
    is no longer silent: it is reported with ``report_pipeline_warning``, which reaches the
    Tutor's ``pipeline_warnings`` (and the client) even from the worker threads."""
    from src.retrieval.compressor import compress_context

    concept = result.get("concept", "?")
    # Phase 5: record what this block is built from (a no-op unless a trace collector is open).
    record_retrieval(concept_ids=[result.get("concept_id")])
    neighborhood = result.get("graph_neighborhood", {})
    prerequisites = ", ".join(neighborhood.get("prerequisites", [])) or "None"
    downstream = ", ".join(neighborhood.get("downstream", [])) or "None"

    # Bug 1 fix: include actual description text, not just concept name
    description = result.get("description") or "(no description)"

    # ── Contextual Compression: compress description to remove noise ──
    try:
        compressed_desc = compress_context(query, description)
        if compressed_desc.strip():
            description = compressed_desc
    except Exception as exc:  # fall back to the full description, and say so
        report_pipeline_warning(ENRICH_STAGE, f"description compression for {concept!r} failed "
                                              f"({type(exc).__name__}: {exc}); full description used")

    # Bug 2 fix: attempt to fetch top PDF chunk via the concept's own embedding
    chunk_text = ""
    embedding = result.get("embedding")
    if embedding:
        try:
            chunk_rows = _top_pdf_chunk(conn, embedding)
        except Exception as exc:  # no excerpt, and say so
            chunk_rows = []
            report_pipeline_warning(ENRICH_STAGE, f"PDF-chunk lookup for {concept!r} failed "
                                                  f"({type(exc).__name__}: {exc}); no document excerpt")
        if chunk_rows is None:
            # The frozen db layer returns None when the query raised (it only prints the error),
            # e.g. when the pdf_chunk_embedding index does not exist.
            report_pipeline_warning(ENRICH_STAGE, f"PDF-chunk lookup for {concept!r} failed (query returned None); "
                                                  f"no document excerpt")
        elif chunk_rows and chunk_rows[0].get("content"):
            record_retrieval(chunk_ids=[chunk_rows[0].get("id")])
            raw_snippet = chunk_rows[0]["content"][:500].strip()
            # ── Compress the PDF chunk too ──
            try:
                compressed_snippet = compress_context(query, raw_snippet)
                if compressed_snippet.strip():
                    raw_snippet = compressed_snippet
            except Exception as exc:  # keep the uncompressed excerpt, and say so
                report_pipeline_warning(ENRICH_STAGE, f"excerpt compression for {concept!r} failed "
                                                      f"({type(exc).__name__}: {exc}); uncompressed excerpt used")
            chunk_text = f'\n  📄 Relevant document excerpt: "{raw_snippet}"'

    return (
        f"\n--- Concept: {result['concept']} ---"
        f"\n  Description: {description}"
        f"\n  Student Mastery: {result['mastery']:.0%} | Hybrid Score: {result.get('hybrid_score', 0.0):.2f}"
        f"\n  Prerequisites: {prerequisites}"
        f"\n  Unlocks next: {downstream}"
        f"{chunk_text}"
    )


@tool
def recall_memory_tool(query: str, student_id: str) -> str:
    """
    Recalls relevant long-term memory for the student so the tutor can maintain context across sessions.
    """
    with _managed_connection() as conn:
        manager = StudentManager(conn)
        memories = manager.recall_memories(student_id, query, limit=3)

    if not memories:
        return "No relevant long-term memory found."

    lines = ["Relevant long-term memory:"]
    for memory in memories:
        topics = ", ".join(memory.get("topics", [])) or "None"
        lines.append(
            f"- [{memory['memory_type']}] {memory['content']} (Topics: {topics}, Score: {memory['score']:.2f})"
        )
    return "\n".join(lines)


@tool
def store_memory_tool(student_id: str, memory_type: str, content: str, topics: str = "", importance: float = 0.5) -> str:
    """
    Stores a durable memory entry for the student so future turns can reuse context.
    """
    with _managed_connection() as conn:
        manager = StudentManager(conn)
        parsed_topics = [topic.strip() for topic in topics.split(",") if topic.strip()]
        manager.store_memory(student_id, memory_type, content, parsed_topics, importance)
    return "Memory stored successfully."


@tool
def generate_paths_tool(student_id: str) -> str:
    """
    Calculates the mathematically optimal learning paths for a student based on what they already know (Sources)
    and what they need to learn (Sinks), considering concept difficulty and fanout.
    """
    with _managed_connection() as conn:
        roadmap = compute_student_roadmap(conn, student_id)
        if not roadmap["paths"]:
            return "No valid learning paths could be generated."

        result = "Calculated Optimal Paths:\n"
        for line in format_roadmap_lines(roadmap):
            result += f"{line}\n"

        return result
