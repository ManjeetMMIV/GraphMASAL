"""
The RAG configurations compared by ``eval/bench_rag.py``, behind one interface.

All arms share the same generator: the frozen v1 ablation prompt
(``baseline_v1.api.generate_answer``) on the app's chat model at temperature 0. That way the
generation prompt is not a confound.

=====================  ============================  =====================================================
arm                    corpus                        pipeline
=====================  ============================  =====================================================
dense_only             PDFChunk (496)                MiniLM dense top-3
bm25_dense_rerank      PDFChunk                      BM25 top-20 + dense top-20 -> RRF -> cross-encoder top-3
chrag_v1               Concept (frozen v1)           ``baseline_v1`` hybrid retrieval + LLM compression + CRAG
adaptive_chrag_v2      PDFChunk (+ concept cards)    ``src.retrieval.adaptive_chrag`` (gated, abstains)
adaptive_chrag_v2_     PDFChunk (+ concept cards)    same, with Step C formula-safe compression on
comp                                                 (``compress=True``); own val-tuned thresholds file
dense_only_v1          Concept (frozen v1)           v1's exact vector-only ablation baseline
=====================  ============================  =====================================================

The frozen v1 code runs unchanged. Its latency is split by transparent proxies:
- ``TimedConn`` puts Cypher that calls ``db.index.vector.queryNodes`` under *retrieval* and all
  other Cypher under *graph*.
- ``RecordingRetriever`` times ``HybridRetriever.retrieve`` and keeps its results (concept ids).
  v1's LLM compression is the remainder of the legacy context builder.
- ``TimedLLM`` times the generator call. The rest of ``generate_answer(use_crag=True)`` is v1's
  CRAG verify/correct.

Latency convention: ``0.0`` means the step does not exist in that arm. ``None`` means it runs
but cannot be measured separately (v1's structure-aware rerank arithmetic; its Cypher is in *graph*).
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable, Mapping

from src.retrieval.adaptive_chrag import AdaptiveCHRAG, AdaptiveCHRAGConfig, Neo4jPrereqExpander, make_hyde_fn
from src.retrieval.cross_encoder import CrossEncoderScorer
from src.retrieval.hybrid_search import BM25Index, HybridChunkSearch, default_embed_fn

CONFIG_NAMES = ("dense_only", "bm25_dense_rerank", "chrag_v1", "adaptive_chrag_v2", "adaptive_chrag_v2_comp",
                "dense_only_v1")
# Adaptive arms: each is AdaptiveCHRAGConfig plus these overrides, with its own val-tuned thresholds.
ADAPTIVE_ARMS: dict[str, dict[str, Any]] = {
    "adaptive_chrag_v2": {"compress": False},          # default: no Step C (it lowered val recall)
    "adaptive_chrag_v2_comp": {"compress": True},      # ablation: formula-safe compression on
}
V1_CONFIGS = ("chrag_v1", "dense_only_v1")
ABSTAIN_TEXT = ("Insufficient evidence: the retrieved course material does not support a reliable answer "
                "to this question, so no answer was generated.")
V1_STUDENT_ID = "eval_ragas_student"  # the student id the v1 RAGAS ablation used
LATENCY_COMPONENTS = ("retrieval", "rerank", "hyde", "graph", "compression", "generation", "verification", "total")


# --------------------------------------------------------------------------- #
# Timing proxies (wrap, never modify, frozen v1 objects)
# --------------------------------------------------------------------------- #

class TimedConn:
    """Wraps a ``Neo4jConnection``. Accumulates Cypher wall time as vector vs graph, and keeps the
    rows of the last vector query."""

    def __init__(self, conn):
        self._conn = conn
        self.reset()

    def reset(self) -> None:
        self.vector_ms = 0.0
        self.graph_ms = 0.0
        self.n_vector = 0
        self.n_graph = 0
        self.last_vector_rows: list = []

    @staticmethod
    def category(cypher: str) -> str:
        return "vector" if "db.index.vector.queryNodes" in cypher else "graph"

    def query(self, query, parameters=None, db=None):
        t0 = time.perf_counter()
        rows = self._conn.query(query, parameters, db) if db else self._conn.query(query, parameters)
        if rows is None:
            # Neo4jConnection.query prints the error and returns None; never let that look like "no results".
            raise RuntimeError("Neo4j query failed (Neo4jConnection.query returned None): "
                               f"{' '.join(str(query).split())[:80]}")
        ms = (time.perf_counter() - t0) * 1000
        if self.category(query) == "vector":
            self.vector_ms += ms
            self.n_vector += 1
            self.last_vector_rows = list(rows or [])
        else:
            self.graph_ms += ms
            self.n_graph += 1
        return rows

    def __getattr__(self, name):
        return getattr(self._conn, name)


class RecordingRetriever:
    """Proxy for a v1 ``HybridRetriever``: times ``retrieve`` and records its results."""

    def __init__(self, retriever):
        self._retriever = retriever
        self.reset()

    def reset(self) -> None:
        self.ms = 0.0
        self.last_results: list[dict] = []

    def retrieve(self, *args, **kwargs):
        t0 = time.perf_counter()
        results = self._retriever.retrieve(*args, **kwargs)
        self.ms += (time.perf_counter() - t0) * 1000
        self.last_results = list(results or [])
        return results

    def __getattr__(self, name):
        return getattr(self._retriever, name)


class TimedLLM:
    """Proxy for a LangChain chat model that times ``invoke``. Callbacks and caching are unchanged."""

    def __init__(self, llm):
        self._llm = llm
        self.ms = 0.0
        self.calls = 0

    def invoke(self, *args, **kwargs):
        t0 = time.perf_counter()
        out = self._llm.invoke(*args, **kwargs)
        self.ms += (time.perf_counter() - t0) * 1000
        self.calls += 1
        return out

    def __getattr__(self, name):
        return getattr(self._llm, name)


# --------------------------------------------------------------------------- #
# Shared resources
# --------------------------------------------------------------------------- #

@dataclass
class BenchResources:
    adaptive_config: AdaptiveCHRAGConfig
    conn: Any = None
    search: Any = None
    scorer: Any = None
    adaptive: dict[str, AdaptiveCHRAG] = field(default_factory=dict)   # keyed by adaptive arm
    llm: Any = None
    v1_conn: TimedConn | None = None
    v1_retriever: RecordingRetriever | None = None
    generate: Callable[..., str] | None = None
    setup: dict[str, Any] = field(default_factory=dict)


def connect_neo4j():
    from src.graph.db import Neo4jConnection

    conn = Neo4jConnection(os.getenv("NEO4J_URI", ""), os.getenv("NEO4J_USERNAME", ""), os.getenv("NEO4J_PASSWORD", ""))
    if conn.driver is None:
        raise RuntimeError("could not connect to Neo4j; check NEO4J_URI / NEO4J_USERNAME / NEO4J_PASSWORD in .env")
    return conn


def v1_generate(question: str, contexts: list[str], llm, *, use_crag: bool) -> str:
    from baseline_v1 import api as v1

    return v1.generate_answer(question, contexts, llm, use_crag=use_crag)


def arm_config(base: AdaptiveCHRAGConfig, arm: str) -> AdaptiveCHRAGConfig:
    """The (validated) config of an adaptive arm: ``base`` plus the arm's overrides."""
    return AdaptiveCHRAGConfig(**{**base.model_dump(), **ADAPTIVE_ARMS[arm]})


def build_resources(adaptive_config: AdaptiveCHRAGConfig, *, configs=CONFIG_NAMES, conn=None,
                    with_generator: bool = True,
                    arm_configs: Mapping[str, AdaptiveCHRAGConfig] | None = None) -> BenchResources:
    """Connect, build the BM25 index, and load and warm the local models. Setup times are recorded
    in ``setup`` and are never charged to a sample.

    ``adaptive_config`` holds the retrieval settings the chunk arms share (candidate_k, rerank_k,
    top_k, cross-encoder). Each adaptive arm in ``configs`` gets a pipeline built from
    ``arm_configs[arm]`` (with its thresholds), or else from ``arm_config(adaptive_config, arm)``."""
    res = BenchResources(adaptive_config=adaptive_config, generate=v1_generate)
    t0 = time.perf_counter()
    res.conn = conn or connect_neo4j()
    res.setup["neo4j_connect_ms"] = round((time.perf_counter() - t0) * 1000, 3)

    t0 = time.perf_counter()
    bm25 = BM25Index.from_neo4j(res.conn)
    res.setup["bm25"] = {**bm25.describe(), "fetch_and_build_ms": round((time.perf_counter() - t0) * 1000, 3)}

    t0 = time.perf_counter()
    embed_fn = default_embed_fn()
    embed_fn("warm up")
    res.setup["embedding_load_and_warmup_ms"] = round((time.perf_counter() - t0) * 1000, 3)
    res.search = HybridChunkSearch(res.conn, bm25, embed_fn, candidate_k=adaptive_config.candidate_k,
                                   rrf_k=adaptive_config.rrf_k)

    res.scorer = CrossEncoderScorer(adaptive_config.cross_encoder_model)
    warm = res.scorer.warmup()
    res.setup["cross_encoder"] = {"model": adaptive_config.cross_encoder_model,
                                  "load_ms": round(res.scorer.load_ms or 0.0, 3), "warmup_ms": round(warm, 3)}

    expander = Neo4jPrereqExpander(res.conn)
    for arm in ADAPTIVE_ARMS:
        if arm not in configs:
            continue
        acfg = (arm_configs or {}).get(arm) or arm_config(adaptive_config, arm)
        res.adaptive[arm] = AdaptiveCHRAG(
            acfg, search=res.search,
            score_fn=lambda q, texts: res.scorer.score(q, texts, purpose="adaptive"),
            hyde_fn=make_hyde_fn(acfg.hyde_domain_hint),
            graph_expander=expander,
        )

    if with_generator:
        from baseline_v1.agents.llm import get_chat_model

        res.llm = get_chat_model(temperature=0)

    if any(c in V1_CONFIGS for c in configs):
        from baseline_v1 import api as v1

        t0 = time.perf_counter()
        res.v1_conn = TimedConn(res.conn)
        res.v1_retriever = RecordingRetriever(v1.hybrid_retriever(res.v1_conn))  # loads v1's MiniLM copy
        res.setup["v1_retriever_init_ms"] = round((time.perf_counter() - t0) * 1000, 3)
    return res


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #

def _latency(**parts: float | None) -> dict[str, float | None]:
    lat: dict[str, float | None] = {k: 0.0 for k in LATENCY_COMPONENTS}
    lat.update({k: (round(v, 3) if isinstance(v, (int, float)) else v) for k, v in parts.items()})
    return lat


def _generate(res: BenchResources, question: str, contexts: list[str], *, use_crag: bool) -> tuple[str, float, float]:
    """Returns (answer, generation_ms, verification_ms)."""
    timed = TimedLLM(res.llm)
    t0 = time.perf_counter()
    answer = res.generate(question, contexts, timed, use_crag=use_crag)
    total = (time.perf_counter() - t0) * 1000
    if use_crag:
        return answer, timed.ms, total - timed.ms
    return answer, total, 0.0


def _base_record(contexts, ids, answer, lat, **extra) -> dict[str, Any]:
    return {"contexts": contexts, "retrieved_ids": ids, "output": answer, "latency_breakdown_ms": lat,
            "triggered_expansion": None, "trigger_reasons": None, "retries_used": None,
            "insufficient_evidence": None, "ce_top1": None, "ce_top1_post": None, "ce_scores": None, **extra}


def run_dense_only(res: BenchResources, question: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    sr = res.search.dense_only(question, k=res.adaptive_config.top_k)
    contexts = [c.content for c in sr.candidates]
    answer, gen_ms, _ = _generate(res, question, contexts, use_crag=False)
    total = (time.perf_counter() - t0) * 1000
    return _base_record(contexts, [c.chunk_id for c in sr.candidates], answer,
                        _latency(retrieval=sr.total_ms, generation=gen_ms, total=total),
                        dense_scores=[c.dense_score for c in sr.candidates],
                        search_timings_ms={k: round(v, 3) for k, v in sr.timings_ms.items()})


def run_bm25_dense_rerank(res: BenchResources, question: str) -> dict[str, Any]:
    cfg = res.adaptive_config
    t0 = time.perf_counter()
    sr = res.search.search(question, candidate_k=cfg.candidate_k)
    pool = sr.candidates[: cfg.rerank_k]
    t1 = time.perf_counter()
    scores = res.scorer.score(question, [c.content for c in pool], purpose="rerank")
    rerank_ms = (time.perf_counter() - t1) * 1000
    for c, s in zip(pool, scores):
        c.ce_score = s
    top = sorted(pool, key=lambda c: (-c.ce_score, c.chunk_id))[: cfg.top_k]
    contexts = [c.content for c in top]
    answer, gen_ms, _ = _generate(res, question, contexts, use_crag=False)
    total = (time.perf_counter() - t0) * 1000
    rec = _base_record(contexts, [c.chunk_id for c in top], answer,
                       _latency(retrieval=sr.total_ms, rerank=rerank_ms, generation=gen_ms, total=total))
    rec.update(ce_top1=top[0].ce_score if top else None, ce_scores=[round(c.ce_score, 6) for c in top],
               pool_size=len(pool), search_timings_ms={k: round(v, 3) for k, v in sr.timings_ms.items()})
    return rec


def run_chrag_v1(res: BenchResources, question: str) -> dict[str, Any]:
    from baseline_v1 import legacy_eval

    res.v1_conn.reset()
    res.v1_retriever.reset()
    t0 = time.perf_counter()
    contexts = legacy_eval.retrieve_hybrid(question, res.v1_retriever)   # frozen v1: retrieve + LLM compression
    ctx_ms = (time.perf_counter() - t0) * 1000
    graph_ms = res.v1_conn.graph_ms
    retrieval_ms = res.v1_retriever.ms - graph_ms
    compression_ms = ctx_ms - res.v1_retriever.ms
    answer, gen_ms, verif_ms = _generate(res, question, contexts, use_crag=True)
    total = (time.perf_counter() - t0) * 1000
    ids = [r.get("concept_id") for r in res.v1_retriever.last_results]
    return _base_record(contexts, ids, answer,
                        _latency(retrieval=retrieval_ms, rerank=None, graph=graph_ms, compression=compression_ms,
                                 generation=gen_ms, verification=verif_ms, total=total),
                        v1_cypher_calls={"vector": res.v1_conn.n_vector, "graph": res.v1_conn.n_graph})


def run_dense_only_v1(res: BenchResources, question: str) -> dict[str, Any]:
    from baseline_v1 import api as v1

    res.v1_conn.reset()
    t0 = time.perf_counter()
    contexts = v1.retrieve_vector_only(res.v1_conn, question)
    retrieval_ms = (time.perf_counter() - t0) * 1000
    names = []
    for row in res.v1_conn.last_vector_rows:
        try:
            names.append(f"concept_name:{row['name']}")
        except (KeyError, TypeError):
            names.append(None)
    answer, gen_ms, _ = _generate(res, question, contexts, use_crag=False)
    total = (time.perf_counter() - t0) * 1000
    return _base_record(contexts, names, answer, _latency(retrieval=retrieval_ms, generation=gen_ms, total=total))


def run_adaptive_chrag_v2(res: BenchResources, question: str, *, arm: str = "adaptive_chrag_v2",
                          prerequisite_gap: bool = False) -> dict[str, Any]:
    t0 = time.perf_counter()
    r = res.adaptive[arm].retrieve(question, prerequisite_gap=prerequisite_gap)
    if r.insufficient_evidence:
        answer, gen_ms = ABSTAIN_TEXT, 0.0                     # Step D: no LLM call, explicit flag
    else:
        answer, gen_ms, _ = _generate(res, question, r.contexts, use_crag=False)
    total = (time.perf_counter() - t0) * 1000
    lat = r.latency_ms
    rec = _base_record(r.contexts, r.chunk_ids, answer,
                       _latency(retrieval=lat["retrieval"], rerank=lat["rerank"], hyde=lat["hyde"],
                                graph=lat["graph"], compression=lat["compression"], generation=gen_ms, total=total))
    rec.update(triggered_expansion=r.triggered_expansion, trigger_reasons=r.trigger_reasons,
               retries_used=r.retries_used, insufficient_evidence=r.insufficient_evidence,
               ce_top1=r.ce_top1, ce_top1_post=r.ce_top1_post, ce_scores=r.ce_scores,
               search_timings_ms=r.search_timings_ms,
               adaptive={"sources": r.sources, "compression": r.compression, "expansion": r.expansion,
                         "pool_size": r.pool_size, "pipeline_latency_ms": lat})
    return rec


RUNNERS: dict[str, Callable[[BenchResources, str], dict[str, Any]]] = {
    "dense_only": run_dense_only,
    "bm25_dense_rerank": run_bm25_dense_rerank,
    "chrag_v1": run_chrag_v1,
    "adaptive_chrag_v2": run_adaptive_chrag_v2,
    "adaptive_chrag_v2_comp": partial(run_adaptive_chrag_v2, arm="adaptive_chrag_v2_comp"),
    "dense_only_v1": run_dense_only_v1,
}


def run_arm(res: BenchResources, config: str, question: str) -> dict[str, Any]:
    """Run one arm. Also attaches the exact cross-encoder calls (count, ms) made during it."""
    if res.scorer is not None:
        res.scorer.take_calls()
    rec = RUNNERS[config](res, question)
    calls = res.scorer.take_calls() if res.scorer is not None else []
    rec["cross_encoder_calls"] = [{"n_pairs": c.n_pairs, "latency_ms": round(c.latency_ms, 3)} for c in calls]
    rec["cross_encoder_ms"] = round(sum(c.latency_ms for c in calls), 3)
    return rec
