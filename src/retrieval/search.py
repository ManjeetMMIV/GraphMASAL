import os
import logging
import threading
from contextlib import redirect_stderr
from contextlib import redirect_stdout
from functools import lru_cache
from io import StringIO
from typing import Any

from dotenv import load_dotenv

from src.graph.db import Neo4jConnection
from src.retrieval import document_scope
from src.retrieval.reranker import StructureAwareReranker

SCOPED_CONCEPT_QUERY = """
CALL db.index.vector.queryNodes('concept_embedding', $fetch_k, $embedding)
YIELD node AS concept, score AS similarity
WHERE concept.source_document IS NULL OR NOT concept.source_document IN $excluded
WITH concept, similarity
ORDER BY similarity DESC
LIMIT $top_k
OPTIONAL MATCH (s:Student {id: $student_id})-[r:HAS_MASTERY_OF]->(concept)
RETURN concept.id AS concept_id,
       concept.name AS name,
       concept.description AS description,
       similarity,
       COALESCE(r.score, 0.0) AS mastery_score
"""

# Plan chats (document_scope.materials_only): only concepts of the chat's materials, excluded uploads skipped.
MATERIALS_CONCEPT_QUERY = """
CALL db.index.vector.queryNodes('concept_embedding', $fetch_k, $embedding)
YIELD node AS concept, score AS similarity
WHERE (concept.source_document IS NULL OR NOT concept.source_document IN $excluded)
  AND ((concept.source_document IS NOT NULL AND concept.source_document IN $material_documents)
       OR (concept.domain IS NOT NULL AND concept.domain IN $material_domains))
WITH concept, similarity
ORDER BY similarity DESC
LIMIT $top_k
OPTIONAL MATCH (s:Student {id: $student_id})-[r:HAS_MASTERY_OF]->(concept)
RETURN concept.id AS concept_id,
       concept.name AS name,
       concept.description AS description,
       similarity,
       COALESCE(r.score, 0.0) AS mastery_score
"""


def _verbose_retrieval() -> bool:
    return os.getenv("GRAPHMASAL_VERBOSE_RETRIEVAL", "0").strip().lower() in {"1", "true", "yes", "on"}


def _quiet_hf_load_noise() -> None:
    logging.getLogger("transformers").setLevel(logging.ERROR)
    logging.getLogger("sentence_transformers").setLevel(logging.ERROR)


# Phase 4: the shared MiniLM model is used concurrently (the Tier-1 router and retrieval run in
# parallel graph branches). Hugging Face fast tokenizers are not safe to call from several threads
# at once ("Already borrowed"), so every encode of a shared model goes through this lock.
ENCODE_LOCK = threading.Lock()


def _get_sentence_transformer(model_name: str) -> Any:
    """The shared bi-encoder for ``model_name`` on the active backend (``GRAPHMASAL_MODEL_BACKEND``):
    a sentence-transformers model (``torch``, default) or ``OnnxSentenceEncoder`` (``onnx``, which
    never imports torch)."""
    from src.retrieval.onnx_models import get_model_backend, get_onnx_sentence_encoder

    if get_model_backend() == "onnx":
        return get_onnx_sentence_encoder(model_name)
    return _get_torch_sentence_transformer(model_name)


@lru_cache(maxsize=2)
def _get_torch_sentence_transformer(model_name: str) -> Any:
    from src.retrieval.onnx_models import log_model_load

    with log_model_load("sentence-encoder", model_name, "torch"):
        return _load_torch_sentence_transformer(model_name)


def _load_torch_sentence_transformer(model_name: str) -> Any:
    from sentence_transformers import SentenceTransformer

    verbose = _verbose_retrieval()
    if verbose:
        print(f"Loading HuggingFace model for search: {model_name}...")

    # Keep first-load model diagnostics quiet unless explicitly requested.
    if verbose:
        model = SentenceTransformer(model_name)
    else:
        _quiet_hf_load_noise()
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            model = SentenceTransformer(model_name)

    if verbose:
        print("Model loaded successfully.")
    return model

class SemanticSearch:
    def __init__(self, conn: Neo4jConnection, model_name: str = 'all-MiniLM-L6-v2', use_cross_encoder: bool = False, use_hyde: bool = False):
        self.conn = conn
        self.model = _get_sentence_transformer(model_name)
        self.reranker = StructureAwareReranker(conn, use_cross_encoder=use_cross_encoder)
        self.use_hyde = use_hyde
    
    def search_and_personalize(self, query_text: str, student_id: str, top_k: int = 3):
        # ── HyDE: transform query into a richer embedding target ──────────
        embedding_text = query_text
        if self.use_hyde:
            try:
                from src.retrieval.query_transform import hyde_augmented_query
                embedding_text = hyde_augmented_query(query_text)
                if _verbose_retrieval():
                    print(f"HyDE-augmented query: '{embedding_text[:120]}...'")
            except Exception:
                pass  # Fall back to raw query if HyDE fails

        if _verbose_retrieval():
            print(f"Embedding query: '{query_text}'")
        with ENCODE_LOCK:
            query_embedding = self.model.encode(embedding_text).tolist()
        
        # We query the vector index and simultaneously match the student's mastery IF it exists
        cypher_query = """
        CALL db.index.vector.queryNodes('concept_embedding', $top_k, $embedding)
        YIELD node AS concept, score AS similarity
        OPTIONAL MATCH (s:Student {id: $student_id})-[r:HAS_MASTERY_OF]->(concept)
        RETURN concept.id AS concept_id, 
               concept.name AS name, 
               concept.description AS description, 
               similarity, 
               COALESCE(r.score, 0.0) AS mastery_score
        """
        
        parameters = {
            "embedding": query_embedding,
            "top_k": top_k,
            "student_id": student_id
        }
        excluded = document_scope.excluded_documents()
        materials = document_scope.active_materials()
        if materials:
            # Plan chat: the chat's materials only (built-in courses outside them are not searched).
            cypher_query = MATERIALS_CONCEPT_QUERY
            parameters.update(fetch_k=max(document_scope.MATERIALS_FETCH_K, top_k), excluded=sorted(excluded or ()),
                              material_documents=sorted(materials.documents),
                              material_domains=sorted(materials.domains))
        elif excluded:
            # Per-chat document scope: skip concepts extracted from excluded uploads. More candidates
            # are fetched so the filter still leaves top_k (unscoped calls keep the query above).
            cypher_query = SCOPED_CONCEPT_QUERY
            parameters.update(fetch_k=max(document_scope.SCOPED_FETCH_K, top_k), excluded=sorted(excluded))
        
        results = self.conn.query(cypher_query, parameters)
        
        candidates = []
        if results:
            for record in results:
                candidates.append({
                    "concept_id": record["concept_id"],
                    "concept": record["name"],
                    "name": record["name"],
                    "description": record["description"],
                    "similarity": record["similarity"],
                    "mastery": record["mastery_score"]
                })

        if not candidates:
            return []

        reranked = self.reranker.rerank(query_text, student_id, candidates)
        return reranked[:top_k]

if __name__ == "__main__":
    load_dotenv()
    uri = os.getenv("NEO4J_URI")
    user = os.getenv("NEO4J_USERNAME")
    pwd = os.getenv("NEO4J_PASSWORD")

    if uri and user and pwd:
        conn = Neo4jConnection(uri, user, pwd)
        finder = SemanticSearch(conn)
        
        test_query = "How does the OS manage files?"
        student_id = "student_123" # Alice
        
        print("\n--- Search Results ---")
        results = finder.search_and_personalize(test_query, student_id)
        for r in results:
            print(f"Concept: {r['concept']} | Similarity: {r['similarity']:.4f} | Mastery: {r['mastery']:.2f}")
            
        conn.close()
    else:
        print("Neo4j configuration is missing.")
