"""
Local cross-encoder relevance scorer (Adaptive CH-RAG v2)
=========================================================
Scores (query, passage) pairs with a sentence-transformers ``CrossEncoder`` running
locally. Adaptive CH-RAG uses it in place of v1's LLM judge, and it also drives the
gating and abstention decisions.

Calibration: we take the model's raw logit and apply an explicit sigmoid, so every
supported model returns a score in [0, 1] whatever activation its config declares.
The scale is model-specific. Thresholds (theta, tau_abstain) are tuned on the val
split for one model and must be retuned when the model changes.

Each ``score`` call records its exact wall-clock latency (``time.perf_counter``, ms).
Model load and warm-up are timed separately, so they are never charged to a query.
"""
from __future__ import annotations

import logging
import math
import os
import time
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from functools import lru_cache
from io import StringIO
from typing import Any, Sequence

DEFAULT_CROSS_ENCODER = "cross-encoder/ms-marco-MiniLM-L-6-v2"
SUPPORTED_CROSS_ENCODERS = (DEFAULT_CROSS_ENCODER, "BAAI/bge-reranker-base")


def sigmoid(x: float) -> float:
    """Numerically stable logistic function."""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    z = math.exp(x)
    return z / (1.0 + z)


def _verbose() -> bool:
    return os.getenv("GRAPHMASAL_VERBOSE_RETRIEVAL", "0").strip().lower() in {"1", "true", "yes", "on"}


def _load_cross_encoder(model_name: str, max_length: int):
    """The shared cross-encoder on the active backend (``GRAPHMASAL_MODEL_BACKEND``): a
    sentence-transformers ``CrossEncoder`` (``torch``, default) or ``OnnxCrossEncoder`` (``onnx``)."""
    from src.retrieval.onnx_models import get_model_backend, get_onnx_cross_encoder

    if get_model_backend() == "onnx":
        return get_onnx_cross_encoder(model_name, max_length)
    return _load_torch_cross_encoder(model_name, max_length)


@lru_cache(maxsize=2)
def _load_torch_cross_encoder(model_name: str, max_length: int):
    from src.retrieval.onnx_models import log_model_load

    with log_model_load("cross-encoder", model_name, "torch"):
        return _build_torch_cross_encoder(model_name, max_length)


def _build_torch_cross_encoder(model_name: str, max_length: int):
    from sentence_transformers import CrossEncoder

    if _verbose():
        return CrossEncoder(model_name, max_length=max_length)
    logging.getLogger("transformers").setLevel(logging.ERROR)
    logging.getLogger("sentence_transformers").setLevel(logging.ERROR)
    with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
        return CrossEncoder(model_name, max_length=max_length)


@dataclass(frozen=True)
class ScoreCall:
    """One ``score`` call: how many pairs, its wall-clock latency and what it was for."""
    n_pairs: int
    latency_ms: float
    purpose: str


class CrossEncoderScorer:
    """Sigmoid-calibrated cross-encoder relevance scores with per-call latency records.

    ``model`` lets tests inject a fake object with a ``predict(pairs, **kwargs)`` method.
    """

    def __init__(self, model_name: str = DEFAULT_CROSS_ENCODER, *, batch_size: int = 32,
                 max_length: int = 512, model: Any = None):
        self.model_name = model_name
        self.batch_size = batch_size
        self.max_length = max_length
        self._model = model
        self.load_ms: float | None = 0.0 if model is not None else None
        self.calls: list[ScoreCall] = []

    @property
    def model(self):
        if self._model is None:
            t0 = time.perf_counter()
            self._model = _load_cross_encoder(self.model_name, self.max_length)
            self.load_ms = (time.perf_counter() - t0) * 1000
        return self._model

    def logits(self, query: str, texts: Sequence[str]) -> list[float]:
        """Raw model logits (no activation) for each (query, text) pair."""
        if not texts:
            return []
        pairs = [(query, t) for t in texts]
        kwargs: dict[str, Any] = {"batch_size": self.batch_size, "show_progress_bar": False,
                                  "convert_to_numpy": True}
        if getattr(self.model, "returns_raw_logits", False):  # OnnxCrossEncoder: already raw, no torch
            return [float(x) for x in list(self.model.predict(pairs, **kwargs))]
        try:
            import torch

            kwargs["activation_fn"] = torch.nn.Identity()
        except ImportError:  # pragma: no cover - torch ships with sentence-transformers
            pass
        raw = self.model.predict(pairs, **kwargs)
        return [float(x) for x in list(raw)]

    def score(self, query: str, texts: Sequence[str], *, purpose: str = "rerank") -> list[float]:
        """Calibrated scores in [0, 1], one per text, in input order. Records exact latency."""
        model = self.model  # load outside the timed region
        del model
        t0 = time.perf_counter()
        scores = [sigmoid(x) for x in self.logits(query, texts)]
        self.calls.append(ScoreCall(len(texts), (time.perf_counter() - t0) * 1000, purpose))
        return scores

    __call__ = score

    def warmup(self) -> float:
        """Load the model and run one throwaway pair; returns the warm-up latency (ms), not recorded as a call."""
        model = self.model
        del model
        t0 = time.perf_counter()
        self.logits("warm up", ["warm up"])
        return (time.perf_counter() - t0) * 1000

    def take_calls(self) -> list[ScoreCall]:
        """Return and clear the calls recorded since the last ``take_calls``."""
        calls, self.calls = self.calls, []
        return calls
