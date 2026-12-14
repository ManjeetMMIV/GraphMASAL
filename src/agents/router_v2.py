"""Hybrid two-tier router (Phase 4).

Tier 1 runs locally with no network calls:

1. Rules. A continuation signal ("next", "ok", ...) routes to retrieve, and so does v1's
   definition shortcut (copied verbatim, so both policies agree on those messages).
2. A logistic-regression classifier over the normalized ``all-MiniLM-L6-v2`` embedding (the
   same model retrieval already loads) plus 6 binary lexical features. Its weights live in a
   JSON artifact (``router_assets/router_tier1_v2.json``) trained by
   ``eval/train_router_tier1.py`` on the train split only. Inference is plain numpy.

Tier 1 decides when its confidence ``max(p, 1 - p)`` is at least ``tau``. ``tau`` is calibrated
on the val split by ``eval/calibrate_router.py`` (LLM-parity rule) and stored in the same
artifact. Otherwise Tier 2 runs v1's LLM prompt verbatim, with at most one LLM call, and its
output is validated strictly. Invalid Tier-2 output falls back to the Tier-1 prediction and is
recorded in ``route_meta.error``; it is never silently turned into ``retrieve``.

A missing artifact or an uncalibrated one (``calibration: null``) raises on the first routing
call. It never silently degrades to another policy; ``GRAPHMASAL_ROUTER_POLICY=llm_v1`` selects
v1's LLM-only routing explicitly.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from src.agents import router_agent as v1r

ROUTER_POLICY_ENV = "GRAPHMASAL_ROUTER_POLICY"
POLICIES = ("hybrid_v2", "llm_v1")
DEFAULT_POLICY = "hybrid_v2"

ARTIFACT_PATH = Path(__file__).resolve().parent / "router_assets" / "router_tier1_v2.json"
ARTIFACT_KIND = "graphmasal_router_tier1"
ARTIFACT_SCHEMA_VERSION = 1
EMBEDDING_MODEL = "all-MiniLM-L6-v2"
EMBEDDING_DIM = 384
FEATURE_SPEC = "minilm384_norm+lex6_v1"
LEXICAL_FEATURES = (
    "has_question_mark",
    "leading_question_or_imperative",
    "first_person",
    "diagnosis_cue",
    "retrieve_cue",
    "declarative",
)
N_FEATURES = EMBEDDING_DIM + len(LEXICAL_FEATURES)
CALIBRATION_RULE = "llm_parity"
TAU_MIN, TAU_MAX = 0.5, 1.0

# Tier 1 has only seen single-turn data. A very short follow-up ("why?", "and paging?") can only
# be routed from the conversation, so with any history it always goes to Tier 2.
SHORT_MULTI_TURN_MAX_WORDS = 3

# Moved from the Tutor (its START_SIGNALS); the Tutor imports it from here.
CONTINUATION_SIGNALS = frozenset({
    "lets start", "let's start", "yes", "ok", "okay", "sure",
    "go ahead", "start", "begin", "continue", "next", "proceed",
    "ready", "i'm ready", "yep", "yeah", "alright", "got it",
})
CONTINUATION_REASON = "Continuation signal: keep tutoring the current plan."

LEADING_WORDS = frozenset({
    "what", "how", "why", "when", "where", "which", "who", "whom", "whose",
    "can", "could", "would", "will", "is", "are", "does", "do", "did",
    "explain", "define", "describe", "compare", "contrast", "list", "give",
    "show", "tell", "summarize", "outline",
})
FIRST_PERSON = frozenset({"i", "i'm", "im", "i've", "ive", "i'd", "i'll", "my", "me", "mine", "myself"})
_WORD_RE = re.compile(r"[a-z']+")


class RouterConfigError(RuntimeError):
    """The router cannot run as configured (unknown policy, bad or uncalibrated artifact)."""


class RouterArtifactError(RouterConfigError):
    """The Tier-1 artifact is missing or fails validation."""


class RouterUncalibratedError(RouterConfigError):
    """The Tier-1 artifact has no val-calibrated threshold yet."""


def router_policy() -> str:
    """The active routing policy. An unknown value raises instead of silently picking one."""
    raw = os.getenv(ROUTER_POLICY_ENV, DEFAULT_POLICY).strip().lower() or DEFAULT_POLICY
    if raw not in POLICIES:
        raise RouterConfigError(f"{ROUTER_POLICY_ENV}={raw!r} is not one of {POLICIES}")
    return raw


# --------------------------------------------------------------------------- #
# Tier-1 rules and features
# --------------------------------------------------------------------------- #

def is_continuation(user_input: str) -> bool:
    """Exactly the Tutor's v1 continuation test."""
    return user_input.strip().lower() in CONTINUATION_SIGNALS


def tier1_rule(user_input: str) -> str | None:
    """The name of the Tier-1 rule that decides this message (always ``retrieve``), or None."""
    if is_continuation(user_input):
        return "continuation"
    if v1r.is_pure_definition(user_input.strip().lower()):
        return "definition_shortcut"
    return None


def lexical_features(text: str) -> np.ndarray:
    """The 6 binary lexical features, in ``LEXICAL_FEATURES`` order."""
    lower = text.strip().lower()
    words = _WORD_RE.findall(lower)
    has_q = "?" in lower
    leading = bool(words) and words[0] in LEADING_WORDS
    first_person = any(w in FIRST_PERSON for w in words)
    diag = v1r.has_diagnosis_cue(lower)
    retr = any(cue in lower for cue in v1r.RETRIEVE_CUES)
    declarative = not has_q and not leading
    return np.array([has_q, leading, first_person, diag, retr, declarative], dtype=np.float64)


def build_features(texts: Sequence[str], embeddings: np.ndarray) -> np.ndarray:
    """Feature matrix ``[embedding (384) | lexical (6)]``, one row per text."""
    emb = np.asarray(embeddings, dtype=np.float64)
    if emb.ndim != 2 or emb.shape != (len(texts), EMBEDDING_DIM):
        raise ValueError(f"expected embeddings of shape ({len(texts)}, {EMBEDDING_DIM}), got {emb.shape}")
    lex = np.stack([lexical_features(t) for t in texts]) if texts else np.zeros((0, len(LEXICAL_FEATURES)))
    return np.hstack([emb, lex])


Encoder = Callable[[Sequence[str]], np.ndarray]


def default_encoder() -> Encoder:
    """The shared MiniLM model (one copy, also used by retrieval), encoded under its lock."""
    from src.retrieval.search import ENCODE_LOCK, _get_sentence_transformer

    model = _get_sentence_transformer(EMBEDDING_MODEL)

    def encode(texts: Sequence[str]) -> np.ndarray:
        with ENCODE_LOCK:
            return np.asarray(model.encode(list(texts), normalize_embeddings=True), dtype=np.float64)

    return encode


# --------------------------------------------------------------------------- #
# Tier-1 model artifact
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Tier1Model:
    coef: np.ndarray
    intercept: float
    mean: np.ndarray
    scale: np.ndarray
    C: float
    calibration: dict | None
    meta: dict = field(default_factory=dict)

    @property
    def calibrated(self) -> bool:
        return self.calibration is not None

    @property
    def tau(self) -> float | None:
        """The acceptance threshold; None when calibration found no safe threshold (Tier 1 off)."""
        return None if self.calibration is None else self.calibration["tau"]

    def p_diagnose(self, features: np.ndarray) -> np.ndarray:
        x = (np.atleast_2d(np.asarray(features, dtype=np.float64)) - self.mean) / self.scale
        z = x @ self.coef + self.intercept
        return 1.0 / (1.0 + np.exp(-z))


def _finite_vector(d: dict, key: str, n: int) -> np.ndarray:
    try:
        v = np.asarray(d[key], dtype=np.float64)
    except (KeyError, TypeError, ValueError) as exc:
        raise RouterArtifactError(f"artifact field {key!r} is missing or not numeric: {exc}") from exc
    if v.shape != (n,):
        raise RouterArtifactError(f"artifact field {key!r} has shape {v.shape}, expected ({n},)")
    if not np.all(np.isfinite(v)):
        raise RouterArtifactError(f"artifact field {key!r} has non-finite values")
    return v


def validate_calibration(cal: Any) -> dict | None:
    if cal is None:
        return None
    if not isinstance(cal, dict):
        raise RouterArtifactError("artifact 'calibration' must be null or an object")
    if cal.get("rule") != CALIBRATION_RULE:
        raise RouterArtifactError(f"calibration rule {cal.get('rule')!r} is not {CALIBRATION_RULE!r}")
    if not cal.get("val_run_id"):
        raise RouterArtifactError("calibration has no val_run_id: tau must come from a logged val run")
    tau = cal.get("tau", "missing")
    if tau is not None:
        if isinstance(tau, bool) or not isinstance(tau, (int, float)) or not math.isfinite(tau):
            raise RouterArtifactError(f"calibration tau {tau!r} is not a finite number or null")
        if not TAU_MIN <= float(tau) <= TAU_MAX:
            raise RouterArtifactError(f"calibration tau {tau} is outside [{TAU_MIN}, {TAU_MAX}]")
    return {**cal, "tau": None if tau is None else float(tau)}


def validate_artifact(d: Any) -> Tier1Model:
    """Check every field the router relies on; raise ``RouterArtifactError`` on any mismatch."""
    if not isinstance(d, dict):
        raise RouterArtifactError("artifact is not a JSON object")
    if d.get("kind") != ARTIFACT_KIND or d.get("schema_version") != ARTIFACT_SCHEMA_VERSION:
        raise RouterArtifactError(
            f"artifact kind/schema {d.get('kind')!r}/{d.get('schema_version')!r} is not "
            f"{ARTIFACT_KIND!r}/{ARTIFACT_SCHEMA_VERSION}")
    if d.get("feature_spec") != FEATURE_SPEC:
        raise RouterArtifactError(f"artifact feature_spec {d.get('feature_spec')!r} is not {FEATURE_SPEC!r}")
    emb = d.get("embedding") or {}
    if (emb.get("model"), emb.get("dim"), emb.get("normalize")) != (EMBEDDING_MODEL, EMBEDDING_DIM, True):
        raise RouterArtifactError(f"artifact embedding spec {emb!r} does not match {EMBEDDING_MODEL}/{EMBEDDING_DIM}/normalized")
    if list(d.get("lexical_features") or []) != list(LEXICAL_FEATURES):
        raise RouterArtifactError("artifact lexical_features do not match this code's feature order")
    if d.get("positive_label") != "diagnose":
        raise RouterArtifactError("artifact positive_label must be 'diagnose'")
    coef = _finite_vector(d, "coef", N_FEATURES)
    scaler = d.get("scaler") or {}
    mean = _finite_vector(scaler, "mean", N_FEATURES)
    scale = _finite_vector(scaler, "scale", N_FEATURES)
    if np.any(scale <= 0):
        raise RouterArtifactError("artifact scaler.scale must be > 0")
    intercept = d.get("intercept")
    if isinstance(intercept, bool) or not isinstance(intercept, (int, float)) or not math.isfinite(intercept):
        raise RouterArtifactError(f"artifact intercept {intercept!r} is not a finite number")
    C = d.get("C")
    if isinstance(C, bool) or not isinstance(C, (int, float)) or not C > 0:
        raise RouterArtifactError(f"artifact C {C!r} is not a positive number")
    training = d.get("training") or {}
    for key in ("split_sha256", "run_id", "n_train"):
        if not training.get(key):
            raise RouterArtifactError(f"artifact training.{key} is missing")
    return Tier1Model(coef=coef, intercept=float(intercept), mean=mean, scale=scale, C=float(C),
                      calibration=validate_calibration(d.get("calibration")),
                      meta={"training": training, "artifact_sha256": d.get("_sha256")})


_model_lock = threading.Lock()
_model_cache: dict[str, Tier1Model] = {}


def load_tier1_model(path: Path | str = ARTIFACT_PATH) -> Tier1Model:
    """Load and validate the artifact (cached per path)."""
    key = str(Path(path).resolve())
    with _model_lock:
        if key in _model_cache:
            return _model_cache[key]
    p = Path(path)
    if not p.is_file():
        raise RouterArtifactError(
            f"Tier-1 router artifact not found at {p}. Train it with "
            "`python -m eval.train_router_tier1 --seed 42` and calibrate it on val, or set "
            f"{ROUTER_POLICY_ENV}=llm_v1.")
    raw = p.read_bytes()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RouterArtifactError(f"Tier-1 router artifact {p} is not valid JSON: {exc}") from exc
    import hashlib
    # CRLF-normalised, like eval.splits.text_sha256: Windows (autocrlf) and Linux checkouts agree.
    data["_sha256"] = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
    model = validate_artifact(data)
    with _model_lock:
        _model_cache[key] = model
    return model


def clear_model_cache() -> None:
    with _model_lock:
        _model_cache.clear()


def require_calibrated(model: Tier1Model) -> None:
    if not model.calibrated:
        raise RouterUncalibratedError(
            "The Tier-1 router artifact is not calibrated (calibration: null). Run the val "
            "calibration (`python -m eval.bench_router --split val --arms router_v1_llm "
            "router_v2_tier1_only` then `python -m eval.calibrate_router --val-run <run_id>`), or set "
            f"{ROUTER_POLICY_ENV}=llm_v1.")


# --------------------------------------------------------------------------- #
# Tier 2: v1 prompt, strict output validation
# --------------------------------------------------------------------------- #

class Tier2Output(BaseModel):
    """The JSON object the router prompt asks for. Anything else is invalid output."""

    model_config = ConfigDict(extra="forbid", strict=True)

    route: Literal["diagnose", "retrieve"]
    reason: str
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)

    @field_validator("route", mode="before")
    @classmethod
    def _normalize_route(cls, v):
        # Case and surrounding whitespace are formatting, not meaning (v1 normalizes them too).
        return v.strip().lower() if isinstance(v, str) else v


def parse_tier2_strict(response: Any) -> tuple[Tier2Output | None, str | None]:
    """``(output, None)`` for a valid answer, else ``(None, error)``. A markdown fence is tolerated."""
    if not isinstance(response, str):
        return None, f"router LLM returned {type(response).__name__} content, not text"
    try:
        data = json.loads(v1r.strip_code_fence(response))
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"router output is not JSON ({exc})"
    if not isinstance(data, dict):
        return None, f"router output is a JSON {type(data).__name__}, not an object"
    try:
        return Tier2Output.model_validate(data), None
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(map(str, e['loc'])) or '<root>'}: {e['msg']}" for e in exc.errors())
        return None, f"router output fails the schema ({details})"


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #

def _ms(t0: float) -> float:
    return (time.perf_counter() - t0) * 1000.0


def hybrid_route(user_input: str, student_id: str, chat_history: Sequence[dict] | None = None, *,
                 model: Tier1Model | None = None, encode: Encoder | None = None,
                 tier1_only: bool = False) -> dict:
    """Route one message with the two-tier policy.

    ``tier1_only=True`` is the eval ablation (``router_v2_tier1_only``): Tier 1 decides every
    message whatever its confidence, with no LLM call. It also works on an uncalibrated artifact,
    which is how the val run that calibrates ``tau`` is produced.
    """
    meta = v1r.new_route_meta("hybrid_v2_tier1_only" if tier1_only else "hybrid_v2")
    model = model if model is not None else load_tier1_model()
    if not tier1_only:
        require_calibrated(model)
        meta["tau"] = model.tau

    t0 = time.perf_counter()
    rule = tier1_rule(user_input)
    if rule is not None:
        meta.update(tier=1, decided_by="rule", rule=rule, tier1_ms=_ms(t0))
        reason = CONTINUATION_REASON if rule == "continuation" else v1r.DEFINITION_SHORTCUT_REASON
        print(f"Router selected retrieve path via Tier-1 rule '{rule}'.")
        return {"route": "retrieve", "route_reason": reason, "route_meta": meta}

    encode = encode if encode is not None else default_encoder()
    features = build_features([user_input], encode([user_input]))
    p = float(model.p_diagnose(features)[0])
    t1_route = "diagnose" if p >= 0.5 else "retrieve"
    t1_conf = max(p, 1.0 - p)
    meta.update(p_diagnose=p, tier1_ms=_ms(t0))
    t1_reason = f"Tier-1 classifier: P(diagnose)={p:.3f}."

    if tier1_only:
        fallback_reason = None
    elif model.tau is None:
        fallback_reason = "tier1_disabled"
    elif chat_history and len(user_input.split()) <= SHORT_MULTI_TURN_MAX_WORDS:
        fallback_reason = "short_multi_turn"
    elif t1_conf < model.tau:
        fallback_reason = "below_tau"
    else:
        fallback_reason = None

    if fallback_reason is None:
        meta.update(tier=1, decided_by="tier1", confidence=t1_conf)
        print(f"Router selected {t1_route} path via Tier 1 (confidence={t1_conf:.3f}).")
        return {"route": t1_route, "route_reason": t1_reason, "route_meta": meta}

    # ── Tier 2: v1's prompt, one LLM call, strict output check ────────────
    meta.update(tier=2, fallback_reason=fallback_reason)
    t2 = time.perf_counter()
    memory_context = v1r.recall_for_prompt(user_input, student_id)
    meta["recall_ms"] = _ms(t2)
    llm = v1r.get_chat_model(temperature=0)
    t3 = time.perf_counter()
    response = llm.invoke(v1r.build_v1_messages(user_input, student_id, chat_history, memory_context)).content
    meta.update(tier2_ms=_ms(t3), llm_calls=1)

    parsed, error = parse_tier2_strict(response)
    if parsed is None:
        meta.update(decided_by="tier1_fallback", error=error, confidence=t1_conf)
        print(f"Router Tier-2 output invalid ({error}); using Tier-1 {t1_route}.")
        return {"route": t1_route,
                "route_reason": f"Tier-2 output invalid; {t1_reason}",
                "route_meta": meta}

    route, reason = v1r.apply_confidence_gating(parsed.route, parsed.reason, parsed.confidence,
                                                user_input.strip().lower())
    meta.update(decided_by="tier2", confidence=parsed.confidence, llm_confidence=parsed.confidence)
    print(f"Router selected {route} path via Tier 2 ({fallback_reason}; confidence={parsed.confidence:.2f}).")
    return {"route": route, "route_reason": reason, "route_meta": meta}


def route_message(user_input: str, student_id: str, chat_history: Sequence[dict] | None = None, *,
                  policy: str | None = None, **kwargs) -> dict:
    """Route with the configured policy. Returns ``{"route", "route_reason", "route_meta"}``."""
    policy = policy or router_policy()
    if policy == "llm_v1":
        return v1r.llm_v1_route(user_input, student_id, chat_history)
    if policy == "hybrid_v2":
        return hybrid_route(user_input, student_id, chat_history, **kwargs)
    raise RouterConfigError(f"unknown router policy {policy!r}; expected one of {POLICIES}")
