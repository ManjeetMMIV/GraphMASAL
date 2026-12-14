"""Offline fakes shared by the Phase 4 tests (imported by test modules; not collected itself)."""
from __future__ import annotations

import ast
import math
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
from langchain_core.messages import AIMessage

REPO_ROOT = Path(__file__).resolve().parents[1]
SEEDER = REPO_ROOT / "scripts" / "seed_all_curricula.py"


@lru_cache(maxsize=1)
def live_curriculum_rows() -> tuple[dict[str, str], ...]:
    """The 40 concepts the live graph is seeded with, read from the seeder's source with ``ast``
    (importing the seeder would load PyMuPDF and reconfigure stdout)."""
    tree = ast.parse(SEEDER.read_text(encoding="utf-8"))
    rows = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = [k.value if isinstance(k, ast.Constant) else None for k in node.keys]
        if {"id", "name", "prerequisites"} <= set(keys):
            vals = {k: v.value for k, v in zip(keys, node.values)
                    if k in ("id", "name", "description") and isinstance(v, ast.Constant)}
            rows.append({"id": vals["id"], "name": vals["name"], "description": vals.get("description", "")})
    return tuple(sorted(rows, key=lambda r: r["id"]))


def live_catalog():
    from src.agents.concepts import ConceptCatalog

    return ConceptCatalog.from_rows(live_curriculum_rows())


class FakeLLM:
    """Chat-model stand-in: returns queued responses, records every call and its config."""

    def __init__(self, responses):
        self.responses = [AIMessage(content=r) if isinstance(r, str) else r for r in responses]
        self.calls: list[list] = []
        self.configs: list = []
        self.bound: list[str] = []
        self.bound_tools: list = []

    def bind_tools(self, tools):
        self.bound = [t.name for t in tools]
        self.bound_tools = list(tools)
        return self

    def invoke(self, messages, config=None, **kwargs):
        self.calls.append(list(messages))
        self.configs.append(config)
        if not self.responses:
            raise AssertionError("unexpected extra LLM call")
        return self.responses.pop(0)


def tool_call(name: str, i: int = 1, **args) -> dict:
    return {"name": name, "args": args, "id": f"call_{i}", "type": "tool_call"}


class RecordingTool:
    """Stands in for a mastery-evidence tool: records the arguments it is invoked with."""

    def __init__(self, name: str):
        self.name = name
        self.calls: list[dict] = []

    def invoke(self, args: dict) -> str:
        self.calls.append(dict(args))
        return f"Recorded. evidence for {args.get('concept_id')!r} (student {args.get('student_id')!r})"

    @property
    def concepts(self) -> list[str]:
        return [c["concept_id"] for c in self.calls]


def synthetic_artifact(*, p: float = 0.7, tau: float | None = 0.9, calibrated: bool = True) -> dict[str, Any]:
    """A valid Tier-1 artifact whose classifier always outputs ``p`` (zero weights, bias logit(p))."""
    from src.agents import router_v2 as r2

    n = r2.N_FEATURES
    return {
        "kind": r2.ARTIFACT_KIND, "schema_version": r2.ARTIFACT_SCHEMA_VERSION, "feature_spec": r2.FEATURE_SPEC,
        "embedding": {"model": r2.EMBEDDING_MODEL, "dim": r2.EMBEDDING_DIM, "normalize": True},
        "lexical_features": list(r2.LEXICAL_FEATURES), "positive_label": "diagnose",
        "C": 1.0, "coef": [0.0] * n, "intercept": math.log(p / (1 - p)),
        "scaler": {"mean": [0.0] * n, "scale": [1.0] * n},
        "training": {"split_sha256": "test", "run_id": "synthetic", "n_train": 1},
        "calibration": ({"rule": "llm_parity", "tau": tau, "val_run_id": "synthetic-val"} if calibrated else None),
    }


def synthetic_model(**kwargs):
    from src.agents import router_v2 as r2

    return r2.validate_artifact(synthetic_artifact(**kwargs))


def zero_encoder(texts):
    return np.zeros((len(texts), 384))
