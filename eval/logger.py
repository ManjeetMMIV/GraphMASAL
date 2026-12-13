"""
Structured eval artifacts plus token and cost tracking (CLAUDE.md rule 2).

``RunLogger`` writes ``eval/artifacts/<run_id>/``:

- ``config.json``: run config, argv, git SHA/dirty flag, Python and package versions,
  dataset path and SHA-256, pricing source.
- ``samples.jsonl``: one JSON object per sample, flushed per line (crash-safe):
  ``sample_id, input, expected, output, retrieved_ids, scores, latency_ms,
  tokens{input,output,total}, cost_usd, llm_calls, cache_hits, error, ts`` plus any extra fields.
- ``summary.json``: counts, errors, latency stats, tokens and cost per model, cache
  hit rate, and the metrics dict the caller computed from the real outputs.

``track_usage()`` registers a LangChain callback through a ContextVar configure hook
(the mechanism behind ``get_openai_callback``), so it also sees LLM calls that the
frozen v1 agents make internally without passing callbacks. A call answered by
``eval.cache.LangChainDiskCache`` is counted as a cache hit at $0. Its tokens are
still reported (as ``cached_tokens``, split into ``hit_input_tokens``/``hit_output_tokens``)
but never billed. ``equivalent_cost_usd`` prices every call, cache hits included, at the
tokens the original response reported: use it to compare configurations whose prompts may
be served from a cache that another configuration filled. ``cost_usd`` stays the billed cost.
"""
from __future__ import annotations

import hashlib
import json
import math
import platform
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from langchain_core.tracers.context import register_configure_hook

from eval.cache import CACHE_HIT_FLAG
from eval.config import ARTIFACTS_DIR, PRICING_AS_OF, PRICING_SOURCE, RunConfig, estimate_cost_usd, price_for

TRACKED_PACKAGES = (
    "langchain-core", "langchain-openai", "langgraph", "openai", "ragas",
    "neo4j", "sentence-transformers", "torch", "networkx", "rank-bm25",
)


# --------------------------------------------------------------------------- #
# Token / cost tracking
# --------------------------------------------------------------------------- #

def _empty_model_stats() -> dict[str, Any]:
    return {"calls": 0, "cache_hits": 0, "input_tokens": 0, "output_tokens": 0,
            "cached_input_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0, "priced": True,
            "hit_input_tokens": 0, "hit_output_tokens": 0, "equivalent_cost_usd": 0.0}


class UsageTracker(BaseCallbackHandler):
    """Accumulates per-model LLM calls, tokens and cost. Thread-safe."""

    raise_error = False
    run_inline = True

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.by_model: dict[str, dict[str, Any]] = {}

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        llm_output = response.llm_output or {}
        for generations in response.generations:  # one list per prompt
            if not generations:
                continue
            gen = generations[0]  # usage is per call; n>1 generations share it
            message = getattr(gen, "message", None)
            meta = dict(getattr(message, "response_metadata", None) or {})
            info = dict(gen.generation_info or {})
            hit = bool(meta.get(CACHE_HIT_FLAG) or info.get(CACHE_HIT_FLAG))
            model = meta.get("model_name") or llm_output.get("model_name") or "unknown"

            usage = getattr(message, "usage_metadata", None) or {}
            if usage:
                in_tok = int(usage.get("input_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or 0)
                cached_in = int((usage.get("input_token_details") or {}).get("cache_read") or 0)
            else:
                tu = llm_output.get("token_usage") or {}
                in_tok = int(tu.get("prompt_tokens") or 0)
                out_tok = int(tu.get("completion_tokens") or 0)
                cached_in = int((tu.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            self._record(model, in_tok, out_tok, cached_in, hit)

    def _record(self, model: str, in_tok: int, out_tok: int, cached_in: int, hit: bool) -> None:
        with self._lock:
            s = self.by_model.setdefault(model, _empty_model_stats())
            s["calls"] += 1
            cost = estimate_cost_usd(model, in_tok, out_tok, cached_in)
            if cost is not None:
                s["equivalent_cost_usd"] += cost
            if hit:
                s["cache_hits"] += 1
                s["cached_tokens"] += in_tok + out_tok
                s["hit_input_tokens"] += in_tok
                s["hit_output_tokens"] += out_tok
                return
            s["input_tokens"] += in_tok
            s["output_tokens"] += out_tok
            s["cached_input_tokens"] += cached_in
            if cost is None:
                s["priced"] = False
            else:
                s["cost_usd"] += cost

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return deepcopy(self.by_model)

    def totals(self, snapshot: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
        return usage_totals(self.snapshot() if snapshot is None else snapshot)


def usage_totals(by_model: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Collapse per-model stats. ``cost_usd`` is None if any billed model has no verified price;
    ``equivalent_cost_usd`` is None if any called model (cache hits included) has none."""
    t = {"llm_calls": 0, "cache_hits": 0, "input_tokens": 0, "output_tokens": 0, "cached_tokens": 0,
         "hit_input_tokens": 0, "hit_output_tokens": 0}
    cost: float | None = 0.0
    equivalent: float = 0.0
    unpriced = []
    equivalent_unpriced = False
    for model, s in by_model.items():
        t["llm_calls"] += s["calls"]
        t["cache_hits"] += s["cache_hits"]
        t["input_tokens"] += s["input_tokens"]
        t["output_tokens"] += s["output_tokens"]
        t["cached_tokens"] += s["cached_tokens"]
        t["hit_input_tokens"] += s.get("hit_input_tokens", 0)
        t["hit_output_tokens"] += s.get("hit_output_tokens", 0)
        billed_calls = s["calls"] - s["cache_hits"]
        if billed_calls and (not s["priced"] or price_for(model) is None):
            unpriced.append(model)
        elif cost is not None:
            cost += s["cost_usd"]
        if s["calls"] and price_for(model) is None:
            equivalent_unpriced = True
        else:
            equivalent += s.get("equivalent_cost_usd", 0.0)
    t["total_tokens"] = t["input_tokens"] + t["output_tokens"]
    t["cost_usd"] = None if unpriced else round(cost, 8)
    t["equivalent_cost_usd"] = None if equivalent_unpriced else round(equivalent, 8)
    t["unpriced_models"] = sorted(unpriced)
    return t


def _diff(after: dict[str, dict[str, Any]], before: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out = {}
    for model, a in after.items():
        b = before.get(model, _empty_model_stats())
        d = {k: a[k] - b[k] for k in a if isinstance(a[k], (int, float)) and not isinstance(a[k], bool)}
        d["priced"] = a["priced"]
        if d["calls"]:
            out[model] = d
    return out


_active_tracker: ContextVar[UsageTracker | None] = ContextVar("graphmasal_eval_usage_tracker", default=None)
register_configure_hook(_active_tracker, True)


@contextmanager
def track_usage(tracker: UsageTracker | None = None) -> Iterator[UsageTracker]:
    """Attach ``tracker`` to every LangChain LLM call made inside the block."""
    tracker = tracker or UsageTracker()
    token = _active_tracker.set(tracker)
    try:
        yield tracker
    finally:
        _active_tracker.reset(token)


# --------------------------------------------------------------------------- #
# Artifacts
# --------------------------------------------------------------------------- #

def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _package_versions() -> dict[str, str | None]:
    from importlib.metadata import PackageNotFoundError, version

    out = {}
    for pkg in TRACKED_PACKAGES:
        try:
            out[pkg] = version(pkg)
        except PackageNotFoundError:
            out[pkg] = None
    return out


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    lo, hi = math.floor(k), math.ceil(k)
    if lo == hi:
        return s[int(k)]
    return s[lo] * (hi - k) + s[hi] * (k - lo)


class RunLogger:
    """Writes one run's artifacts. Refuses to overwrite an existing run directory."""

    def __init__(self, run_config: RunConfig, *, root: str | Path = ARTIFACTS_DIR,
                 dataset_path: str | Path | None = None, extra_config: dict[str, Any] | None = None):
        if not run_config.run_id:
            raise ValueError("run_config.run_id is empty")
        self.run_config = run_config
        self.dir = Path(root) / run_config.run_id
        self.dir.mkdir(parents=True, exist_ok=False)
        self.samples_path = self.dir / "samples.jsonl"
        self.tracker = UsageTracker()
        self._latencies: list[float] = []
        self._n = 0
        self._errors = 0
        self._t0 = time.perf_counter()
        self._fh = open(self.samples_path, "a", encoding="utf-8")

        config = {
            "run": run_config.to_dict(),
            "argv": sys.argv,
            "python": sys.version,
            "platform": platform.platform(),
            "packages": _package_versions(),
            "pricing": {"source": PRICING_SOURCE, "as_of": PRICING_AS_OF},
            "dataset": None,
            **(extra_config or {}),
        }
        if dataset_path is not None:
            config["dataset"] = {"path": str(dataset_path), "sha256": file_sha256(dataset_path)}
        self._write_json("config.json", config)

    # -- writing --------------------------------------------------------- #
    def _write_json(self, name: str, obj: Any) -> Path:
        path = self.dir / name
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, ensure_ascii=False, default=str)
            fh.write("\n")
        return path

    def log_sample(self, record: dict[str, Any]) -> dict[str, Any]:
        """Append one sample record (missing standard fields are filled with null/empty values)."""
        if "sample_id" not in record:
            raise ValueError("sample record needs a sample_id")
        full = {
            "sample_id": None, "input": None, "expected": None, "output": None,
            "retrieved_ids": [], "scores": {}, "latency_ms": None,
            "tokens": {"input": 0, "output": 0, "total": 0}, "cost_usd": 0.0,
            "llm_calls": 0, "cache_hits": 0, "error": None,
            **record,
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        }
        self._fh.write(json.dumps(full, ensure_ascii=False, default=str) + "\n")
        self._fh.flush()
        self._n += 1
        if full["error"]:
            self._errors += 1
        if isinstance(full["latency_ms"], (int, float)):
            self._latencies.append(float(full["latency_ms"]))
        return full

    @contextmanager
    def sample(self, sample_id: Any, *, reraise: bool = False, **fields: Any) -> Iterator[dict[str, Any]]:
        """Time a sample, attribute its LLM usage, and write it on exit.

        Put ``output``, ``retrieved_ids``, ``scores`` etc. into the yielded dict. An
        exception is recorded as ``error`` and swallowed unless ``reraise=True``.
        """
        rec: dict[str, Any] = {"sample_id": sample_id, **fields}
        before = self.tracker.snapshot()
        t0 = time.perf_counter()
        error: BaseException | None = None
        with track_usage(self.tracker):
            try:
                yield rec
            except Exception as exc:  # noqa: BLE001 - recorded, optionally re-raised
                error = exc
        rec["latency_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        usage = usage_totals(_diff(self.tracker.snapshot(), before))
        rec["tokens"] = {"input": usage["input_tokens"], "output": usage["output_tokens"], "total": usage["total_tokens"]}
        rec["cost_usd"] = usage["cost_usd"]
        rec["equivalent_cost_usd"] = usage["equivalent_cost_usd"]
        rec["llm_calls"] = usage["llm_calls"]
        rec["cache_hits"] = usage["cache_hits"]
        if error is not None:
            rec["error"] = f"{type(error).__name__}: {error}"
        self.log_sample(rec)
        if error is not None and reraise:
            raise error

    # -- summary --------------------------------------------------------- #
    def finalize(self, metrics: dict[str, Any] | None = None, *, cache_stats: dict[str, Any] | None = None,
                 notes: str | None = None, quiet: bool = False) -> dict[str, Any]:
        self._fh.close()
        by_model = self.tracker.snapshot()
        totals = usage_totals(by_model)
        lat = self._latencies
        summary = {
            "run_id": self.run_config.run_id,
            "name": self.run_config.name,
            "smoke_test": self.run_config.smoke_test,
            "seed": self.run_config.seed,
            "n_samples": self._n,
            "n_errors": self._errors,
            "wall_time_s": round(time.perf_counter() - self._t0, 3),
            "latency_ms": {
                "mean": round(sum(lat) / len(lat), 3) if lat else None,
                "p50": percentile(lat, 50),
                "p95": percentile(lat, 95),
                "max": max(lat) if lat else None,
            },
            "usage": totals,
            "usage_by_model": by_model,
            "llm_cache": cache_stats,
            "llm_cache_hit_rate": (totals["cache_hits"] / totals["llm_calls"]) if totals["llm_calls"] else None,
            "metrics": metrics or {},
            "notes": notes,
        }
        self._write_json("summary.json", summary)
        if not quiet:
            print(format_usage_table(summary))
        return summary


def format_usage_table(summary: dict[str, Any]) -> str:
    u = summary["usage"]
    cost = "n/a (unpriced: " + ", ".join(u["unpriced_models"]) + ")" if u["cost_usd"] is None else f"${u['cost_usd']:.6f}"
    lines = [
        f"Run {summary['run_id']}  samples={summary['n_samples']}  errors={summary['n_errors']}",
        f"  {'model':<28}{'calls':>7}{'hits':>7}{'in_tok':>10}{'out_tok':>10}{'cost_usd':>12}",
    ]
    for model, s in sorted(summary["usage_by_model"].items()):
        c = f"{s['cost_usd']:.6f}" if s["priced"] and price_for(model) else "n/a"
        lines.append(f"  {model:<28}{s['calls']:>7}{s['cache_hits']:>7}{s['input_tokens']:>10}{s['output_tokens']:>10}{c:>12}")
    lines.append(f"  total: calls={u['llm_calls']} cache_hits={u['cache_hits']} "
                 f"billed_tokens={u['total_tokens']} cost={cost}")
    return "\n".join(lines)
