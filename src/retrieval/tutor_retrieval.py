"""
Tutor retrieval: a per-turn trace for every policy, plus the Phase 5 relevance gate (``v2``).

Policy (env ``GRAPHMASAL_RETRIEVAL_GATE``):

``off`` (default; Phase 4 behaviour)
    The Tutor calls ``hybrid_retrieval_tool`` exactly as before. The only addition is a trace of what
    it returned (concept and chunk ids), collected through a ContextVar the same way pipeline
    warnings are, so the tool's output text is unchanged.

``v2``
    ``retrieve_for_tutor_v2`` fixes the cross-domain context found in the Phase 4 test audit
    (KNOWN_DATA_ISSUES C1: OS/API questions answered from DB/QC/Net concept cards; UDP chunks for an
    API error-format question):
      1. the same concept retrieval (``HybridRetriever``, top 3);
      2. domain coherence: only concepts from the top-1 concept's domain are kept;
      3. course excerpts are scored with the *query* embedding against every chunk of that domain,
         exactly (``vector.similarity.cosine``, the index's (1 + cos) / 2 scale) rather than through
         the global ``pdf_chunk_embedding`` top-k: a filter applied after a global, BINARY-quantised
         top-k can starve a small domain when a large one (QC, 300 chunks) fills the candidates.
         (v1 used each concept's own embedding, over all domains, one 500-character excerpt);
      4. relevance gate: the best cross-encoder score of the query against the kept concept cards
         and excerpts must reach ``tau_gate``. Below it the turn is out of curriculum: the Tutor sends
         the fixed abstention message and makes no LLM call.
    Excerpts are passed verbatim (no LLM compression): in the Phase 1 val runs compression lowered
    context recall (``adaptive_chrag_v2`` keeps ``compress=False``).

``tau_gate`` is tuned on dev data only (router train+val, RAGAS val; Phase 5 plan) and read from
``eval/thresholds/retrieval_gate_v2.json``, which must give ``0 < tau_gate < 1``, ``tuned_on`` (dev/val),
``calibration_run_id`` (the eval run that tuned it) and ``split_hash`` (hex digest of the split it was
tuned on). Policy ``v2`` without a valid file fails loud, like the Phase 4 ``hybrid_v2`` router before
calibration, and it fails eagerly: ``validate_gate_config`` runs when the graph is built and when the
API server starts, not only on the first turn.
"""
from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

GATE_POLICY_ENV = "GRAPHMASAL_RETRIEVAL_GATE"
GATE_POLICIES = ("off", "v2")
DEFAULT_GATE_POLICY = "off"
GATE_THRESHOLD_ENV = "GRAPHMASAL_RETRIEVAL_GATE_THRESHOLDS"
DEFAULT_GATE_THRESHOLDS = Path(__file__).resolve().parents[2] / "eval" / "thresholds" / "retrieval_gate_v2.json"

# Domain excerpts are scored exactly over the domain's own chunks (no global vector top-k; see the
# module docstring). Domains hold 30-300 chunks each (aura_snapshot-20261214-141419: 496 in total
# before the Networks re-ingest), so the in-domain scan is small.
CHUNKS_SCORED = 4             # domain chunks scored by the cross-encoder
CHUNKS_KEPT = 2               # excerpts passed to the Tutor
EXCERPT_CHARS = 800


def get_gate_policy() -> str:
    policy = (os.getenv(GATE_POLICY_ENV) or DEFAULT_GATE_POLICY).strip()
    if policy not in GATE_POLICIES:
        raise ValueError(f"{GATE_POLICY_ENV}={policy!r} is not one of {GATE_POLICIES}")
    return policy


class GateNotCalibratedError(RuntimeError):
    """Policy ``v2`` was requested but no tuned ``tau_gate`` exists."""


_SPLIT_HASH_RE = re.compile(r"^[0-9a-f]{16,128}$")


def load_tau_gate(path: str | Path | None = None) -> float:
    """``tau_gate`` from the calibration file; any missing or invalid field fails loud."""
    p = Path(path or os.getenv(GATE_THRESHOLD_ENV) or DEFAULT_GATE_THRESHOLDS)
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise GateNotCalibratedError(
            f"{GATE_POLICY_ENV}=v2 needs a tuned tau_gate in {p} (tune it on dev data only); "
            f"use {GATE_POLICY_ENV}=off meanwhile") from exc
    except json.JSONDecodeError as exc:
        raise GateNotCalibratedError(f"{p}: not valid JSON ({exc})") from exc
    if not isinstance(doc, dict):
        raise GateNotCalibratedError(f"{p}: expected a JSON object")
    tau = doc.get("tau_gate")
    # Strictly inside (0, 1): 0 would pass every question (gate off), 1 would pass none.
    if isinstance(tau, bool) or not isinstance(tau, (int, float)) or not 0.0 < float(tau) < 1.0:
        raise GateNotCalibratedError(f"{p}: tau_gate must be a number with 0 < tau_gate < 1, got {tau!r}")
    if doc.get("tuned_on") not in ("dev", "val"):
        raise GateNotCalibratedError(f"{p}: tuned_on must be 'dev' or 'val' (never test), got {doc.get('tuned_on')!r}")
    run_id = doc.get("calibration_run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        raise GateNotCalibratedError(f"{p}: calibration_run_id (the eval run that tuned tau_gate) is required")
    split_hash = doc.get("split_hash")
    if not isinstance(split_hash, str) or not _SPLIT_HASH_RE.match(split_hash):
        raise GateNotCalibratedError(f"{p}: split_hash must be the hex digest of the calibration split, got {split_hash!r}")
    return float(tau)


def validate_gate_config() -> dict[str, Any]:
    """Eager check of the gate configuration (graph build, API start-up): the policy is known and,
    for ``v2``, the calibration file is valid. Raises instead of letting the first turn fail."""
    policy = get_gate_policy()
    if policy == "v2":
        return {"policy": policy, "tau_gate": load_tau_gate()}
    return {"policy": policy}


# --------------------------------------------------------------------------- #
# Trace collector (all policies)
# --------------------------------------------------------------------------- #

_active_trace: ContextVar[dict | None] = ContextVar("graphmasal_retrieval_trace", default=None)


@contextmanager
def collect_retrieval_trace() -> Iterator[dict]:
    """Collect ``concept_ids`` / ``chunk_ids`` recorded by ``record_retrieval`` inside the block
    (worker threads included: ContextThreadPoolExecutor copies the context)."""
    trace: dict = {"concept_ids": [], "chunk_ids": []}
    token = _active_trace.set(trace)
    try:
        yield trace
    finally:
        _active_trace.reset(token)


def record_retrieval(*, concept_ids: Sequence[str] = (), chunk_ids: Sequence[str] = ()) -> None:
    trace = _active_trace.get()
    if trace is None:
        return
    trace["concept_ids"].extend(str(c) for c in concept_ids if c)
    trace["chunk_ids"].extend(str(c) for c in chunk_ids if c)


# --------------------------------------------------------------------------- #
# v2 retrieval
# --------------------------------------------------------------------------- #

Q_CONCEPT_DOMAINS = """
UNWIND $ids AS cid
MATCH (c:Concept {id: cid})
RETURN c.id AS id, c.domain AS domain
"""
# Exact, domain-scoped scoring: every chunk of the domain is scored, so other domains cannot crowd
# it out and the index's BINARY quantisation plays no part. vector.similarity.cosine returns
# (1 + cos) / 2, the same scale as the pdf_chunk_embedding index (checked in aura_snapshot).
Q_DOMAIN_CHUNKS = """
MATCH (chunk:PDFChunk)
WHERE chunk.domain = $domain AND chunk.embedding IS NOT NULL
WITH chunk, vector.similarity.cosine(chunk.embedding, $emb) AS score
RETURN chunk.id AS id, chunk.content AS content, score
ORDER BY score DESC, id
LIMIT $limit
"""
Q_SUBJECTS = "MATCH (c:Concept) WHERE c.domain IS NOT NULL RETURN DISTINCT c.domain AS domain ORDER BY domain"


@dataclass
class TutorRetrieval:
    context: str
    passed: bool
    gate_score: float | None
    tau_gate: float | None
    domain: str | None
    concept_ids: list[str] = field(default_factory=list)
    concept_names: list[str] = field(default_factory=list)
    chunk_ids: list[str] = field(default_factory=list)
    dropped_concept_ids: list[str] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def trace(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("context")
        d["policy"] = "v2"
        return d


def _rows(result) -> list[dict]:
    return list(result or [])


def _concept_block(result: dict) -> str:
    neighborhood = result.get("graph_neighborhood", {}) or {}
    prerequisites = ", ".join(neighborhood.get("prerequisites", [])) or "None"
    downstream = ", ".join(neighborhood.get("downstream", [])) or "None"
    return (f"\n--- Concept: {result.get('concept', '?')} ---"
            f"\n  Description: {result.get('description') or '(no description)'}"
            f"\n  Student Mastery: {float(result.get('mastery', 0.0)):.0%} | Hybrid Score: {float(result.get('hybrid_score', 0.0)):.2f}"
            f"\n  Prerequisites: {prerequisites}"
            f"\n  Unlocks next: {downstream}")


def retrieve_for_tutor_v2(conn, query: str, student_id: str, *, retriever, encode: Callable[[str], list[float]],
                          scorer: Callable[[str, Sequence[str]], list[float]], tau_gate: float,
                          top_k: int = 3, enforce_gate: bool = True) -> TutorRetrieval:
    """Domain-coherent, gated retrieval. ``retriever`` has ``retrieve(query, student_id, top_k=...)``
    (``HybridRetriever``); ``encode`` embeds the query; ``scorer(query, texts)`` returns calibrated
    cross-encoder scores in [0, 1]. All injected, so this runs without Neo4j or models in tests.

    ``enforce_gate=False`` (plan-driven, continuation and Diagnoser-resolved misconception turns, whose
    query is a known concept rather than the student's question) still scores and logs the gate but
    always passes."""
    warnings: list[str] = []
    results = list(retriever.retrieve(query, student_id, top_k=top_k) or [])
    if not results:
        return TutorRetrieval(context="", passed=not enforce_gate, gate_score=None, tau_gate=tau_gate, domain=None,
                              warnings=["no concepts retrieved"])

    ids = [r.get("concept_id") for r in results if r.get("concept_id")]
    rows = conn.query(Q_CONCEPT_DOMAINS, {"ids": ids})
    if rows is None:
        warnings.append("concept-domain lookup failed (query returned None); domain filter not applied")
        domain_of = {}
    else:
        domain_of = {r["id"]: r.get("domain") for r in _rows(rows)}
    top_id = results[0].get("concept_id")
    domain = domain_of.get(top_id)
    if rows is not None and domain is None:
        warnings.append(f"top concept {top_id!r} has no domain; domain filter not applied and no excerpts")
    kept = [r for r in results if domain is None or domain_of.get(r.get("concept_id")) == domain]
    dropped = [r.get("concept_id") for r in results if r not in kept]

    chunks: list[dict] = []
    if domain is not None:
        chunk_rows = conn.query(Q_DOMAIN_CHUNKS, {"emb": encode(query), "domain": domain, "limit": CHUNKS_SCORED})
        if chunk_rows is None:
            warnings.append("domain chunk lookup failed (query returned None); no excerpts")
        else:
            chunks = [r for r in _rows(chunk_rows) if r.get("content")]
            if not chunks:
                warnings.append(f"no course excerpts for domain {domain!r} (0 chunks with content and an embedding)")

    cards = [f"{r.get('concept', '')}. {r.get('description') or ''}".strip() for r in kept]
    texts = cards + [c["content"][:EXCERPT_CHARS] for c in chunks]
    scores = list(scorer(query, texts)) if texts else []
    if len(scores) != len(texts):
        # zip() below would silently drop the unscored candidates.
        raise ValueError(f"cross-encoder returned {len(scores)} scores for {len(texts)} candidates")
    card_scores, chunk_scores = scores[:len(cards)], scores[len(cards):]
    gate_score = max(scores) if scores else None
    passed = (not enforce_gate) or (gate_score is not None and gate_score >= tau_gate)

    ranked_chunks = sorted(zip(chunks, chunk_scores), key=lambda p: p[1], reverse=True)[:CHUNKS_KEPT]
    score_map = {f"concept:{r.get('concept_id')}": s for r, s in zip(kept, card_scores)}
    score_map.update({f"chunk:{c.get('id')}": s for c, s in zip(chunks, chunk_scores)})

    context = ""
    if passed:
        blocks = ["=== Retrieved Knowledge Context ===", *(_concept_block(r) for r in kept)]
        if ranked_chunks:
            blocks.append(f"\n--- Course excerpts ({domain}) ---")
            blocks.extend(f'\n  📄 "{c["content"][:EXCERPT_CHARS].strip()}"' for c, _ in ranked_chunks)
        context = "\n".join(blocks)

    return TutorRetrieval(
        context=context, passed=passed, gate_score=gate_score, tau_gate=tau_gate, domain=domain,
        concept_ids=[r.get("concept_id") for r in kept], concept_names=[r.get("concept") for r in kept],
        chunk_ids=[c.get("id") for c, _ in ranked_chunks], dropped_concept_ids=dropped,
        scores=score_map, warnings=warnings)


# --------------------------------------------------------------------------- #
# Plan-chat retrieval (GRAPHMASAL_PLAN_CHAT_POLICY=v2; src.agents.turn_intent)
# --------------------------------------------------------------------------- #
# Live bug (2026-12-25, a quantum-computing PDF plan): the Tutor never received a document excerpt
# (ledger R8) and its context repeated look-alike concept cards from other copies of the same book. In a
# chat with an active plan this path replaces ``hybrid_retrieval_tool`` (gate off) and
# ``retrieve_for_tutor_v2`` (gate v2), which stay unchanged for chats without a plan:
#   1. concept retrieval runs under ``document_scope.materials_only`` (the caller sets it): only the chat's
#      materials are searched;
#   2. a retrieved concept with the name of a plan concept (another copy of the same book) is replaced by
#      the plan concept, so the context and the grader talk about the same id;
#   3. on an anchored turn (continuation, first turn, answer to a Quick Check) the plan's current concept
#      comes first, retrieved or not;
#   4. material coherence: only concepts of the anchor's (else the top concept's) material are kept, where
#      the material is the seeded ``domain`` or, for an uploaded PDF (``domain`` null), the
#      ``source_document``;
#   5. excerpts are scored exactly over that material's chunks: ``Q_DOMAIN_CHUNKS`` for a seeded domain,
#      ``Q_DOCUMENT_CHUNKS`` (the document's own HAS_CHUNK chunks) for an upload; excluded uploads skipped;
#   6. the same cross-encoder scoring and gate as v2; ``enforce_gate=False`` needs no ``tau_gate``.

# Plan chats hand over whole chunks (PDF chunks are at most 900 characters; ``EXCERPT_CHARS`` = 800 cut the
# live QC10th excerpt at "a qubit can be in a state other than", just before the superposition sentence the
# lesson relied on, and CRAG v2 then labelled that claim unsupported). Three concept cards and two whole
# chunks stay inside CRAG's 3,000-character context window.
PLAN_EXCERPT_CHARS = 1000

Q_CONCEPT_MATERIALS = """
UNWIND $ids AS cid
MATCH (c:Concept {id: cid})
RETURN c.id AS id, c.domain AS domain, c.source_document AS source_document
"""
Q_DOCUMENT_CHUNKS = """
MATCH (:PDFDocument {id: $document_id})-[:HAS_CHUNK]->(chunk:PDFChunk)
WHERE chunk.embedding IS NOT NULL
WITH chunk, vector.similarity.cosine(chunk.embedding, $emb) AS score
RETURN chunk.id AS id, chunk.content AS content, score
ORDER BY score DESC, id
LIMIT $limit
"""
Q_DOMAIN_CHUNKS_SCOPED = """
MATCH (chunk:PDFChunk)
WHERE chunk.domain = $domain AND chunk.embedding IS NOT NULL
  AND (chunk.document_id IS NULL OR NOT chunk.document_id IN $excluded)
WITH chunk, vector.similarity.cosine(chunk.embedding, $emb) AS score
RETURN chunk.id AS id, chunk.content AS content, score
ORDER BY score DESC, id
LIMIT $limit
"""
Q_PLAN_MASTERY = """
MATCH (:Student {id: $student_id})-[r:HAS_MASTERY_OF]->(c:Concept)
WHERE c.id IN $ids
RETURN c.id AS id, r.score AS score
"""


@dataclass(frozen=True)
class PlanConcept:
    """One concept of the active plan, with the material it comes from."""

    id: str
    name: str
    description: str = ""
    source_document: str | None = None
    domain: str | None = None

    @property
    def material(self) -> tuple[str, str] | None:
        return _material_key(self.domain, self.source_document)


def _material_key(domain: str | None, source_document: str | None) -> tuple[str, str] | None:
    """("domain", d) for a seeded concept, ("document", doc) for an uploaded one, None when neither is set."""
    if domain:
        return ("domain", domain)
    if source_document:
        return ("document", source_document)
    return None


@dataclass
class PlanTutorRetrieval(TutorRetrieval):
    """``TutorRetrieval`` of a plan chat; the extra fields go into the turn trace."""

    material_kind: str | None = None
    anchor_concept_id: str | None = None
    anchor_added: bool = False
    replaced_concept_ids: list[str] = field(default_factory=list)

    def trace(self) -> dict[str, Any]:
        d = super().trace()
        d["policy"] = "plan_v2"
        return d


def retrieve_for_plan_chat(conn, query: str, student_id: str, *, plan: Sequence[PlanConcept],
                           anchor: PlanConcept | None, retriever, encode: Callable[[str], list[float]],
                           scorer: Callable[[str, Sequence[str]], list[float]], tau_gate: float | None,
                           enforce_gate: bool, excluded: Sequence[str] | None = None,
                           top_k: int = 3) -> PlanTutorRetrieval:
    """Plan-chat retrieval (see the section comment). Dependencies are injected, as in v2.

    ``anchor`` is the plan concept the turn follows (None for a free question); ``excluded`` are the
    chat's excluded uploads (``document_scope.excluded_documents()``)."""
    from src.agents.concepts import normalize_concept_key

    if enforce_gate and tau_gate is None:
        raise GateNotCalibratedError("plan-chat retrieval with an enforced gate needs a tau_gate")
    warnings: list[str] = []
    excluded_set = set(excluded or ())
    by_name = {normalize_concept_key(c.name): c for c in plan if c.name}
    plan_by_id = {c.id: c for c in plan}

    results: list[dict] = []
    replaced: list[str] = []
    for r in list(retriever.retrieve(query, student_id, top_k=top_k) or []):
        twin = by_name.get(normalize_concept_key(r.get("concept") or r.get("name") or ""))
        if twin is not None and r.get("concept_id") != twin.id:
            replaced.append(str(r.get("concept_id")))
            r = {**r, "concept_id": twin.id, "concept": twin.name, "name": twin.name,
                 "description": twin.description or r.get("description"), "mastery": None}
        if all(r.get("concept_id") != o.get("concept_id") for o in results):
            results.append(r)

    anchor_added = False
    if anchor is not None:
        at = next((i for i, r in enumerate(results) if r.get("concept_id") == anchor.id), None)
        if at is None:
            anchor_added = True
            results.insert(0, {"concept_id": anchor.id, "concept": anchor.name, "name": anchor.name,
                               "description": anchor.description, "mastery": None, "hybrid_score": 0.0,
                               "graph_neighborhood": {}})
        else:
            results.insert(0, results.pop(at))
    results = results[:top_k]
    if not results:
        return PlanTutorRetrieval(context="", passed=not enforce_gate, gate_score=None, tau_gate=tau_gate,
                                  domain=None, warnings=["no concepts retrieved"], replaced_concept_ids=replaced)

    # Mastery of the plan concepts that replaced a copy (or were added): the copy's score is not the plan's.
    need = [r["concept_id"] for r in results if r.get("mastery") is None]
    if need:
        rows = conn.query(Q_PLAN_MASTERY, {"student_id": student_id, "ids": need})
        if rows is None:
            warnings.append("plan-concept mastery lookup failed (query returned None); shown as 0%")
        scores = {r["id"]: r.get("score") for r in _rows(rows)}
        for r in results:
            if r.get("mastery") is None:
                r["mastery"] = float(scores.get(r["concept_id"]) or 0.0)

    ids = [r.get("concept_id") for r in results if r.get("concept_id")]
    rows = conn.query(Q_CONCEPT_MATERIALS, {"ids": ids})
    if rows is None:
        warnings.append("concept-material lookup failed (query returned None); plan materials used")
    material_of = {cid: c.material for cid, c in plan_by_id.items()}
    material_of.update({r["id"]: _material_key(r.get("domain"), r.get("source_document")) for r in _rows(rows)})
    top_id = results[0].get("concept_id")
    material = anchor.material if anchor is not None else material_of.get(top_id)
    if material is None:
        warnings.append(f"concept {top_id!r} has no domain or source document; no material filter and no excerpts")
    kept = [r for r in results if material is None or material_of.get(r.get("concept_id")) == material]
    dropped = [r.get("concept_id") for r in results if r not in kept]

    chunks: list[dict] = []
    if material is not None:
        kind, value = material
        if kind == "document" and value in excluded_set:
            warnings.append(f"document {value!r} is excluded from this chat; no excerpts")
        else:
            if kind == "document":
                q, params = Q_DOCUMENT_CHUNKS, {"document_id": value}
            elif excluded_set:
                q, params = Q_DOMAIN_CHUNKS_SCOPED, {"domain": value, "excluded": sorted(excluded_set)}
            else:
                q, params = Q_DOMAIN_CHUNKS, {"domain": value}
            chunk_rows = conn.query(q, {"emb": encode(query), "limit": CHUNKS_SCORED, **params})
            if chunk_rows is None:
                warnings.append(f"{kind} chunk lookup failed (query returned None); no excerpts")
            else:
                chunks = [r for r in _rows(chunk_rows) if r.get("content")]
                if not chunks:
                    warnings.append(f"no course excerpts for {kind} {value!r}")

    cards = [f"{r.get('concept', '')}. {r.get('description') or ''}".strip() for r in kept]
    texts = cards + [c["content"][:PLAN_EXCERPT_CHARS] for c in chunks]
    scores = list(scorer(query, texts)) if texts else []
    if len(scores) != len(texts):
        raise ValueError(f"cross-encoder returned {len(scores)} scores for {len(texts)} candidates")
    card_scores, chunk_scores = scores[:len(cards)], scores[len(cards):]
    gate_score = max(scores) if scores else None
    passed = (not enforce_gate) or (gate_score is not None and gate_score >= tau_gate)

    ranked_chunks = sorted(zip(chunks, chunk_scores), key=lambda p: p[1], reverse=True)[:CHUNKS_KEPT]
    score_map = {f"concept:{r.get('concept_id')}": s for r, s in zip(kept, card_scores)}
    score_map.update({f"chunk:{c.get('id')}": s for c, s in zip(chunks, chunk_scores)})

    context = ""
    if passed:
        blocks = ["=== Retrieved Knowledge Context ===", *(_concept_block(r) for r in kept)]
        if ranked_chunks:
            blocks.append("\n--- Course excerpts (from the chat's material) ---")
            blocks.extend(f'\n  📄 "{c["content"][:PLAN_EXCERPT_CHARS].strip()}"' for c, _ in ranked_chunks)
        context = "\n".join(blocks)

    return PlanTutorRetrieval(
        context=context, passed=passed, gate_score=gate_score, tau_gate=tau_gate,
        domain=material[1] if material else None,
        concept_ids=[r.get("concept_id") for r in kept], concept_names=[r.get("concept") for r in kept],
        chunk_ids=[c.get("id") for c, _ in ranked_chunks], dropped_concept_ids=dropped,
        scores=score_map, warnings=warnings, material_kind=material[0] if material else None,
        anchor_concept_id=anchor.id if anchor is not None else None, anchor_added=anchor_added,
        replaced_concept_ids=replaced)


def retrieve_for_plan_chat_live(conn, query: str, student_id: str, *, plan: Sequence[PlanConcept],
                                anchor: PlanConcept | None, enforce_gate: bool) -> PlanTutorRetrieval:
    """Production wiring of ``retrieve_for_plan_chat`` (real retriever, MiniLM, cross-encoder). The tuned
    ``tau_gate`` is read only when the gate is enforced, so plan chats work with the gate policy ``off``."""
    from src.retrieval import document_scope
    from src.retrieval.hybrid import HybridRetriever

    scorer = default_scorer()
    return retrieve_for_plan_chat(
        conn, query, student_id, plan=plan, anchor=anchor, retriever=HybridRetriever(conn), encode=default_encode,
        scorer=lambda q, t: scorer.score(q, t, purpose="tutor_gate"),
        tau_gate=load_tau_gate() if enforce_gate else None, enforce_gate=enforce_gate,
        excluded=sorted(document_scope.excluded_documents() or ()))


def seeded_subjects(conn) -> list[str] | None:
    """The domains with Concept nodes (for the abstention message), or None if the read failed."""
    rows = conn.query(Q_SUBJECTS)
    if rows is None:
        return None
    return [r["domain"] for r in _rows(rows) if r.get("domain")]


# --------------------------------------------------------------------------- #
# Production wiring (lazy: models load on first use)
# --------------------------------------------------------------------------- #

_scorer = None


def default_scorer():
    global _scorer
    if _scorer is None:
        from src.retrieval.cross_encoder import CrossEncoderScorer

        _scorer = CrossEncoderScorer()
    return _scorer


def default_encode(text: str) -> list[float]:
    from src.retrieval.search import ENCODE_LOCK, _get_sentence_transformer

    model = _get_sentence_transformer("all-MiniLM-L6-v2")
    with ENCODE_LOCK:
        return model.encode(text).tolist()


def retrieve_for_tutor(conn, query: str, student_id: str, *, enforce_gate: bool = True) -> TutorRetrieval:
    """Policy ``v2`` entry point used by the Tutor (real retriever, MiniLM, cross-encoder)."""
    from src.retrieval.hybrid import HybridRetriever

    scorer = default_scorer()
    return retrieve_for_tutor_v2(conn, query, student_id, retriever=HybridRetriever(conn), encode=default_encode,
                                 scorer=lambda q, t: scorer.score(q, t, purpose="tutor_gate"),
                                 tau_gate=load_tau_gate(), enforce_gate=enforce_gate)
