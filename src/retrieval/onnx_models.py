"""
PyTorch-free model backend (ONNX Runtime) for small deployments
================================================================
The app runs two local models: the ``all-MiniLM-L6-v2`` bi-encoder (Neo4j vector index, Tier-1
router, retrieval) and the ``ms-marco-MiniLM-L-6-v2`` cross-encoder. With sentence-transformers they
pull in PyTorch, which by itself pushes the process past a 512 MB instance. This module runs the
same models from the official fp32 ``onnx/model.onnx`` export each Hugging Face repo publishes, with
``tokenizers`` + ``onnxruntime`` only.

Selection: ``GRAPHMASAL_MODEL_BACKEND`` = ``torch`` (default; every eval run and paper number uses
it, and ``baseline_v1`` is untouched) or ``onnx`` (the Render deployment). When it is unset on Render
(which sets ``RENDER`` in every service), the default is ``onnx``: the torch path does not fit a
512 MB instance, so a service created without ``render.yaml`` must not fall back to it. An unknown
value fails loud. Under ``onnx`` neither ``torch`` nor ``sentence_transformers`` is imported.

Every model load prints one ``[models]`` line with the backend and the process's resident memory
before and after (Linux ``/proc``; ``n/a`` elsewhere), so a deployment log shows what a load cost.

The classes mirror the parts of the sentence-transformers API the app calls:

* ``OnnxSentenceEncoder.encode``: str -> 1-D float32 array, list -> 2-D; mean pooling over the
  attention mask, then L2 normalisation (the model's ``Normalize`` module, checked at load).
* ``OnnxCrossEncoder.predict``: raw logits, one per pair (sentence-transformers' default activation
  for this one-label model is Identity, so the output matches ``CrossEncoder.predict``).

Parity with the torch path is measured by ``eval/onnx_parity.py``.

Memory: the session runs with one thread, the CPU memory arena and memory-pattern planning off, and
batches of at most 8 (a larger ``batch_size`` argument is capped), so the peak of a long batch is
released instead of kept by the arena.
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from contextlib import contextmanager
from functools import lru_cache
from typing import Any, Sequence

import numpy as np

BACKEND_ENV = "GRAPHMASAL_MODEL_BACKEND"
BACKENDS = ("torch", "onnx")
DEFAULT_BACKEND = "torch"
RENDER_ENV = "RENDER"  # set by Render in every service
RENDER_DEFAULT_BACKEND = "onnx"

DEFAULT_ENCODER = "all-MiniLM-L6-v2"
DEFAULT_CROSS_ENCODER = "cross-encoder/ms-marco-MiniLM-L-6-v2"
DEFAULT_CROSS_ENCODER_MAX_LENGTH = 512
DEFAULT_BATCH_SIZE = 8
ONNX_FILE = "onnx/model.onnx"


def default_backend() -> str:
    """The backend used when ``GRAPHMASAL_MODEL_BACKEND`` is unset: ``onnx`` on Render, else ``torch``."""
    return RENDER_DEFAULT_BACKEND if (os.getenv(RENDER_ENV) or "").strip() else DEFAULT_BACKEND


def get_model_backend() -> str:
    """The active backend (env ``GRAPHMASAL_MODEL_BACKEND``; unset or blank: ``default_backend()``)."""
    raw = os.getenv(BACKEND_ENV)
    backend = default_backend() if raw is None or not raw.strip() else raw.strip().lower()
    if backend not in BACKENDS:
        raise ValueError(f"{BACKEND_ENV}={raw!r} is not one of {BACKENDS}")
    return backend


def process_rss_mb(status_path: str = "/proc/self/status") -> float | None:
    """Resident memory of this process in MB (Linux ``VmRSS``), or None where ``/proc`` is absent."""
    try:
        with open(status_path, encoding="ascii") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0  # kB
    except (OSError, ValueError, IndexError):
        return None
    return None


def _fmt_mb(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f} MB"


@contextmanager
def log_model_load(kind: str, model_name: str, backend: str):
    """Print one ``[models]`` line around a model load: backend, seconds, resident memory before/after."""
    before, t0 = process_rss_mb(), time.perf_counter()
    yield
    after = process_rss_mb()
    print(f"[models] loaded {kind} {model_name} backend={backend} in {time.perf_counter() - t0:.1f}s "
          f"rss {_fmt_mb(before)} -> {_fmt_mb(after)}", flush=True)


def hub_repo_id(model_name: str) -> str:
    """sentence-transformers resolves a bare model name to the ``sentence-transformers`` org."""
    return model_name if "/" in model_name else f"sentence-transformers/{model_name}"


def _download(repo_id: str, filename: str) -> str:
    from huggingface_hub import hf_hub_download

    return hf_hub_download(repo_id, filename)


def _read_json(repo_id: str, filename: str) -> dict[str, Any]:
    with open(_download(repo_id, filename), encoding="utf-8") as fh:
        return json.load(fh)


def _session(model_path: str):
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.intra_op_num_threads = 1
    so.inter_op_num_threads = 1
    so.enable_cpu_mem_arena = False
    so.enable_mem_pattern = False
    return ort.InferenceSession(model_path, so, providers=["CPUExecutionProvider"])


def _tokenizer(repo_id: str, max_length: int, pad_id: int):
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(_download(repo_id, "tokenizer.json"))
    tok.enable_truncation(max_length=max_length)
    tok.enable_padding(pad_id=pad_id, pad_token=tok.id_to_token(pad_id) or "[PAD]")
    return tok


def _feed(input_names: set[str], encodings) -> tuple[dict[str, np.ndarray], np.ndarray]:
    ids = np.asarray([e.ids for e in encodings], dtype=np.int64)
    mask = np.asarray([e.attention_mask for e in encodings], dtype=np.int64)
    feed = {"input_ids": ids, "attention_mask": mask}
    if "token_type_ids" in input_names:
        feed["token_type_ids"] = np.asarray([e.type_ids for e in encodings], dtype=np.int64)
    return feed, mask


def mean_pool(hidden: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Mean of the token vectors where ``mask`` is 1 (sentence-transformers ``Pooling``, mean mode)."""
    m = mask[..., None].astype(np.float32)
    return (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)


def l2_normalize(x: np.ndarray) -> np.ndarray:
    """Row-wise L2 normalisation (sentence-transformers ``Normalize``)."""
    return x / np.clip(np.linalg.norm(x, axis=1, keepdims=True), 1e-12, None)


class OnnxSentenceEncoder:
    """ONNX bi-encoder with the ``SentenceTransformer.encode`` call shape the app uses.

    ``session`` / ``tokenizer`` let tests inject fakes; otherwise both come from the Hub (HF cache).
    """

    def __init__(self, model_name: str = DEFAULT_ENCODER, *, batch_size: int = DEFAULT_BATCH_SIZE,
                 session: Any = None, tokenizer: Any = None, normalize: bool | None = None,
                 max_seq_length: int | None = None):
        self.model_name = model_name
        self.repo_id = hub_repo_id(model_name)
        self.batch_size = batch_size
        if session is None or tokenizer is None or normalize is None:
            modules = _read_json(self.repo_id, "modules.json")
            types = [m.get("type", "") for m in modules]
            if not any(t.endswith("Pooling") for t in types):
                raise ValueError(f"{self.repo_id}: modules.json has no Pooling module")
            pooling_dir = next(m.get("path", "") for m in modules if m.get("type", "").endswith("Pooling"))
            pooling = _read_json(self.repo_id, f"{pooling_dir}/config.json" if pooling_dir else "config.json")
            if not pooling.get("pooling_mode_mean_tokens"):
                raise ValueError(f"{self.repo_id}: only mean pooling is supported, got {pooling}")
            normalize = any(t.endswith("Normalize") for t in types) if normalize is None else normalize
            max_seq_length = max_seq_length or _read_json(self.repo_id, "sentence_bert_config.json")["max_seq_length"]
            pad_id = _read_json(self.repo_id, "config.json").get("pad_token_id", 0)
            tokenizer = tokenizer or _tokenizer(self.repo_id, max_seq_length, pad_id)
            session = session or _session(_download(self.repo_id, ONNX_FILE))
        self.normalize = bool(normalize)
        self.max_seq_length = max_seq_length
        self.tokenizer = tokenizer
        self.session = session
        self._inputs = {i.name for i in session.get_inputs()}
        self._lock = threading.Lock()  # fast tokenizers are not thread-safe

    def encode(self, sentences: str | Sequence[str], batch_size: int | None = None,
               normalize_embeddings: bool = False, **_ignored: Any) -> np.ndarray:
        single = isinstance(sentences, str)
        texts = [sentences] if single else list(sentences)
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        bs = min(batch_size or self.batch_size, self.batch_size)  # cap: memory bound
        out = []
        with self._lock:
            for i in range(0, len(texts), bs):
                feed, mask = _feed(self._inputs, self.tokenizer.encode_batch(texts[i:i + bs]))
                hidden = self.session.run(None, feed)[0]
                out.append(mean_pool(hidden, mask))
        emb = np.concatenate(out).astype(np.float32)
        if self.normalize or normalize_embeddings:
            emb = l2_normalize(emb)
        return emb[0] if single else emb


class OnnxCrossEncoder:
    """ONNX cross-encoder with the ``CrossEncoder.predict`` call shape the app uses (raw logits)."""

    returns_raw_logits = True

    def __init__(self, model_name: str = DEFAULT_CROSS_ENCODER, *, max_length: int = DEFAULT_CROSS_ENCODER_MAX_LENGTH,
                 batch_size: int = DEFAULT_BATCH_SIZE, session: Any = None, tokenizer: Any = None):
        self.model_name = model_name
        self.max_length = max_length
        self.batch_size = batch_size
        if session is None or tokenizer is None:
            config = _read_json(model_name, "config.json")
            num_labels = len(config.get("id2label") or {}) or config.get("num_labels", 1)
            if num_labels != 1:
                raise ValueError(f"{model_name}: only one-label cross-encoders are supported, got {num_labels}")
            tokenizer = tokenizer or _tokenizer(model_name, max_length, config.get("pad_token_id", 0))
            session = session or _session(_download(model_name, ONNX_FILE))
        self.tokenizer = tokenizer
        self.session = session
        self._inputs = {i.name for i in session.get_inputs()}
        self._lock = threading.Lock()

    def predict(self, sentences: Sequence[tuple[str, str]], batch_size: int | None = None,
                activation_fn: Any = None, **_ignored: Any) -> np.ndarray:
        if activation_fn is not None:
            raise ValueError("OnnxCrossEncoder returns raw logits; apply any activation in the caller")
        pairs = [tuple(p) for p in sentences]
        if not pairs:
            return np.zeros((0,), dtype=np.float32)
        bs = min(batch_size or self.batch_size, self.batch_size)  # cap: memory bound
        out = []
        with self._lock:
            for i in range(0, len(pairs), bs):
                feed, _ = _feed(self._inputs, self.tokenizer.encode_batch(pairs[i:i + bs]))
                out.append(np.asarray(self.session.run(None, feed)[0])[:, 0])
        return np.concatenate(out).astype(np.float32)


@lru_cache(maxsize=2)
def get_onnx_sentence_encoder(model_name: str = DEFAULT_ENCODER) -> OnnxSentenceEncoder:
    """One shared copy per model (router, retrieval and ingestion all use it)."""
    with log_model_load("sentence-encoder", model_name, "onnx"):
        return OnnxSentenceEncoder(model_name)


@lru_cache(maxsize=2)
def get_onnx_cross_encoder(model_name: str = DEFAULT_CROSS_ENCODER,
                           max_length: int = DEFAULT_CROSS_ENCODER_MAX_LENGTH) -> OnnxCrossEncoder:
    """One shared copy per (model, max_length) (Adaptive CH-RAG scorer and the reranker)."""
    with log_model_load("cross-encoder", model_name, "onnx"):
        return OnnxCrossEncoder(model_name, max_length=max_length)


def prefetch() -> None:
    """Download and load both default models once (Render build step), so runtime needs no Hub call."""
    enc = OnnxSentenceEncoder(DEFAULT_ENCODER)
    vec = enc.encode("warm up")
    ce = OnnxCrossEncoder(DEFAULT_CROSS_ENCODER)
    logit = ce.predict([("warm up", "warm up")])
    print(f"prefetched {enc.repo_id} (dim={vec.shape[0]}, normalize={enc.normalize}, "
          f"max_seq_length={enc.max_seq_length}) and {ce.model_name} (logit={float(logit[0]):.4f})")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--prefetch", action="store_true", help="download and load both default models")
    args = parser.parse_args(argv)
    if args.prefetch:
        prefetch()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
