"""Unit tests for BM25 + dense RRF hybrid search and the cross-encoder scorer (offline, fakes only)."""
from __future__ import annotations

import math

import pytest

from src.retrieval.cross_encoder import CrossEncoderScorer, sigmoid
from src.retrieval.hybrid_search import (
    DENSE_CHUNK_INDEX, BM25Index, Chunk, HybridChunkSearch, reciprocal_rank_fusion, run_query, tokenize,
)

CORPUS = [
    Chunk("dl-1", "Gradient descent updates the weights using the gradient of the loss function.", "Deep Learning"),
    Chunk("db-1", "A B+ tree index keeps keys sorted for range scans in a database.", "Database Systems"),
    Chunk("qc-1", "A qubit is a superposition of the computational basis states.", "Quantum Computing"),
    Chunk("bio-1", "Transcription copies DNA into messenger RNA in the nucleus.", "Molecular Genetics"),
]


# --------------------------------------------------------------------------- #
# RRF
# --------------------------------------------------------------------------- #

def test_rrf_arithmetic_and_deterministic_ties():
    fused = reciprocal_rank_fusion([["a", "b", "c"], ["b", "a", "d"]], k=60)
    scores = dict(fused)
    assert scores["a"] == pytest.approx(1 / 61 + 1 / 62) and scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert scores["c"] == pytest.approx(1 / 63) and scores["d"] == pytest.approx(1 / 63)
    assert [d for d, _ in fused] == ["a", "b", "c", "d"]          # equal scores break by id


def test_rrf_counts_duplicates_once_and_rewards_agreement():
    fused = dict(reciprocal_rank_fusion([["x", "x", "y"], ["y"]], k=0))
    assert fused["x"] == pytest.approx(1.0)                        # first position only
    assert fused["y"] == pytest.approx(1 / 3 + 1.0)
    with pytest.raises(ValueError):
        reciprocal_rank_fusion([["a"]], k=-1)


# --------------------------------------------------------------------------- #
# BM25
# --------------------------------------------------------------------------- #

def test_tokenize_lowercases_and_drops_stopwords():
    assert tokenize("The Gradient of the LOSS, and B+ trees!") == ["gradient", "loss", "b", "trees"]


def test_bm25_ranks_lexical_match_first_and_skips_zero_scores():
    index = BM25Index(CORPUS)
    hits = index.search("how does gradient descent update weights", k=3)
    assert hits[0][0] == "dl-1"
    assert all(score > 0 for _, score in hits)
    assert index.search("the and of", k=3) == []                    # only stopwords -> no query terms


def test_bm25_corpus_hash_is_order_independent_and_guards_input():
    assert BM25Index(CORPUS).corpus_sha256 == BM25Index(list(reversed(CORPUS))).corpus_sha256
    with pytest.raises(ValueError):
        BM25Index([])
    with pytest.raises(ValueError):
        BM25Index([CORPUS[0], CORPUS[0]])


# --------------------------------------------------------------------------- #
# Hybrid search against a fake Neo4j
# --------------------------------------------------------------------------- #

class FakeConn:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def query(self, query, parameters=None, db=None):
        self.calls.append((query, parameters))
        return self.rows


def _dense_rows():
    return [
        {"id": "qc-1", "content": CORPUS[2].content, "domain": "Quantum Computing", "score": 0.81},
        {"id": "dl-1", "content": CORPUS[0].content, "domain": "Deep Learning", "score": 0.79},
    ]


def test_hybrid_search_fuses_dense_and_bm25_over_the_same_chunks():
    conn = FakeConn(_dense_rows())
    search = HybridChunkSearch(conn, BM25Index(CORPUS), lambda text: [0.5] * 384, candidate_k=5, rrf_k=60)
    sr = search.search("gradient descent weights")
    query, params = conn.calls[0]
    assert f"'{DENSE_CHUNK_INDEX}'" in query and params["k"] == 5 and len(params["embedding"]) == 384
    ids = [c.chunk_id for c in sr.candidates]
    assert ids[0] == "dl-1"                                         # in both lists -> highest RRF
    assert set(ids) >= {"dl-1", "qc-1"}
    top = sr.candidates[0]
    assert top.dense_rank == 2 and top.bm25_rank == 1 and top.rrf_score == pytest.approx(1 / 62 + 1 / 61)
    assert set(sr.timings_ms) == {"embed", "dense", "bm25", "fusion"} and sr.total_ms >= 0


def test_dense_only_returns_top_k_in_index_order():
    conn = FakeConn(_dense_rows())
    sr = HybridChunkSearch(conn, BM25Index(CORPUS), lambda t: [0.0] * 384).dense_only("q", k=2)
    assert [c.chunk_id for c in sr.candidates] == ["qc-1", "dl-1"]
    assert [c.dense_rank for c in sr.candidates] == [1, 2] and conn.calls[0][1]["k"] == 2


def test_run_query_raises_when_the_connection_swallowed_an_error():
    with pytest.raises(RuntimeError):
        run_query(FakeConn(None), "RETURN 1")


# --------------------------------------------------------------------------- #
# Cross-encoder scorer
# --------------------------------------------------------------------------- #

class FakeCrossEncoder:
    def __init__(self, logits):
        self.logits, self.calls = logits, []

    def predict(self, pairs, **kwargs):
        self.calls.append((pairs, kwargs))
        return self.logits[: len(pairs)]


def test_scorer_applies_explicit_sigmoid_to_raw_logits_and_records_latency():
    fake = FakeCrossEncoder([0.0, 2.0, -2.0])
    scorer = CrossEncoderScorer("fake/model", model=fake)
    scores = scorer.score("q", ["a", "b", "c"])
    assert scores == pytest.approx([0.5, 1 / (1 + math.exp(-2)), 1 / (1 + math.exp(2))])
    pairs, kwargs = fake.calls[0]
    assert pairs == [("q", "a"), ("q", "b"), ("q", "c")]
    assert type(kwargs["activation_fn"]).__name__ == "Identity"    # raw logits, calibrated by us
    calls = scorer.take_calls()
    assert len(calls) == 1 and calls[0].n_pairs == 3 and calls[0].latency_ms >= 0
    assert scorer.take_calls() == []


def test_scorer_skips_model_for_empty_input_and_sigmoid_is_stable():
    fake = FakeCrossEncoder([])
    scorer = CrossEncoderScorer("fake/model", model=fake)
    assert scorer.score("q", []) == [] and fake.calls == []
    assert sigmoid(1000.0) == pytest.approx(1.0) and sigmoid(-1000.0) == pytest.approx(0.0)
