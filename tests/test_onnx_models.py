"""PyTorch-free ONNX model backend (src/retrieval/onnx_models.py) and its wiring into the loaders.

Fakes stand in for the ONNX session and tokenizer, so these tests need no model download. Numerical
parity with the torch path is measured by eval/onnx_parity.py, not here.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from src.retrieval import onnx_models
from src.retrieval.onnx_models import (BACKEND_ENV, OnnxCrossEncoder, OnnxSentenceEncoder, get_model_backend,
                                       hub_repo_id, l2_normalize, mean_pool)

REPO_ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #
class FakeTokenizer:
    """Token count = word count (+1 per pair member); pads to the longest item of the batch."""

    def __init__(self):
        self.batches: list[list] = []

    def encode_batch(self, items):
        self.batches.append(list(items))
        lens = [len(" ".join(i).split()) if isinstance(i, tuple) else len(i.split()) for i in items]
        width = max(lens)
        return [SimpleNamespace(ids=[1] * n + [0] * (width - n), attention_mask=[1] * n + [0] * (width - n),
                                type_ids=[0] * width) for n in lens]


class FakeEncoderSession:
    """Token vector t of a row = [t+1, 2*(t+1)] on real tokens and 100 on padding (must be ignored)."""

    def __init__(self, inputs=("input_ids", "attention_mask", "token_type_ids")):
        self._inputs = inputs
        self.feeds: list[dict] = []

    def get_inputs(self):
        return [SimpleNamespace(name=n) for n in self._inputs]

    def run(self, _outputs, feed):
        self.feeds.append(feed)
        mask = feed["attention_mask"]
        b, t = mask.shape
        pos = np.arange(1, t + 1, dtype=np.float32)
        hidden = np.stack([pos, 2 * pos], axis=-1)[None].repeat(b, axis=0)
        hidden[mask == 0] = 100.0
        return [hidden]


class FakeCrossSession(FakeEncoderSession):
    """Logit of a pair = its number of real tokens."""

    def run(self, _outputs, feed):
        self.feeds.append(feed)
        return [feed["attention_mask"].sum(axis=1, keepdims=True).astype(np.float32)]


def make_encoder(**kw):
    kw.setdefault("normalize", True)
    return OnnxSentenceEncoder("all-MiniLM-L6-v2", session=kw.pop("session", FakeEncoderSession()),
                               tokenizer=kw.pop("tokenizer", FakeTokenizer()), max_seq_length=256, **kw)


# --------------------------------------------------------------------------- #
# Backend selection
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,expected", [(None, "torch"), ("", "torch"), ("  ", "torch"), ("torch", "torch"),
                                          ("onnx", "onnx"), (" ONNX ", "onnx")])
def test_backend_values(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(BACKEND_ENV, raising=False)
    else:
        monkeypatch.setenv(BACKEND_ENV, raw)
    assert get_model_backend() == expected


def test_unknown_backend_fails_loud(monkeypatch):
    monkeypatch.setenv(BACKEND_ENV, "cuda")
    with pytest.raises(ValueError, match="GRAPHMASAL_MODEL_BACKEND"):
        get_model_backend()


def test_bare_model_names_resolve_to_sentence_transformers_org():
    assert hub_repo_id("all-MiniLM-L6-v2") == "sentence-transformers/all-MiniLM-L6-v2"
    assert hub_repo_id("cross-encoder/ms-marco-MiniLM-L-6-v2") == "cross-encoder/ms-marco-MiniLM-L-6-v2"


# --------------------------------------------------------------------------- #
# Pooling / normalisation
# --------------------------------------------------------------------------- #
def test_mean_pool_ignores_padding():
    hidden = np.array([[[1.0, 1.0], [3.0, 5.0], [99.0, 99.0]]], dtype=np.float32)
    mask = np.array([[1, 1, 0]])
    assert mean_pool(hidden, mask).tolist() == [[2.0, 3.0]]


def test_l2_normalize_rows_and_zero_row():
    out = l2_normalize(np.array([[3.0, 4.0], [0.0, 0.0]]))
    assert np.allclose(out[0], [0.6, 0.8])
    assert np.all(np.isfinite(out[1]))


# --------------------------------------------------------------------------- #
# OnnxSentenceEncoder
# --------------------------------------------------------------------------- #
def test_encode_str_is_1d_list_is_2d_and_normalized():
    enc = make_encoder()
    one = enc.encode("a b c")
    many = enc.encode(["a b c", "a"])
    assert one.shape == (2,) and one.dtype == np.float32
    assert many.shape == (2, 2)
    assert np.allclose(np.linalg.norm(many, axis=1), 1.0)
    assert np.allclose(one, many[0])


def test_encode_pools_only_real_tokens():
    enc = make_encoder(normalize=False)
    # "a" padded to width 3 next to "a b c": the padded positions (value 100) must not count.
    out = enc.encode(["a b c", "a"])
    assert np.allclose(out[0], [2.0, 4.0])   # mean of positions 1..3
    assert np.allclose(out[1], [1.0, 2.0])   # position 1 only


def test_normalize_embeddings_flag_normalizes_when_model_does_not():
    enc = make_encoder(normalize=False)
    assert np.allclose(np.linalg.norm(enc.encode(["a b"], normalize_embeddings=True), axis=1), 1.0)


def test_encode_batches_and_caps_requested_batch_size():
    tok = FakeTokenizer()
    enc = make_encoder(tokenizer=tok, batch_size=2)
    enc.encode([f"w{i}" for i in range(5)], batch_size=32)  # 32 is capped to the instance's 2
    assert [len(b) for b in tok.batches] == [2, 2, 1]


def test_token_type_ids_only_when_the_graph_declares_them():
    with_tt, without_tt = FakeEncoderSession(), FakeEncoderSession(inputs=("input_ids", "attention_mask"))
    make_encoder(session=with_tt).encode("a")
    make_encoder(session=without_tt).encode("a")
    assert "token_type_ids" in with_tt.feeds[0]
    assert "token_type_ids" not in without_tt.feeds[0]
    assert with_tt.feeds[0]["input_ids"].dtype == np.int64


# --------------------------------------------------------------------------- #
# OnnxCrossEncoder
# --------------------------------------------------------------------------- #
def make_cross(**kw):
    return OnnxCrossEncoder("cross-encoder/ms-marco-MiniLM-L-6-v2", session=kw.pop("session", FakeCrossSession()),
                            tokenizer=kw.pop("tokenizer", FakeTokenizer()), **kw)


def test_cross_encoder_returns_raw_logits_in_order():
    ce = make_cross()
    out = ce.predict([("q", "a b"), ("q", "a b c d"), ("q", "a")])
    assert out.tolist() == [3.0, 5.0, 2.0]
    assert ce.returns_raw_logits is True


def test_cross_encoder_batches_with_cap_and_handles_empty():
    tok = FakeTokenizer()
    ce = make_cross(tokenizer=tok, batch_size=2)
    ce.predict([("q", "a")] * 3, batch_size=32)
    assert [len(b) for b in tok.batches] == [2, 1]
    assert ce.predict([]).shape == (0,)


def test_cross_encoder_rejects_an_activation():
    with pytest.raises(ValueError, match="raw logits"):
        make_cross().predict([("q", "a")], activation_fn=lambda x: x)


def test_scorer_uses_raw_logits_without_passing_an_activation():
    from src.retrieval.cross_encoder import CrossEncoderScorer, sigmoid

    class Spy:
        returns_raw_logits = True

        def __init__(self):
            self.kwargs = None

        def predict(self, pairs, **kwargs):
            self.kwargs = kwargs
            return np.array([0.0, 2.0], dtype=np.float32)

    spy = Spy()
    scorer = CrossEncoderScorer("fake/model", model=spy)
    assert scorer.score("q", ["a", "b"]) == pytest.approx([0.5, sigmoid(2.0)])
    assert "activation_fn" not in spy.kwargs


# --------------------------------------------------------------------------- #
# Loader routing
# --------------------------------------------------------------------------- #
def test_loaders_route_to_onnx(monkeypatch):
    from src.ingestion import pdf_pipeline
    from src.retrieval import cross_encoder, search
    from src.retrieval.reranker import StructureAwareReranker

    enc, ce = object(), object()
    monkeypatch.setenv(BACKEND_ENV, "onnx")
    monkeypatch.setattr(onnx_models, "get_onnx_sentence_encoder", lambda name: (enc, name))
    monkeypatch.setattr(onnx_models, "get_onnx_cross_encoder", lambda name, max_length=512: (ce, name, max_length))
    monkeypatch.setattr(pdf_pipeline, "get_onnx_sentence_encoder", lambda name: (enc, name))

    assert search._get_sentence_transformer("all-MiniLM-L6-v2") == (enc, "all-MiniLM-L6-v2")
    assert pdf_pipeline._get_embedding_model("all-MiniLM-L6-v2") == (enc, "all-MiniLM-L6-v2")
    assert cross_encoder._load_cross_encoder("m/x", 256) == (ce, "m/x", 256)
    reranker = StructureAwareReranker(conn=None, use_cross_encoder=True, model_name="m/y")
    assert reranker._load_cross_encoder() == (ce, "m/y", 512)


def test_loaders_stay_on_torch_by_default(monkeypatch):
    from src.retrieval import cross_encoder, search

    monkeypatch.delenv(BACKEND_ENV, raising=False)
    monkeypatch.setattr(search, "_get_torch_sentence_transformer", lambda name: ("torch", name))
    monkeypatch.setattr(cross_encoder, "_load_torch_cross_encoder", lambda name, n: ("torch", name, n))
    monkeypatch.setattr(onnx_models, "get_onnx_sentence_encoder", lambda name: pytest.fail("onnx used"))
    assert search._get_sentence_transformer("m") == ("torch", "m")
    assert cross_encoder._load_cross_encoder("m", 512) == ("torch", "m", 512)


def test_app_import_under_onnx_never_imports_torch():
    """The whole API (all routes) imports without torch / sentence_transformers under onnx."""
    code = ("import sys, src.api.server; "
            "bad = sorted(m for m in ('torch', 'sentence_transformers', 'transformers') if m in sys.modules); "
            "print('LOADED', bad); sys.exit(1 if bad else 0)")
    env = {**os.environ, BACKEND_ENV: "onnx"}
    proc = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env, capture_output=True, text=True,
                          timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
