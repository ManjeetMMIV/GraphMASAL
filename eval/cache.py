"""
Disk-backed SHA-256 JSON caches for LLM and RAGAS calls (CLAUDE.md rule 5).

Two layers:

1. ``LangChainDiskCache``: a LangChain ``BaseCache`` installed globally with
   ``enable_llm_disk_cache()``. langchain-core checks the global cache inside
   ``BaseChatModel._generate_with_cache``, so **every** ChatOpenAI call is served from
   disk on rerun. That includes calls made deep inside the frozen v1 agents and
   RAGAS's LangChain-wrapped judge, with no change to their code. The key is
   SHA-256(prompt, llm_string). ``llm_string`` covers model, temperature and bound
   tools, but not the API key (secrets serialise as references).
   Cache hits are marked ``response_metadata["eval_cache_hit"] = True``.

2. ``JSONDiskCache``: a generic content-addressed store, e.g. for per-sample RAGAS
   metric scores keyed by ``ragas_sample_key(...)``.

Layout: ``eval/cache/<namespace>/<key[:2]>/<key>.json``. Writes are atomic
(temp file + ``os.replace``).
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from langchain_core.caches import RETURN_VAL_TYPE, BaseCache

from eval.config import CACHE_DIR

CACHE_HIT_FLAG = "eval_cache_hit"


def canonical_json(payload: Any) -> str:
    """Deterministic JSON: sorted keys, compact separators, UTF-8 kept as-is."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def stable_hash(payload: Any) -> str:
    """SHA-256 hex digest of ``canonical_json(payload)``."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=1, default=str)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class JSONDiskCache:
    """Content-addressed JSON store with hit/miss statistics."""

    def __init__(self, namespace: str, root: str | Path = CACHE_DIR, enabled: bool = True):
        self.namespace = namespace
        self.root = Path(root) / namespace
        self.enabled = enabled
        self.hits = 0
        self.misses = 0
        self.writes = 0
        self._lock = threading.Lock()

    def path_for(self, key: str) -> Path:
        return self.root / key[:2] / f"{key}.json"

    def get(self, key: str) -> Any | None:
        """Return the cached value or ``None``. Counts a hit or a miss."""
        if not self.enabled:
            with self._lock:
                self.misses += 1
            return None
        path = self.path_for(key)
        try:
            with open(path, encoding="utf-8") as fh:
                record = json.load(fh)
        except (FileNotFoundError, json.JSONDecodeError):
            with self._lock:
                self.misses += 1
            return None
        with self._lock:
            self.hits += 1
        return record["value"]

    def set(self, key: str, value: Any, *, request: Any = None) -> None:
        if not self.enabled:
            return
        record = {
            "key": key,
            "namespace": self.namespace,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "request": request,
            "value": value,
        }
        _atomic_write_json(self.path_for(key), record)
        with self._lock:
            self.writes += 1

    def get_or_compute(self, payload: Any, fn: Callable[[], Any]) -> tuple[Any, bool]:
        """Return ``(value, was_hit)``; ``fn`` runs only on a miss and its JSON result is stored."""
        key = stable_hash(payload)
        cached = self.get(key)
        if cached is not None:
            return cached, True
        value = fn()
        self.set(key, value, request=payload)
        return value, False

    def clear(self) -> None:
        if self.root.exists():
            for path in self.root.rglob("*.json"):
                path.unlink()

    @property
    def stats(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses, "writes": self.writes}


class LangChainDiskCache(BaseCache):
    """LangChain global LLM cache backed by ``JSONDiskCache`` (namespace ``llm``)."""

    def __init__(self, root: str | Path = CACHE_DIR, enabled: bool = True, namespace: str = "llm"):
        self.store = JSONDiskCache(namespace, root=root, enabled=enabled)

    @staticmethod
    def key(prompt: str, llm_string: str) -> str:
        return stable_hash({"prompt": prompt, "llm_string": llm_string})

    def lookup(self, prompt: str, llm_string: str) -> RETURN_VAL_TYPE | None:
        from langchain_core.load import loads

        value = self.store.get(self.key(prompt, llm_string))
        if value is None:
            return None
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # langchain_core.load.loads is marked beta
            generations = loads(value["generations"])
        for gen in generations:
            message = getattr(gen, "message", None)
            if message is not None:
                message.response_metadata = {**(message.response_metadata or {}), CACHE_HIT_FLAG: True}
            else:
                gen.generation_info = {**(gen.generation_info or {}), CACHE_HIT_FLAG: True}
        return generations

    def update(self, prompt: str, llm_string: str, return_val: RETURN_VAL_TYPE) -> None:
        from langchain_core.load import dumps

        self.store.set(
            self.key(prompt, llm_string),
            {"generations": dumps(list(return_val))},
            request={"llm_string": llm_string, "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()},
        )

    def clear(self, **kwargs: Any) -> None:
        self.store.clear()

    @property
    def stats(self) -> dict[str, int]:
        return self.store.stats


def enable_llm_disk_cache(root: str | Path = CACHE_DIR, enabled: bool = True) -> LangChainDiskCache:
    """Install the disk cache as LangChain's global LLM cache and return it.

    With ``enabled=False`` the cache still installs but never reads or writes
    (every call goes to the API), so ``--no-cache`` runs report the same stats shape.
    """
    from langchain_core.globals import set_llm_cache

    cache = LangChainDiskCache(root=root, enabled=enabled)
    set_llm_cache(cache)
    return cache


def disable_llm_disk_cache() -> None:
    from langchain_core.globals import set_llm_cache

    set_llm_cache(None)


def ragas_sample_key(metric: str, sample: dict[str, Any], *, judge_model: str, embedding_model: str,
                     ragas_version: str | None = None) -> dict[str, Any]:
    """Payload to hash for one RAGAS metric on one sample. Pass it to ``JSONDiskCache.get_or_compute``."""
    if ragas_version is None:
        try:
            from importlib.metadata import version

            ragas_version = version("ragas")
        except Exception:
            ragas_version = "unknown"
    return {
        "kind": "ragas_metric",
        "metric": metric,
        "ragas_version": ragas_version,
        "judge_model": judge_model,
        "embedding_model": embedding_model,
        "sample": {
            "question": sample.get("question"),
            "answer": sample.get("answer"),
            "contexts": list(sample.get("contexts") or []),
            "ground_truth": sample.get("ground_truth"),
        },
    }


def ragas_cache(root: str | Path = CACHE_DIR, enabled: bool = True) -> JSONDiskCache:
    return JSONDiskCache("ragas", root=root, enabled=enabled)


def messages_digest(messages: Sequence[Any]) -> str:
    """Short SHA-256 of a message list (handy for logging which prompt produced an output)."""
    norm = [{"type": getattr(m, "type", type(m).__name__), "content": getattr(m, "content", m)} for m in messages]
    return stable_hash(norm)[:16]
