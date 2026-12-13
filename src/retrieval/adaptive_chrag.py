"""
Adaptive CH-RAG (v2)
====================
Built alongside the frozen v1 pipeline (``baseline_v1``). v1 issues this fixes:
v1 expanded the graph unconditionally, compressed every context with an LLM and
judged answers with an LLM.

Step A  Hybrid search (BM25 + dense, RRF) over PDF chunks, then cross-encoder scoring
        of the top ``rerank_k`` fused candidates against the *original* query.
Step B  Gating. HyDE + 1-hop prerequisite expansion runs only if
          (i)  top-1 cross-encoder score < ``theta`` (strict), or
          (ii) the caller says the diagnoser flagged a prerequisite gap.
        Expansion:
          - HyDE: a hypothetical answer is generated, and hybrid search is re-run on
            "query + HyDE text".
          - Graph: one Cypher round-trip. The anchor concepts are those covered by the
            current top chunks plus the top ``concept_anchor_k`` concept-vector hits. Their
            1-hop ``IS_PREREQUISITE_FOR`` prerequisites come back as concept cards plus
            their best-covering chunks.
        Every new candidate is scored by the cross-encoder against the original query, and
        the pool is re-ranked. Noisy expansion cannot displace better evidence.
Step C  Formula-safe compression of the selected top-k (``formula_safe.compress_chunk``).
        Off by default (``compress=False``): on val it lowered context recall. The code is kept
        and runs as the bench arm ``adaptive_chrag_v2_comp`` (``compress=True``).
Step D  Bounded fallback. Expansion runs at most once (``max_retries`` <= 1). If the final
        top-1 score is still < ``tau_abstain``, the result carries
        ``insufficient_evidence=True`` and the caller must not generate an answer.

``theta`` and ``tau_abstain`` are tuned on the val split only (``eval/tune_adaptive.py``).
``tau_abstain`` is independent of ``theta``: it is compared with the *final* top-1 score (after
expansion if one ran, else the initial one), so abstention also works when ``theta`` is 0 and
nothing ever expands.
All collaborators are injected, so the control flow is unit-testable without Neo4j,
OpenAI or model downloads.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.retrieval.cross_encoder import DEFAULT_CROSS_ENCODER
from src.retrieval.formula_safe import compress_chunk
from src.retrieval.hybrid_search import Candidate, SearchResult, run_query

TRIGGER_LOW_SCORE = "low_score"
TRIGGER_PREREQ_GAP = "prerequisite_gap"
LATENCY_KEYS = ("retrieval", "rerank", "hyde", "graph", "compression", "cross_encoder", "total")


class AdaptiveCHRAGConfig(BaseModel):
    """Adaptive CH-RAG settings. Only ``theta`` and ``tau_abstain`` are tuned (on val);
    everything else is a fixed, documented default."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    cross_encoder_model: str = DEFAULT_CROSS_ENCODER
    theta: float | None = Field(None, ge=0.0, le=1.0)
    tau_abstain: float | None = Field(None, ge=0.0, le=1.0)
    max_retries: int = Field(1, ge=0, le=1)
    candidate_k: int = Field(20, ge=1)        # per retriever (dense, BM25)
    rerank_k: int = Field(20, ge=1)           # fused candidates sent to the cross-encoder
    rrf_k: int = Field(60, ge=0)
    top_k: int = Field(3, ge=1)
    compress: bool = False                    # Step C on/off. Off: top-k chunks are passed verbatim
    compress_min_chars: int = Field(600, ge=0)
    compress_keep_ratio: float = Field(0.5, gt=0.0, le=1.0)
    compress_min_keep: int = Field(3, ge=1)
    concept_anchor_k: int = Field(2, ge=0)
    chunks_per_prereq: int = Field(2, ge=0)
    hyde_domain_hint: str = "science, mathematics and engineering"

    def require_thresholds(self) -> None:
        if self.theta is None or self.tau_abstain is None:
            raise ValueError("theta and tau_abstain are untuned (None). Tune them on the val split with "
                             "`python -m eval.tune_adaptive` and load the thresholds file.")


# --------------------------------------------------------------------------- #
# Collaborator protocols
# --------------------------------------------------------------------------- #

class SearchLike(Protocol):
    def search(self, query: str, *, candidate_k: int | None = None, source: str = "hybrid") -> SearchResult: ...


@dataclass
class GraphExpansion:
    candidates: list[Candidate]
    anchor_concepts: list[str]
    prerequisite_concepts: list[str]
    latency_ms: float


class GraphExpanderLike(Protocol):
    def expand(self, chunk_ids: Sequence[str], embedding: Sequence[float] | None, *,
               concept_k: int, chunks_per_prereq: int) -> GraphExpansion: ...


ScoreFn = Callable[[str, Sequence[str]], Sequence[float]]
HydeFn = Callable[[str], str]


# --------------------------------------------------------------------------- #
# Neo4j 1-hop prerequisite expansion
# --------------------------------------------------------------------------- #

PREREQ_EXPANSION_CYPHER = """
CALL db.index.vector.queryNodes('concept_embedding', $concept_k, $embedding)
YIELD node AS vec_anchor
WITH collect(vec_anchor) AS vec_anchors
OPTIONAL MATCH (c:PDFChunk)-[:COVERS_CONCEPT]->(a:Concept)
WHERE c.id IN $chunk_ids
WITH vec_anchors, collect(a) AS chunk_anchors
UNWIND vec_anchors + chunk_anchors AS anchor
WITH DISTINCT anchor
MATCH (p:Concept)-[:IS_PREREQUISITE_FOR]->(anchor)
WITH p, collect(DISTINCT anchor.id) AS anchor_ids
OPTIONAL MATCH (ch:PDFChunk)-[r:COVERS_CONCEPT]->(p)
WITH p, anchor_ids, ch, r
ORDER BY p.id, r.relevance_score DESC, ch.id
WITH p, anchor_ids,
     collect(CASE WHEN ch IS NULL THEN NULL ELSE
             {id: ch.id, content: ch.content, domain: ch.domain, score: r.relevance_score} END)[..$per] AS chunks
RETURN p.id AS prereq_id, p.name AS name, p.description AS description, p.domain AS domain,
       anchor_ids, chunks
ORDER BY prereq_id
"""


class Neo4jPrereqExpander:
    """1-hop ``IS_PREREQUISITE_FOR`` expansion in a single Cypher round-trip."""

    def __init__(self, conn):
        self.conn = conn

    def expand(self, chunk_ids: Sequence[str], embedding: Sequence[float] | None, *,
               concept_k: int, chunks_per_prereq: int) -> GraphExpansion:
        t0 = time.perf_counter()
        rows = run_query(self.conn, PREREQ_EXPANSION_CYPHER, {
            "chunk_ids": list(chunk_ids),
            "embedding": list(embedding or []),
            "concept_k": concept_k if embedding else 0,
            "per": chunks_per_prereq,
        }) if (chunk_ids or embedding) else []
        candidates: list[Candidate] = []
        anchors: set[str] = set()
        prereqs: list[str] = []
        for r in rows:
            pid = r["prereq_id"]
            prereqs.append(pid)
            anchors.update(r["anchor_ids"] or [])
            card = f"{r['name']}: {r['description'] or ''}".strip()
            candidates.append(Candidate(f"concept:{pid}", card, r["domain"], source="graph_concept",
                                        meta={"prereq_of": list(r["anchor_ids"] or [])}))
            for ch in r["chunks"] or []:
                candidates.append(Candidate(ch["id"], ch["content"] or "", ch.get("domain"),
                                            source="graph_prereq_chunk",
                                            meta={"prereq": pid, "covers_score": ch.get("score")}))
        return GraphExpansion(candidates, sorted(anchors), prereqs, (time.perf_counter() - t0) * 1000)


# --------------------------------------------------------------------------- #
# Result
# --------------------------------------------------------------------------- #

@dataclass
class AdaptiveResult:
    contexts: list[str]
    chunk_ids: list[str]
    ce_scores: list[float]
    ce_top1: float
    ce_top1_post: float | None
    triggered_expansion: bool
    trigger_reasons: list[str]
    retries_used: int
    insufficient_evidence: bool | None
    latency_ms: dict[str, float]
    sources: list[str] = field(default_factory=list)
    compression: list[dict[str, Any]] = field(default_factory=list)
    expansion: dict[str, Any] = field(default_factory=dict)
    pool_size: int = 0
    search_timings_ms: dict[str, float] = field(default_factory=dict)   # Step A: embed / dense / bm25 / fusion

    @property
    def final_top1(self) -> float:
        return self.ce_top1_post if self.ce_top1_post is not None else self.ce_top1

    def to_dict(self) -> dict[str, Any]:
        return {
            "chunk_ids": self.chunk_ids, "ce_scores": self.ce_scores, "ce_top1": self.ce_top1,
            "ce_top1_post": self.ce_top1_post, "triggered_expansion": self.triggered_expansion,
            "trigger_reasons": self.trigger_reasons, "retries_used": self.retries_used,
            "insufficient_evidence": self.insufficient_evidence, "latency_ms": self.latency_ms,
            "sources": self.sources, "compression": self.compression, "expansion": self.expansion,
            "pool_size": self.pool_size, "search_timings_ms": self.search_timings_ms,
        }


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #

class AdaptiveCHRAG:
    def __init__(self, config: AdaptiveCHRAGConfig, *, search: SearchLike, score_fn: ScoreFn,
                 hyde_fn: HydeFn, graph_expander: GraphExpanderLike):
        self.config = config
        self.search = search
        self._score_fn = score_fn
        self.hyde_fn = hyde_fn
        self.graph = graph_expander

    # -- helpers --------------------------------------------------------- #
    def _score(self, query: str, texts: Sequence[str], lat: dict[str, float], bucket: str | None) -> list[float]:
        """Cross-encoder scores; the call's wall time goes to ``cross_encoder`` and to ``bucket`` (if any)."""
        t0 = time.perf_counter()
        scores = [float(s) for s in self._score_fn(query, list(texts))] if texts else []
        ms = (time.perf_counter() - t0) * 1000
        if bucket:
            lat[bucket] += ms
        lat["cross_encoder"] += ms
        if len(scores) != len(texts):
            raise ValueError(f"score_fn returned {len(scores)} scores for {len(texts)} texts")
        return scores

    @staticmethod
    def _rank(pool: list[Candidate]) -> list[Candidate]:
        return sorted(pool, key=lambda c: (-(c.ce_score if c.ce_score is not None else -1.0), c.chunk_id))

    def _initial(self, query: str, lat: dict[str, float]) -> tuple[SearchResult, list[Candidate]]:
        sr = self.search.search(query, candidate_k=self.config.candidate_k)
        lat["retrieval"] += sr.total_ms
        pool = list(sr.candidates[: self.config.rerank_k])
        for c, s in zip(pool, self._score(query, [c.content for c in pool], lat, "rerank")):
            c.ce_score = s
        return sr, self._rank(pool)

    def _expand(self, query: str, sr: SearchResult, ranked: list[Candidate],
                lat: dict[str, float]) -> tuple[list[Candidate], dict[str, Any]]:
        cfg = self.config
        # HyDE: hypothetical answer, then hybrid re-search on query + HyDE text
        t0 = time.perf_counter()
        hyde_text = self.hyde_fn(query)
        lat["hyde"] += (time.perf_counter() - t0) * 1000
        hyde_failed = not hyde_text or hyde_text.strip() == query.strip()
        hyde_sr = self.search.search(f"{query}\n\n{hyde_text}", candidate_k=cfg.candidate_k, source="hyde")
        lat["retrieval"] += hyde_sr.total_ms

        # Graph: 1-hop prerequisites of the anchor concepts
        anchor_chunks = [c.chunk_id for c in ranked[: cfg.top_k] if not c.chunk_id.startswith("concept:")]
        graph = self.graph.expand(anchor_chunks, sr.embedding, concept_k=cfg.concept_anchor_k,
                                  chunks_per_prereq=cfg.chunks_per_prereq)
        lat["graph"] += graph.latency_ms

        seen = {c.chunk_id for c in ranked}
        new: list[Candidate] = []
        for c in list(hyde_sr.candidates[: cfg.rerank_k]) + graph.candidates:
            if c.chunk_id not in seen and c.content.strip():
                seen.add(c.chunk_id)
                new.append(c)
        for c, s in zip(new, self._score(query, [c.content for c in new], lat, "rerank")):
            c.ce_score = s
        info = {
            "hyde_chars": len(hyde_text or ""), "hyde_failed": hyde_failed,
            "hyde_new_candidates": sum(c.source == "hyde" for c in new),
            "graph_new_candidates": sum(c.source.startswith("graph") for c in new),
            "anchor_concepts": graph.anchor_concepts, "prerequisite_concepts": graph.prerequisite_concepts,
            "hyde_search_timings_ms": {k: round(v, 3) for k, v in hyde_sr.timings_ms.items()},
        }
        return self._rank(ranked + new), info

    def _finalize(self, query: str, ranked: list[Candidate], lat: dict[str, float]) -> tuple[list[Candidate], list[str], list[dict]]:
        cfg = self.config
        selected = ranked[: cfg.top_k]
        if not cfg.compress:                     # ablation: no Step C, no scorer call, 0 ms charged
            return selected, [c.content for c in selected], [
                {"chunk_id": c.chunk_id, "skipped": True, "reason": "disabled", "n_sentences": 0,
                 "kept_indices": [], "formula_indices": [], "scorer_calls": 0, "latency_ms": 0.0,
                 "chars_out": len(c.content)} for c in selected]
        contexts, comp_info = [], []
        t0 = time.perf_counter()
        for c in selected:
            # compression wall time (sentence split + cross-encoder) is all charged to "compression"
            res = compress_chunk(query, c.content, lambda q, texts: self._score(q, texts, lat, None),
                                 min_chars=cfg.compress_min_chars, keep_ratio=cfg.compress_keep_ratio,
                                 min_keep=cfg.compress_min_keep)
            contexts.append(res.text)
            comp_info.append({"chunk_id": c.chunk_id, **res.to_dict()})
        lat["compression"] += (time.perf_counter() - t0) * 1000
        return selected, contexts, comp_info

    @staticmethod
    def _new_latency() -> dict[str, float]:
        return {k: 0.0 for k in LATENCY_KEYS}

    @staticmethod
    def _round(lat: dict[str, float]) -> dict[str, float]:
        return {k: round(v, 3) for k, v in lat.items()}

    # -- public API ------------------------------------------------------ #
    def retrieve(self, query: str, *, prerequisite_gap: bool = False) -> AdaptiveResult:
        """Run Steps A-D. ``prerequisite_gap`` is the diagnoser's flag (trigger ii)."""
        cfg = self.config
        cfg.require_thresholds()
        t_start = time.perf_counter()
        lat = self._new_latency()

        sr, ranked = self._initial(query, lat)                               # Step A
        top1 = ranked[0].ce_score if ranked else 0.0
        pool_size = len(ranked)

        reasons = []                                                         # Step B
        if top1 < cfg.theta:
            reasons.append(TRIGGER_LOW_SCORE)
        if prerequisite_gap:
            reasons.append(TRIGGER_PREREQ_GAP)
        triggered = bool(reasons) and cfg.max_retries >= 1
        retries_used, top1_post, expansion = 0, None, {}
        if triggered:
            ranked, expansion = self._expand(query, sr, ranked, lat)
            retries_used = 1                                                 # never more than one round
            top1_post = ranked[0].ce_score if ranked else 0.0
            pool_size = len(ranked)

        selected, contexts, comp = self._finalize(query, ranked, lat)        # Step C

        final_top1 = top1_post if top1_post is not None else top1            # Step D
        insufficient = final_top1 < cfg.tau_abstain
        lat["total"] = (time.perf_counter() - t_start) * 1000
        return AdaptiveResult(
            contexts=contexts, chunk_ids=[c.chunk_id for c in selected],
            ce_scores=[round(c.ce_score, 6) for c in selected], ce_top1=top1, ce_top1_post=top1_post,
            triggered_expansion=triggered, trigger_reasons=reasons, retries_used=retries_used,
            insufficient_evidence=insufficient, latency_ms=self._round(lat),
            sources=[c.source for c in selected], compression=comp, expansion=expansion, pool_size=pool_size,
            search_timings_ms={k: round(v, 3) for k, v in sr.timings_ms.items()},
        )

    def explore(self, query: str) -> dict[str, AdaptiveResult]:
        """Compute both branches once, without thresholds (val-split tuning only).

        ``plain`` is what the pipeline returns when it does not expand. ``expanded`` is what it
        returns after one expansion round. Both share Step A. Each branch's ``latency_ms``
        covers its own path, and ``total`` is measured on that path."""
        lat_a = self._new_latency()
        t0 = time.perf_counter()
        sr, ranked = self._initial(query, lat_a)
        step_a_ms = (time.perf_counter() - t0) * 1000
        top1 = ranked[0].ce_score if ranked else 0.0

        lat_p = dict(lat_a)
        t0 = time.perf_counter()
        sel_p, ctx_p, comp_p = self._finalize(query, ranked, lat_p)
        lat_p["total"] = step_a_ms + (time.perf_counter() - t0) * 1000
        plain = AdaptiveResult(ctx_p, [c.chunk_id for c in sel_p], [round(c.ce_score, 6) for c in sel_p],
                               top1, None, False, [], 0, None, self._round(lat_p),
                               [c.source for c in sel_p], comp_p, {}, len(ranked))

        lat_e = dict(lat_a)
        t0 = time.perf_counter()
        ranked_e, info = self._expand(query, sr, list(ranked), lat_e)
        sel_e, ctx_e, comp_e = self._finalize(query, ranked_e, lat_e)
        lat_e["total"] = step_a_ms + (time.perf_counter() - t0) * 1000
        top1_post = ranked_e[0].ce_score if ranked_e else 0.0
        expanded = AdaptiveResult(ctx_e, [c.chunk_id for c in sel_e], [round(c.ce_score, 6) for c in sel_e],
                                  top1, top1_post, True, ["forced_for_tuning"], 1, None, self._round(lat_e),
                                  [c.source for c in sel_e], comp_e, info, len(ranked_e))
        return {"plain": plain, "expanded": expanded}


def make_hyde_fn(domain_hint: str) -> HydeFn:
    """HyDE via the existing ``query_transform.generate_hypothetical_answer`` (same chat model as the app)."""
    from src.retrieval.query_transform import generate_hypothetical_answer

    return lambda q: generate_hypothetical_answer(q, domain_hint=domain_hint)
