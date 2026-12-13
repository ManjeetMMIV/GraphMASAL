"""
Adaptive CH-RAG (v2) unit tests: gating triggers, formula-safe compression, and bounded
fallback (max_retries = 1). Offline: search, cross-encoder, HyDE and graph are fakes.
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.retrieval.adaptive_chrag import (
    TRIGGER_LOW_SCORE, TRIGGER_PREREQ_GAP, AdaptiveCHRAG, AdaptiveCHRAGConfig, GraphExpansion, Neo4jPrereqExpander,
)
from src.retrieval.formula_safe import compress_chunk, is_formula_sentence, split_sentences
from src.retrieval.hybrid_search import Candidate, SearchResult

QUERY = "how does gradient descent update the weights"


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #

class FakeSearch:
    def __init__(self, initial: dict[str, str], hyde: dict[str, str] | None = None):
        self.initial, self.hyde = initial, hyde or {}
        self.calls: list[tuple[str, str]] = []

    def search(self, query, *, candidate_k=None, source="hybrid"):
        self.calls.append((query, source))
        docs = self.hyde if source == "hyde" else self.initial
        cands = [Candidate(cid, text, "Deep Learning", source=source, rrf_score=1.0 / (60 + i))
                 for i, (cid, text) in enumerate(docs.items(), start=1)]
        return SearchResult(cands, [0.1, 0.2, 0.3], {"embed": 1.0, "dense": 2.0, "bm25": 0.5, "fusion": 0.1})


class FakeScorer:
    """Score = the value registered for the text (default 0.0); records every (query, text)."""

    def __init__(self, scores: dict[str, float]):
        self.scores = scores
        self.seen: list[tuple[str, str]] = []

    def __call__(self, query, texts):
        self.seen.extend((query, t) for t in texts)
        return [self.scores.get(t, 0.0) for t in texts]


class FakeGraph:
    def __init__(self, candidates: list[Candidate] | None = None):
        self.candidates = candidates or []
        self.calls = 0

    def expand(self, chunk_ids, embedding, *, concept_k, chunks_per_prereq):
        self.calls += 1
        return GraphExpansion(list(self.candidates), ["anchor-a"], ["prereq-p"], 3.0)


class FakeHyde:
    def __init__(self):
        self.calls = 0

    def __call__(self, query):
        self.calls += 1
        return "a hypothetical textbook answer"


def make_pipeline(initial_scores: dict[str, float], *, theta=0.5, tau=0.2, max_retries=1,
                  hyde_docs: dict[str, float] | None = None, graph_docs: dict[str, float] | None = None):
    initial = {f"c{i}": text for i, text in enumerate(initial_scores)}
    hyde = {f"h{i}": text for i, text in enumerate(hyde_docs or {})}
    graph_cands = [Candidate(f"concept:g{i}", text, source="graph_concept") for i, text in enumerate(graph_docs or {})]
    scorer = FakeScorer({**initial_scores, **(hyde_docs or {}), **(graph_docs or {})})
    search, hyde_fn, graph = FakeSearch(initial, hyde), FakeHyde(), FakeGraph(graph_cands)
    cfg = AdaptiveCHRAGConfig(theta=theta, tau_abstain=tau, max_retries=max_retries, top_k=2)
    return AdaptiveCHRAG(cfg, search=search, score_fn=scorer, hyde_fn=hyde_fn, graph_expander=graph), search, scorer, hyde_fn, graph


# --------------------------------------------------------------------------- #
# Gating (Step B)
# --------------------------------------------------------------------------- #

def test_low_top1_score_triggers_expansion_once():
    p, search, scorer, hyde, graph = make_pipeline({"weak a": 0.30, "weak b": 0.20},
                                                   hyde_docs={"hyde hit": 0.70}, graph_docs={"prereq card": 0.40})
    r = p.retrieve(QUERY)
    assert r.triggered_expansion and r.trigger_reasons == [TRIGGER_LOW_SCORE]
    assert (hyde.calls, graph.calls, r.retries_used) == (1, 1, 1)
    assert r.ce_top1 == pytest.approx(0.30) and r.ce_top1_post == pytest.approx(0.70)
    assert r.chunk_ids == ["h0", "concept:g0"]           # re-ranked union pool, top_k=2
    assert r.insufficient_evidence is False
    assert {q for q, _ in scorer.seen} == {QUERY}         # expansion is scored against the ORIGINAL query


def test_top1_equal_to_theta_does_not_trigger():
    p, search, _, hyde, graph = make_pipeline({"exact": 0.5, "other": 0.1}, theta=0.5)
    r = p.retrieve(QUERY)
    assert not r.triggered_expansion and r.trigger_reasons == []
    assert (hyde.calls, graph.calls) == (0, 0)


def test_high_score_without_gap_makes_no_hyde_or_graph_calls():
    p, search, _, hyde, graph = make_pipeline({"strong": 0.95, "ok": 0.6})
    r = p.retrieve(QUERY)
    assert not r.triggered_expansion and r.retries_used == 0 and r.ce_top1_post is None
    assert (hyde.calls, graph.calls) == (0, 0)
    assert search.calls == [(QUERY, "hybrid")]             # Step A only
    assert r.latency_ms["hyde"] == 0.0 and r.latency_ms["graph"] == 0.0
    assert set(r.search_timings_ms) == {"embed", "dense", "bm25", "fusion"}
    assert r.insufficient_evidence is False


def test_prerequisite_gap_flag_forces_expansion_even_with_high_score():
    p, _, _, hyde, graph = make_pipeline({"strong": 0.95, "ok": 0.6}, graph_docs={"prereq card": 0.3})
    r = p.retrieve(QUERY, prerequisite_gap=True)
    assert r.triggered_expansion and r.trigger_reasons == [TRIGGER_PREREQ_GAP]
    assert (hyde.calls, graph.calls) == (1, 1)
    assert r.chunk_ids[0] == "c0"                          # noisy expansion cannot displace better evidence
    assert r.insufficient_evidence is False


def test_both_triggers_are_reported():
    p, *_ = make_pipeline({"weak": 0.1}, theta=0.5)
    r = p.retrieve(QUERY, prerequisite_gap=True)
    assert r.trigger_reasons == [TRIGGER_LOW_SCORE, TRIGGER_PREREQ_GAP]


def test_empty_retrieval_counts_as_low_score():
    p, *_ = make_pipeline({}, theta=0.5, tau=0.2)
    r = p.retrieve(QUERY)
    assert r.ce_top1 == 0.0 and r.triggered_expansion and r.insufficient_evidence is True


# --------------------------------------------------------------------------- #
# Bounded fallback (Step D) and max_retries = 1
# --------------------------------------------------------------------------- #

def test_max_retries_above_one_is_rejected():
    with pytest.raises(ValidationError):
        AdaptiveCHRAGConfig(theta=0.5, tau_abstain=0.2, max_retries=2)
    with pytest.raises(ValidationError):
        AdaptiveCHRAGConfig(theta=0.5, tau_abstain=0.2, max_retries=-1)


def test_still_low_after_expansion_abstains_after_exactly_one_round():
    p, search, _, hyde, graph = make_pipeline({"weak": 0.10}, theta=0.5, tau=0.3,
                                              hyde_docs={"still weak": 0.15}, graph_docs={"irrelevant": 0.05})
    r = p.retrieve(QUERY)
    assert r.triggered_expansion and r.retries_used == 1
    assert (hyde.calls, graph.calls) == (1, 1)
    assert [s for _, s in search.calls] == ["hybrid", "hyde"]   # initial + one HyDE re-search, nothing more
    assert r.ce_top1_post == pytest.approx(0.15)
    assert r.insufficient_evidence is True


def test_max_retries_zero_never_expands_but_still_flags_insufficient_evidence():
    p, _, _, hyde, graph = make_pipeline({"weak": 0.10}, theta=0.5, tau=0.3, max_retries=0)
    r = p.retrieve(QUERY)
    assert not r.triggered_expansion and r.retries_used == 0
    assert r.trigger_reasons == [TRIGGER_LOW_SCORE]
    assert (hyde.calls, graph.calls) == (0, 0)
    assert r.insufficient_evidence is True


def test_tau_is_independent_of_theta():
    cfg = AdaptiveCHRAGConfig(theta=0.0, tau_abstain=0.4)          # no longer rejected
    assert (cfg.theta, cfg.tau_abstain) == (0.0, 0.4)


def test_abstention_still_fires_when_theta_is_zero_and_nothing_expands():
    p, search, _, hyde, graph = make_pipeline({"weak": 0.10}, theta=0.0, tau=0.3)
    r = p.retrieve(QUERY)
    assert not r.triggered_expansion and r.retries_used == 0 and r.ce_top1_post is None
    assert (hyde.calls, graph.calls) == (0, 0) and [s for _, s in search.calls] == ["hybrid"]
    assert r.insufficient_evidence is True                         # final top-1 (0.10) < tau (0.3)
    ok, *_ = make_pipeline({"strong": 0.90}, theta=0.0, tau=0.3)
    assert ok.retrieve(QUERY).insufficient_evidence is False


def test_tau_above_theta_abstains_on_the_post_expansion_score():
    p, *_ = make_pipeline({"weak": 0.10}, theta=0.2, tau=0.5, hyde_docs={"better": 0.4})
    r = p.retrieve(QUERY)
    assert r.triggered_expansion and r.ce_top1_post == pytest.approx(0.4)
    assert r.insufficient_evidence is True                         # 0.4 < tau 0.5, with tau > theta


def test_untuned_thresholds_refuse_to_retrieve():
    cfg = AdaptiveCHRAGConfig()
    p = AdaptiveCHRAG(cfg, search=FakeSearch({"c": "x"}), score_fn=FakeScorer({}), hyde_fn=FakeHyde(),
                      graph_expander=FakeGraph())
    with pytest.raises(ValueError, match="untuned"):
        p.retrieve(QUERY)


def test_explore_returns_both_branches_without_thresholds():
    cfg = AdaptiveCHRAGConfig(top_k=1)
    scorer = FakeScorer({"weak": 0.2, "hyde hit": 0.9})
    hyde = FakeHyde()
    p = AdaptiveCHRAG(cfg, search=FakeSearch({"c0": "weak"}, {"h0": "hyde hit"}), score_fn=scorer,
                      hyde_fn=hyde, graph_expander=FakeGraph())
    ex = p.explore(QUERY)
    assert ex["plain"].chunk_ids == ["c0"] and not ex["plain"].triggered_expansion
    assert ex["expanded"].chunk_ids == ["h0"] and ex["expanded"].ce_top1_post == pytest.approx(0.9)
    assert ex["plain"].insufficient_evidence is None and hyde.calls == 1


# --------------------------------------------------------------------------- #
# Formula-safe compression (Step C)
# --------------------------------------------------------------------------- #

FORMULA_INLINE = r"The empirical loss is $L(\theta) = \frac{1}{n} \sum_i \ell_i$ over the batch."
FORMULA_EQ = "The update rule is w = w - eta * g for every step."
FORMULA_BLOCK = r"$$\nabla_\theta J(\theta) = 0.5 \cdot E[g]$$"
FORMULA_ENV = r"\begin{equation} y = m x + b. \end{equation}"
PROSE_RELEVANT = "Gradient descent moves the weights against the gradient of the loss."
FILLER = [
    "The lecture notes were written for an introductory machine learning course.",
    "Several historical remarks about the field are included in the appendix.",
    "Readers are encouraged to attempt the exercises at the end of each chapter.",
    "The author thanks the teaching assistants for their careful proofreading.",
    "A list of recommended textbooks appears on the course website.",
    "Office hours are held weekly in the computer science building.",
]


def _long_chunk() -> str:
    parts = [PROSE_RELEVANT, FILLER[0], FORMULA_INLINE, FILLER[1], FORMULA_EQ, FILLER[2],
             FORMULA_BLOCK, FILLER[3], FORMULA_ENV, FILLER[4], FILLER[5]]
    text = " ".join(parts)
    assert len(text) >= 600
    return text


def test_short_chunk_is_returned_unchanged_without_scoring():
    calls = []
    text = "Short chunk with x = 1. And more prose here."
    res = compress_chunk(QUERY, text, lambda q, t: calls.append(t) or [0.0] * len(t), min_chars=600)
    assert res.text == text and res.skipped and calls == []


def test_formula_sentences_survive_verbatim_even_when_prose_is_dropped():
    text = _long_chunk()
    seen = []

    def score_fn(query, sentences):
        seen.extend(sentences)
        return [1.0 if "gradient" in s.lower() else 0.0 for s in sentences]

    res = compress_chunk(QUERY, text, score_fn, min_chars=600, keep_ratio=0.5, min_keep=3)
    assert not res.skipped and len(res.text) < len(text)
    for formula in (FORMULA_INLINE, FORMULA_EQ, FORMULA_BLOCK, FORMULA_ENV):
        assert formula in res.text, formula              # verbatim
        assert formula not in seen                       # formulas are kept, never scored away
    assert PROSE_RELEVANT in res.text
    positions = [res.text.index(s) for s in (PROSE_RELEVANT, FORMULA_INLINE, FORMULA_EQ, FORMULA_BLOCK, FORMULA_ENV)]
    assert positions == sorted(positions)                # original order preserved
    assert sum(f in res.text for f in FILLER) == 3       # ceil(0.5 * 7 prose) = 4 kept prose incl. the relevant one


def test_sentence_splitter_never_breaks_inside_math_and_isolates_display_blocks():
    sentences = split_sentences(f"Intro sentence. {FORMULA_ENV} Outro sentence. {FORMULA_BLOCK} End.")
    assert sentences == ["Intro sentence.", FORMULA_ENV, "Outro sentence.", FORMULA_BLOCK, "End."]
    assert split_sentences(FORMULA_INLINE + " Next one.") == [FORMULA_INLINE, "Next one."]


@pytest.mark.parametrize("sentence, expected", [
    ("Energy is $E = mc^2$ here.", True),
    ("The rank equals n = 3.", True),
    (r"See \begin{align} a &= b \end{align}", True),
    ("The state |0⟩ evolves under H.", True),
    ("Backpropagation computes gradients efficiently.", False),
])
def test_formula_detection(sentence, expected):
    assert is_formula_sentence(sentence) is expected


def test_pipeline_applies_formula_safe_compression_to_selected_chunks():
    long_chunk = _long_chunk()
    scorer = FakeScorer({long_chunk: 0.9, PROSE_RELEVANT: 1.0})
    cfg = AdaptiveCHRAGConfig(theta=0.5, tau_abstain=0.2, top_k=1, compress=True)
    p = AdaptiveCHRAG(cfg, search=FakeSearch({"c0": long_chunk}), score_fn=scorer, hyde_fn=FakeHyde(),
                      graph_expander=FakeGraph())
    r = p.retrieve(QUERY)
    assert r.compression[0]["skipped"] is False
    for formula in (FORMULA_INLINE, FORMULA_EQ, FORMULA_BLOCK, FORMULA_ENV):
        assert formula in r.contexts[0]
    assert r.latency_ms["compression"] > 0.0


def test_compress_is_off_by_default_and_passes_selected_chunks_verbatim():
    long_chunk = _long_chunk()
    scorer = FakeScorer({long_chunk: 0.9, PROSE_RELEVANT: 1.0})
    cfg = AdaptiveCHRAGConfig(theta=0.5, tau_abstain=0.2, top_k=1)   # compress defaults to False
    p = AdaptiveCHRAG(cfg, search=FakeSearch({"c0": long_chunk}), score_fn=scorer, hyde_fn=FakeHyde(),
                      graph_expander=FakeGraph())
    r = p.retrieve(QUERY)
    assert r.contexts == [long_chunk]                              # whole chunk, untouched
    assert [t for _, t in scorer.seen] == [long_chunk]             # only the Step A rerank call
    assert r.compression == [{"chunk_id": "c0", "skipped": True, "reason": "disabled", "n_sentences": 0,
                              "kept_indices": [], "formula_indices": [], "scorer_calls": 0, "latency_ms": 0.0,
                              "chars_out": len(long_chunk)}]
    assert r.latency_ms["compression"] == 0.0
    assert AdaptiveCHRAGConfig().compress is False                 # Step C is off by default


# --------------------------------------------------------------------------- #
# Neo4j prerequisite expander
# --------------------------------------------------------------------------- #

class FakeConn:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def query(self, query, parameters=None, db=None):
        self.calls.append((query, parameters))
        return self.rows


def test_prereq_expander_builds_concept_cards_and_chunks_in_one_round_trip():
    rows = [{"prereq_id": "dl-linreg", "name": "Linear Regression", "description": "Least squares.",
             "domain": "Deep Learning", "anchor_ids": ["dl-gd"],
             "chunks": [{"id": "pdf-1", "content": "chunk text", "domain": "Deep Learning", "score": 0.6}]}]
    conn = FakeConn(rows)
    out = Neo4jPrereqExpander(conn).expand(["pdf-9"], [0.1] * 384, concept_k=2, chunks_per_prereq=2)
    assert len(conn.calls) == 1
    query, params = conn.calls[0]
    assert "IS_PREREQUISITE_FOR" in query and "concept_embedding" in query
    assert params["chunk_ids"] == ["pdf-9"] and params["per"] == 2 and params["concept_k"] == 2
    assert [c.chunk_id for c in out.candidates] == ["concept:dl-linreg", "pdf-1"]
    assert out.candidates[0].content == "Linear Regression: Least squares."
    assert out.anchor_concepts == ["dl-gd"] and out.prerequisite_concepts == ["dl-linreg"]


def test_prereq_expander_surfaces_query_failures():
    with pytest.raises(RuntimeError):
        Neo4jPrereqExpander(FakeConn(None)).expand(["pdf-9"], [0.1], concept_k=2, chunks_per_prereq=2)
