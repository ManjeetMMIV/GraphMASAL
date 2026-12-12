"""
Evaluation configuration: deterministic seeds, model names, paths, pricing and run metadata.

Model names are resolved at call time with the same precedence as ``src/agents/llm.py``
(``GRAPHMASAL_OPENAI_MODEL`` > ``OPENAI_CHAT_MODEL`` > ``gpt-4o-mini``), so a baseline run
uses exactly the model the app would use.

Pricing is never guessed: a model missing from ``PRICING_USD_PER_1M`` gives ``cost_usd=None``.
"""
from __future__ import annotations

import argparse
import os
import random
import subprocess
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
REPO_ROOT = Path(__file__).resolve().parents[1]
EVAL_DIR = REPO_ROOT / "eval"
ARTIFACTS_DIR = EVAL_DIR / "artifacts"
CACHE_DIR = EVAL_DIR / "cache"
DATASETS_DIR = REPO_ROOT / "tests" / "data"

# --------------------------------------------------------------------------- #
# Determinism
# --------------------------------------------------------------------------- #
DEFAULT_SEED = 42
SMOKE_TEST_MAX_SAMPLES = 10

# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
DEFAULT_CHAT_MODEL = "gpt-4o-mini"          # same default as src/agents/llm.py
DEFAULT_JUDGE_MODEL = "gpt-4o-mini"         # RAGAS judge used by tests/eval_ragas_ablation.py
EMBEDDING_MODEL = "all-MiniLM-L6-v2"        # Neo4j vector indexes are 384-d MiniLM
EMBEDDING_DIM = 384
CROSS_ENCODER_MODEL = "cross-encoder/ms-marco-MiniLM-L-6-v2"


def chat_model_name() -> str:
    """The chat model v1 agents will use (resolved now, from the environment)."""
    return os.getenv("GRAPHMASAL_OPENAI_MODEL") or os.getenv("OPENAI_CHAT_MODEL") or DEFAULT_CHAT_MODEL


def judge_model_name() -> str:
    return os.getenv("EVAL_JUDGE_MODEL") or DEFAULT_JUDGE_MODEL


# --------------------------------------------------------------------------- #
# Pricing (USD per 1M tokens, OpenAI Standard tier)
# --------------------------------------------------------------------------- #
PRICING_SOURCE = "https://developers.openai.com/api/docs/pricing (Standard tier)"
PRICING_AS_OF = "2026-12-12"


@dataclass(frozen=True)
class ModelPrice:
    input: float
    cached_input: float
    output: float


# Only models whose prices were checked against PRICING_SOURCE on PRICING_AS_OF.
# gpt-3.5-turbo is no longer listed there, so it is intentionally absent (cost -> None).
PRICING_USD_PER_1M: dict[str, ModelPrice] = {
    "gpt-4o-mini": ModelPrice(input=0.15, cached_input=0.075, output=0.60),
    "gpt-4o": ModelPrice(input=2.50, cached_input=1.25, output=10.00),
}


def price_for(model: str | None) -> ModelPrice | None:
    """Look up a price; dated snapshots (e.g. ``gpt-4o-mini-2024-07-18``) map to their base model.

    The longest matching prefix wins, so ``gpt-4o-mini-*`` never matches ``gpt-4o``.
    """
    if not model:
        return None
    if model in PRICING_USD_PER_1M:
        return PRICING_USD_PER_1M[model]
    for base in sorted(PRICING_USD_PER_1M, key=len, reverse=True):
        suffix = model[len(base):]
        if model.startswith(base) and suffix.startswith("-") and suffix[1:2].isdigit():
            return PRICING_USD_PER_1M[base]
    return None


def estimate_cost_usd(model: str | None, input_tokens: int, output_tokens: int, cached_input_tokens: int = 0) -> float | None:
    """Cost of one call from real token counts; ``None`` when the model has no verified price."""
    price = price_for(model)
    if price is None:
        return None
    cached = max(0, min(cached_input_tokens, input_tokens))
    uncached = input_tokens - cached
    return (uncached * price.input + cached * price.cached_input + output_tokens * price.output) / 1_000_000


# --------------------------------------------------------------------------- #
# Seeding
# --------------------------------------------------------------------------- #
def set_global_seed(seed: int = DEFAULT_SEED) -> None:
    """Seed python ``random``, numpy and torch (when installed).

    ``PYTHONHASHSEED`` is exported for child processes only; it cannot change the
    running interpreter's hash seed.
    """
    os.environ["PYTHONHASHSEED"] = str(seed)
    random.seed(seed)
    try:
        import numpy as np

        np.random.seed(seed)
    except ImportError:
        pass
    try:
        import torch

        torch.manual_seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)
    except ImportError:
        pass


# --------------------------------------------------------------------------- #
# Run configuration
# --------------------------------------------------------------------------- #
def git_provenance() -> tuple[str | None, bool | None]:
    """(full commit SHA, working tree dirty?) or (None, None) without git."""
    try:
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO_ROOT, capture_output=True,
                             text=True, check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=REPO_ROOT, capture_output=True,
                                    text=True, check=True).stdout.strip())
        return sha, dirty
    except (OSError, subprocess.CalledProcessError):
        return None, None


def make_run_id(name: str, seed: int, *, now: datetime | None = None, git_sha: str | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    sha = (git_sha or "nogit")[:7]
    return f"{name}-{now.strftime('%Y%m%d-%H%M%S')}-{sha}-s{seed}"


@dataclass(frozen=True)
class RunConfig:
    name: str
    seed: int = DEFAULT_SEED
    smoke_test: bool = False
    max_samples: int | None = None
    use_cache: bool = True
    run_id: str = ""
    chat_model: str = DEFAULT_CHAT_MODEL
    judge_model: str = DEFAULT_JUDGE_MODEL
    embedding_model: str = EMBEDDING_MODEL
    git_sha: str | None = None
    git_dirty: bool | None = None
    created_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def sample_limit(self) -> int | None:
        """Effective cap on samples: smoke tests never exceed SMOKE_TEST_MAX_SAMPLES."""
        if self.smoke_test:
            return min(self.max_samples or SMOKE_TEST_MAX_SAMPLES, SMOKE_TEST_MAX_SAMPLES)
        return self.max_samples

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def add_common_args(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Flags every eval script must support (CLAUDE.md rule 3)."""
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"global seed (default {DEFAULT_SEED})")
    parser.add_argument("--smoke-test", action="store_true",
                        help=f"run at most {SMOKE_TEST_MAX_SAMPLES} samples")
    parser.add_argument("--max-samples", type=int, default=None, help="cap the number of samples")
    parser.add_argument("--run-id", default=None, help="override the generated run id")
    parser.add_argument("--no-cache", action="store_true", help="bypass the LLM/RAGAS disk cache")
    return parser


def make_run_config(name: str, args: argparse.Namespace | None = None, **extra: Any) -> RunConfig:
    seed = getattr(args, "seed", DEFAULT_SEED) if args is not None else DEFAULT_SEED
    sha, dirty = git_provenance()
    now = datetime.now(timezone.utc)
    run_id = (getattr(args, "run_id", None) if args is not None else None) or make_run_id(name, seed, now=now, git_sha=sha)
    return RunConfig(
        name=name,
        seed=seed,
        smoke_test=bool(getattr(args, "smoke_test", False)),
        max_samples=getattr(args, "max_samples", None),
        use_cache=not bool(getattr(args, "no_cache", False)),
        run_id=run_id,
        chat_model=chat_model_name(),
        judge_model=judge_model_name(),
        embedding_model=EMBEDDING_MODEL,
        git_sha=sha,
        git_dirty=dirty,
        created_at=now.isoformat(timespec="seconds"),
        extra=dict(extra),
    )
