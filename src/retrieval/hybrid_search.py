"""
Hybrid chunk search: BM25 + Neo4j dense vectors, fused with Reciprocal Rank Fusion
==================================================================================
Both retrievers search the same corpus: the ``PDFChunk`` nodes in Neo4j.

- Lexical: ``rank_bm25.BM25Okapi``, an in-memory index built once from
  ``MATCH (c:PDFChunk)``, using a deterministic lowercase word tokenizer with a small
  English stopword list.
- Dense: the native 384-d ``pdf_chunk_embedding`` vector index, queried with the
  ``all-MiniLM-L6-v2`` query embedding.
- Fusion: RRF, ``score(d) = sum_r 1 / (k + rank_r(d))`` with ranks starting at 1
  (Cormack et al., 2009). Ties break by chunk id, so results are deterministic.

``dense_only`` serves the dense_only benchmark arm. ``search`` gives the fused
candidates that the cross-encoder reranks.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

DENSE_CHUNK_INDEX = "pdf_chunk_embedding"

DENSE_CHUNK_CYPHER = f"""
CALL db.index.vector.queryNodes('{DENSE_CHUNK_INDEX}', $k, $embedding)
YIELD node AS chunk, score
RETURN chunk.id AS id, chunk.content AS content, chunk.domain AS domain,
       chunk.page_number AS page_number, chunk.document_id AS document_id, score
ORDER BY score DESC, id ASC
"""

CORPUS_CYPHER = """
MATCH (c:PDFChunk)
WHERE c.content IS NOT NULL AND c.id IS NOT NULL
RETURN c.id AS id, c.content AS content, c.domain AS domain,
       c.page_number AS page_number, c.document_id AS document_id
ORDER BY c.id
"""

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
STOPWORDS = frozenset(
    """a an and are as at be been being but by can could did do does doing for from had has have
    having he her here hers him his how i if in into is it its itself me more most my no nor not of
    on once only or other our ours out over own same she should so some such than that the their
    theirs them then there these they this those through to too under until up very was we were
    what when where which while who whom why will with would you your yours""".split()
)


def tokenize(text: str) -> list[str]:
    """Lowercase unicode word tokens, stopwords removed (deterministic)."""
    return [t for t in _TOKEN_RE.findall((text or "").lower()) if t not in STOPWORDS]


def reciprocal_rank_fusion(rankings: Sequence[Sequence[str]], k: int = 60) -> list[tuple[str, float]]:
    """Fuse ranked id lists with RRF. Ranks start at 1; duplicate ids within one list count once
    (first position). Returns ``(id, score)`` sorted by score desc, then id asc."""
    if k < 0:
        raise ValueError("rrf k must be >= 0")
    scores: dict[str, float] = {}
    for ranking in rankings:
        seen: set[str] = set()
        for rank, doc_id in enumerate(ranking, start=1):
            if doc_id in seen:
                continue
            seen.add(doc_id)
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def run_query(conn, cypher: str, params: dict[str, Any] | None = None) -> list:
    """``conn.query`` that raises instead of returning ``None``. The project's
    ``Neo4jConnection.query`` swallows errors, which would otherwise look like an empty result."""
    rows = conn.query(cypher, params or {})
    if rows is None:
        raise RuntimeError("Neo4j query failed (see the 'Query failed:' message above)")
    return rows


def _row(row: Any, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    content: str
    domain: str | None = None
    page_number: int | None = None
    document_id: str | None = None


@dataclass
class Candidate:
    """One retrievable unit (a PDF chunk, or a concept card added by graph expansion)."""
    chunk_id: str
    content: str
    domain: str | None = None
    source: str = "hybrid"            # hybrid | dense | hyde | graph_concept | graph_prereq_chunk
    dense_rank: int | None = None
    dense_score: float | None = None
    bm25_rank: int | None = None
    bm25_score: float | None = None
    rrf_score: float | None = None
    ce_score: float | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id, "domain": self.domain, "source": self.source,
            "dense_rank": self.dense_rank, "dense_score": self.dense_score,
            "bm25_rank": self.bm25_rank, "bm25_score": self.bm25_score,
            "rrf_score": self.rrf_score, "ce_score": self.ce_score,
        }


@dataclass
class SearchResult:
    candidates: list[Candidate]
    embedding: list[float] | None
    timings_ms: dict[str, float]

    @property
    def total_ms(self) -> float:
        return sum(self.timings_ms.values())


class BM25Index:
    """In-memory Okapi BM25 over a fixed chunk corpus."""

    def __init__(self, chunks: Sequence[Chunk], *, k1: float = 1.5, b: float = 0.75):
        from rank_bm25 import BM25Okapi

        if not chunks:
            raise ValueError("BM25Index needs a non-empty corpus")
        t0 = time.perf_counter()
        self.chunks = sorted(chunks, key=lambda c: c.chunk_id)
        self.by_id = {c.chunk_id: c for c in self.chunks}
        if len(self.by_id) != len(self.chunks):
            raise ValueError("duplicate chunk ids in BM25 corpus")
        self.k1, self.b = k1, b
        self._bm25 = BM25Okapi([tokenize(c.content) for c in self.chunks], k1=k1, b=b)
        self.build_ms = (time.perf_counter() - t0) * 1000
        h = hashlib.sha256()
        for c in self.chunks:
            h.update(c.chunk_id.encode("utf-8") + b"\x00" + c.content.encode("utf-8") + b"\x00")
        self.corpus_sha256 = h.hexdigest()

    @classmethod
    def from_neo4j(cls, conn, **kwargs: Any) -> "BM25Index":
        rows = run_query(conn, CORPUS_CYPHER)
        chunks = [Chunk(r["id"], r["content"], _row(r, "domain"), _row(r, "page_number"), _row(r, "document_id"))
                  for r in rows]
        return cls(chunks, **kwargs)

    def __len__(self) -> int:
        return len(self.chunks)

    def search(self, query: str, k: int) -> list[tuple[str, float]]:
        """Top-k ``(chunk_id, score)`` with score > 0, sorted by score desc, then id asc."""
        tokens = tokenize(query)
        if not tokens or k <= 0:
            return []
        scores = self._bm25.get_scores(tokens)
        ranked = sorted(((c.chunk_id, float(s)) for c, s in zip(self.chunks, scores) if s > 0),
                        key=lambda kv: (-kv[1], kv[0]))
        return ranked[:k]

    def describe(self) -> dict[str, Any]:
        return {"n_chunks": len(self), "corpus_sha256": self.corpus_sha256, "build_ms": round(self.build_ms, 3),
                "k1": self.k1, "b": self.b, "tokenizer": "lowercase \\w+ minus stopwords"}


def default_embed_fn(model_name: str = "all-MiniLM-L6-v2") -> Callable[[str], list[float]]:
    """The same cached MiniLM loader the app's ``SemanticSearch`` uses. The model is shared with
    the router and retrieval, whose fast tokenizer is not thread-safe, so every encode holds
    ``ENCODE_LOCK``."""
    from src.retrieval.search import ENCODE_LOCK, _get_sentence_transformer

    model = _get_sentence_transformer(model_name)

    def embed(text: str) -> list[float]:
        with ENCODE_LOCK:
            return model.encode(text).tolist()

    return embed


class HybridChunkSearch:
    """BM25 + dense vector search over ``PDFChunk`` nodes, fused with RRF."""

    def __init__(self, conn, bm25: BM25Index, embed_fn: Callable[[str], list[float]], *,
                 candidate_k: int = 20, rrf_k: int = 60):
        self.conn = conn
        self.bm25 = bm25
        self.embed_fn = embed_fn
        self.candidate_k = candidate_k
        self.rrf_k = rrf_k

    def embed(self, text: str) -> tuple[list[float], float]:
        t0 = time.perf_counter()
        vec = list(self.embed_fn(text))
        return vec, (time.perf_counter() - t0) * 1000

    def _dense(self, embedding: list[float], k: int) -> tuple[list, float]:
        t0 = time.perf_counter()
        rows = run_query(self.conn, DENSE_CHUNK_CYPHER, {"k": k, "embedding": embedding})
        return rows, (time.perf_counter() - t0) * 1000

    def dense_only(self, query: str, k: int = 3) -> SearchResult:
        """Plain dense top-k (the ``dense_only`` arm)."""
        embedding, embed_ms = self.embed(query)
        rows, dense_ms = self._dense(embedding, k)
        candidates = [
            Candidate(r["id"], r["content"] or "", _row(r, "domain"), source="dense",
                      dense_rank=i, dense_score=float(r["score"]))
            for i, r in enumerate(rows, start=1)
        ]
        return SearchResult(candidates, embedding, {"embed": embed_ms, "dense": dense_ms})

    def search(self, query: str, *, candidate_k: int | None = None, source: str = "hybrid") -> SearchResult:
        """Dense top-k and BM25 top-k (k = ``candidate_k``) fused with RRF; returns every fused candidate."""
        k = candidate_k or self.candidate_k
        embedding, embed_ms = self.embed(query)
        rows, dense_ms = self._dense(embedding, k)

        t0 = time.perf_counter()
        bm25_hits = self.bm25.search(query, k)
        bm25_ms = (time.perf_counter() - t0) * 1000

        t0 = time.perf_counter()
        dense_ids = [r["id"] for r in rows]
        fused = reciprocal_rank_fusion([dense_ids, [cid for cid, _ in bm25_hits]], k=self.rrf_k)
        dense_info = {r["id"]: (i, float(r["score"]), r) for i, r in enumerate(rows, start=1)}
        bm25_info = {cid: (i, s) for i, (cid, s) in enumerate(bm25_hits, start=1)}
        candidates = []
        for cid, rrf in fused:
            chunk = self.bm25.by_id.get(cid)
            d = dense_info.get(cid)
            content = chunk.content if chunk else (d[2]["content"] if d else "")
            domain = chunk.domain if chunk else (_row(d[2], "domain") if d else None)
            candidates.append(Candidate(
                cid, content or "", domain, source=source,
                dense_rank=d[0] if d else None, dense_score=d[1] if d else None,
                bm25_rank=bm25_info[cid][0] if cid in bm25_info else None,
                bm25_score=bm25_info[cid][1] if cid in bm25_info else None,
                rrf_score=rrf,
            ))
        fusion_ms = (time.perf_counter() - t0) * 1000
        return SearchResult(candidates, embedding,
                            {"embed": embed_ms, "dense": dense_ms, "bm25": bm25_ms, "fusion": fusion_ms})
