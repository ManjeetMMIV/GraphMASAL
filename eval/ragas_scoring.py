"""
Per-sample RAGAS scoring with a disk cache and separate judge-cost accounting.

Metrics (ragas 0.4.x legacy metrics, scored one sample at a time via ``single_turn_score``):
faithfulness, answer_relevancy, context_precision (with reference) and context_recall.

- Judge: ``ChatOpenAI(judge_model, temperature=0)`` wrapped in ``LangchainLLMWrapper``. Judge
  calls therefore go through LangChain, so the global LLM disk cache and the usage callbacks
  both see them.
- Embeddings (answer_relevancy): local ``all-MiniLM-L6-v2``, the same model the existing RAGAS
  ablation used.
- Each (metric, sample) result is cached in ``eval/cache/ragas``. The key holds only the fields
  that metric reads, so e.g. two arms that retrieved identical contexts share context-metric
  cache entries.
- Judge token usage goes to its own ``UsageTracker``, so it is never mixed into pipeline cost.
- NaN (e.g. faithfulness of an answer with no extractable statements) is recorded as ``None``
  with a note. Errors are recorded and not cached.
"""
from __future__ import annotations

import math
import warnings
from typing import Any, Iterable

from langchain_core.embeddings import Embeddings

from eval.cache import ragas_cache, ragas_sample_key
from eval.config import EMBEDDING_MODEL
from eval.logger import UsageTracker, track_usage

METRICS = ("faithfulness", "answer_relevancy", "context_precision", "context_recall")
ANSWER_METRICS = ("faithfulness", "answer_relevancy")
CONTEXT_METRICS = ("context_precision", "context_recall")

# Fields each metric reads (ragas required_columns, single turn) -> cache-key fields
_FIELDS = {
    "faithfulness": ("question", "answer", "contexts"),
    "answer_relevancy": ("question", "answer"),
    "context_precision": ("question", "contexts", "ground_truth"),
    "context_recall": ("question", "contexts", "ground_truth"),
}


def key_sample(metric: str, sample: dict[str, Any]) -> dict[str, Any]:
    """The sample restricted to the fields ``metric`` reads (others set to None/[])."""
    keep = _FIELDS[metric]
    return {
        "question": sample.get("question") if "question" in keep else None,
        "answer": sample.get("answer") if "answer" in keep else None,
        "contexts": list(sample.get("contexts") or []) if "contexts" in keep else [],
        "ground_truth": sample.get("ground_truth") if "ground_truth" in keep else None,
    }


def add_usage(total: dict[str, Any] | None, part: dict[str, Any]) -> dict[str, Any]:
    """Sum two ``usage_totals`` dicts; any None cost makes the sum None."""
    if total is None:
        return dict(part)
    out = dict(total)
    for k in ("llm_calls", "cache_hits", "input_tokens", "output_tokens", "cached_tokens", "total_tokens",
              "hit_input_tokens", "hit_output_tokens"):
        out[k] = out.get(k, 0) + part.get(k, 0)
    for k in ("cost_usd", "equivalent_cost_usd"):
        a, b = out.get(k), part.get(k)
        out[k] = None if a is None or b is None else round(a + b, 8)
    out["unpriced_models"] = sorted(set(out.get("unpriced_models", [])) | set(part.get("unpriced_models", [])))
    return out


class MiniLMEmbeddings(Embeddings):
    """LangChain ``Embeddings`` over the app's cached sentence-transformers MiniLM."""

    def __init__(self, model_name: str = EMBEDDING_MODEL):
        from src.retrieval.search import _get_sentence_transformer

        self.model_name = model_name
        self._model = _get_sentence_transformer(model_name)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._model.encode(list(texts))]

    def embed_query(self, text: str) -> list[float]:
        return self._model.encode(text).tolist()


class RagasScorer:
    def __init__(self, *, judge_model: str, embedding_model: str = EMBEDDING_MODEL, cache_enabled: bool = True):
        from langchain_openai import ChatOpenAI
        import ragas.metrics as M
        from ragas.embeddings import LangchainEmbeddingsWrapper
        from ragas.llms import LangchainLLMWrapper
        from ragas.run_config import RunConfig

        self.judge_model = judge_model
        self.embedding_model = embedding_model
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            llm = LangchainLLMWrapper(ChatOpenAI(model=judge_model, temperature=0))
            emb = LangchainEmbeddingsWrapper(MiniLMEmbeddings(embedding_model))
        self.metrics = {
            "faithfulness": type(M.faithfulness)(llm=llm),
            "answer_relevancy": type(M.answer_relevancy)(llm=llm, embeddings=emb),
            "context_precision": type(M.context_precision)(llm=llm),
            "context_recall": type(M.context_recall)(llm=llm),
        }
        rc = RunConfig()
        for m in self.metrics.values():
            m.init(rc)
        self.cache = ragas_cache(enabled=cache_enabled)
        self.usage: dict[str, Any] | None = None

    def _compute(self, metric: str, sample: dict[str, Any]) -> dict[str, Any]:
        from ragas import SingleTurnSample

        s = SingleTurnSample(
            user_input=sample["question"],
            response=sample.get("answer"),
            retrieved_contexts=list(sample.get("contexts") or []),
            reference=sample.get("ground_truth"),
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            value = self.metrics[metric].single_turn_score(s)
        value = float(value)
        if math.isnan(value):
            return {"score": None, "note": "nan (ragas returned NaN)"}
        return {"score": value}

    def score(self, sample: dict[str, Any], metrics: Iterable[str] = METRICS) -> dict[str, Any]:
        """Score one sample. Returns ``{"scores", "notes", "errors", "cache_hits", "judge_usage"}``."""
        out: dict[str, Any] = {"scores": {}, "notes": {}, "errors": {}, "cache_hits": 0}
        tracker = UsageTracker()
        with track_usage(tracker):
            for name in metrics:
                payload = ragas_sample_key(name, key_sample(name, sample), judge_model=self.judge_model,
                                           embedding_model=self.embedding_model)
                try:
                    value, hit = self.cache.get_or_compute(payload, lambda n=name: self._compute(n, sample))
                except Exception as exc:  # noqa: BLE001 - recorded per metric, not cached
                    out["errors"][name] = f"{type(exc).__name__}: {exc}"
                    out["scores"][name] = None
                    continue
                out["scores"][name] = value["score"]
                if value.get("note"):
                    out["notes"][name] = value["note"]
                out["cache_hits"] += int(hit)
        out["judge_usage"] = tracker.totals()
        self.usage = add_usage(self.usage, out["judge_usage"])
        return out
