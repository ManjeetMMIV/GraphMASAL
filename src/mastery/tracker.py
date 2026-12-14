"""
Mastery tracking policies for the Diagnoser and Tutor mastery writes. Pure Python: no I/O.

Two swappable policies, chosen by name:

- ``hard_reset_v1``: the frozen v1 behaviour (``baseline_v1``). A detected misconception writes
  0.0 and a correct Quick Check writes 1.0. Other concepts are never touched; severity is
  validated but ignored.
- ``bkt_severity_v2``: Bayesian Knowledge Tracing (Corbett & Anderson, 1995) with
  severity-weighted misconception evidence and bounded propagation to dependent concepts.

v2 update of the observed concept, from prior ``p`` (the stored score clamped to
``[p_min, p_max]``, or ``p_init`` when the student has no score yet):

    correct:        post = p(1 - s) / (p(1 - s) + (1 - p) g)
    misconception:  odds(post) = odds(p) * (s / (1 - g)) ** w(severity)
    learning step:  p' = post + (1 - post) * T
    clamp:          p' in [p_min, p_max]

The misconception update is a tempered likelihood: with ``w = 1`` it is exactly the standard BKT
update for an incorrect answer. ``w < 1`` (a minor slip) moves the estimate less, ``w > 1``
(a severe misconception) moves it as much as ``w`` incorrect answers, and repeated flags compound
multiplicatively, so mastery decays smoothly instead of collapsing.

Propagation (misconceptions only): every dependent of the concept (a descendant through
``IS_PREREQUISITE_FOR``) at depth ``k <= propagation_max_depth`` that already has a score receives
tempered evidence with weight ``w * propagation_decay ** k`` and no learning step. Its drop is
capped at ``propagation_max_drop`` and it is never raised. A dependent with no score keeps its
implicit prior, the same rule the Neo4j store uses.

Every parameter and input is validated; anything invalid raises (``ValueError`` or ``TypeError``,
pydantic's ``ValidationError`` is a ``ValueError``) instead of being coerced or dropped.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

HARD_RESET_V1 = "hard_reset_v1"
BKT_SEVERITY_V2 = "bkt_severity_v2"
POLICIES: tuple[str, ...] = (HARD_RESET_V1, BKT_SEVERITY_V2)
DEFAULT_POLICY = BKT_SEVERITY_V2

# The "mastered" threshold every src reader applies to HAS_MASTERY_OF.score
# (planner_agent active-plan filter, StateModeler known threshold, graph UI).
MASTERY_THRESHOLD = 0.8

V1_MISCONCEPTION_SCORE = 0.0   # baseline_v1 diagnoser_node: update_mastery_tool(..., mastery_score=0.0)
V1_CORRECT_CHECK_SCORE = 1.0   # baseline_v1 tutor prompt rule 3: "set their mastery score to 1.0"


class Severity(str, Enum):
    MINOR = "minor"
    MODERATE = "moderate"
    SEVERE = "severe"


SEVERITIES: tuple[Severity, ...] = (Severity.MINOR, Severity.MODERATE, Severity.SEVERE)


def _real(value: Any, name: str) -> float:
    """A finite real number; bools, strings and NaN/inf are rejected rather than coerced."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number, got {type(value).__name__} {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return value


class Observation(BaseModel):
    """One piece of evidence about one concept: a correct Quick Check or a flagged misconception."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["correct", "misconception"]
    severity: Severity | None = None

    @model_validator(mode="after")
    def _severity_matches_kind(self) -> "Observation":
        if self.kind == "misconception" and self.severity is None:
            raise ValueError("a misconception observation needs a severity (minor, moderate or severe)")
        if self.kind == "correct" and self.severity is not None:
            raise ValueError("a correct observation must not carry a severity")
        return self

    @classmethod
    def correct_check(cls) -> "Observation":
        return cls(kind="correct")

    @classmethod
    def misconception(cls, severity: Severity | str) -> "Observation":
        return cls(kind="misconception", severity=severity)


class BKTParams(BaseModel):
    """``bkt_severity_v2`` parameters. The defaults were fixed before any simulation run and are
    not tuned on simulated data (CLAUDE.md rule 4)."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    p_init: float = 0.3
    p_transit: float = Field(0.1, ge=0.0, lt=1.0)
    p_slip: float = Field(0.1, gt=0.0, lt=0.5)
    p_guess: float = Field(0.2, gt=0.0, lt=0.5)
    weight_minor: float = Field(0.5, gt=0.0)
    weight_moderate: float = Field(1.0, gt=0.0)
    weight_severe: float = Field(2.0, gt=0.0)
    propagation_decay: float = Field(0.3, ge=0.0, lt=1.0)
    propagation_max_depth: int = Field(2, ge=0, le=10)
    propagation_max_drop: float = Field(0.15, ge=0.0, le=1.0)
    p_min: float = Field(0.01, gt=0.0, lt=1.0)
    p_max: float = Field(0.99, gt=0.0, lt=1.0)

    @field_validator("p_init", "p_transit", "p_slip", "p_guess", "weight_minor", "weight_moderate",
                     "weight_severe", "propagation_decay", "propagation_max_drop", "p_min", "p_max",
                     mode="before")
    @classmethod
    def _finite_real(cls, value: Any, info) -> float:
        return _real(value, info.field_name)

    @field_validator("propagation_max_depth", mode="before")
    @classmethod
    def _plain_int(cls, value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"propagation_max_depth must be an int, got {type(value).__name__} {value!r}")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> "BKTParams":
        if not self.p_min < self.p_max:
            raise ValueError(f"p_min ({self.p_min}) must be < p_max ({self.p_max})")
        if not self.p_min <= self.p_init <= self.p_max:
            raise ValueError(f"p_init ({self.p_init}) must lie in [p_min, p_max] = [{self.p_min}, {self.p_max}]")
        if not self.weight_minor <= self.weight_moderate <= self.weight_severe:
            raise ValueError("severity weights must be non-decreasing: minor <= moderate <= severe, got "
                             f"{self.weight_minor}, {self.weight_moderate}, {self.weight_severe}")
        return self

    def weight(self, severity: Severity) -> float:
        return {Severity.MINOR: self.weight_minor, Severity.MODERATE: self.weight_moderate,
                Severity.SEVERE: self.weight_severe}[Severity(severity)]

    @property
    def incorrect_likelihood_ratio(self) -> float:
        """P(wrong | known) / P(wrong | unknown) = s / (1 - g); < 1 because s, g < 0.5."""
        return self.p_slip / (1.0 - self.p_guess)


@dataclass(frozen=True)
class PropagatedChange:
    concept_id: str
    depth: int
    before: float      # stored score before the update
    after: float       # score after propagation (<= before)


@dataclass(frozen=True)
class MasteryUpdate:
    policy: str
    concept_id: str
    observation: Observation
    prior: float | None                       # stored score before the update; None = no score yet
    new_score: float
    propagated: tuple[PropagatedChange, ...] = ()

    @property
    def writes(self) -> dict[str, float]:
        """Scores to persist: the observed concept plus every dependent whose score went down."""
        out = {self.concept_id: self.new_score}
        for change in self.propagated:
            if change.after < change.before:
                out[change.concept_id] = change.after
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"policy": self.policy, "concept_id": self.concept_id,
                "observation": self.observation.model_dump(mode="json"), "prior": self.prior,
                "new_score": self.new_score,
                "propagated": [vars(c) for c in self.propagated]}


def _validate_inputs(scores: Mapping[str, float], concept_id: str, observation: Observation,
                     dependents: Mapping[str, int] | None) -> dict[str, int]:
    if not isinstance(concept_id, str) or not concept_id.strip():
        raise ValueError(f"concept_id must be a non-empty string, got {concept_id!r}")
    if not isinstance(observation, Observation):
        raise TypeError(f"observation must be an Observation, got {type(observation).__name__}")
    if not isinstance(scores, Mapping):
        raise TypeError(f"scores must be a mapping of concept_id -> score, got {type(scores).__name__}")
    for cid, value in scores.items():
        v = _real(value, f"score of {cid!r}")
        if not 0.0 <= v <= 1.0:
            raise ValueError(f"score of {cid!r} must lie in [0, 1], got {v!r}")
    deps: dict[str, int] = {}
    if dependents is not None:
        if not isinstance(dependents, Mapping):
            raise TypeError(f"dependents must be a mapping of concept_id -> depth, got {type(dependents).__name__}")
        for cid, depth in dependents.items():
            if not isinstance(cid, str) or not cid.strip():
                raise ValueError(f"dependent concept_id must be a non-empty string, got {cid!r}")
            if cid == concept_id:
                raise ValueError(f"{concept_id!r} is listed as its own dependent")
            if isinstance(depth, bool) or not isinstance(depth, int) or depth < 1:
                raise ValueError(f"depth of dependent {cid!r} must be an int >= 1, got {depth!r}")
            deps[cid] = depth
    return deps


class HardResetV1Policy:
    """v1: misconception -> 0.0, correct Quick Check -> 1.0, nothing else changes."""

    name = HARD_RESET_V1
    propagation_depth = 0

    def update(self, scores: Mapping[str, float], concept_id: str, observation: Observation,
               dependents: Mapping[str, int] | None = None) -> MasteryUpdate:
        _validate_inputs(scores, concept_id, observation, dependents)
        new = V1_MISCONCEPTION_SCORE if observation.kind == "misconception" else V1_CORRECT_CHECK_SCORE
        prior = scores.get(concept_id)
        return MasteryUpdate(self.name, concept_id, observation,
                             None if prior is None else float(prior), new, ())


class BKTSeverityV2Policy:
    """v2: BKT with severity-tempered misconception evidence and bounded propagation."""

    name = BKT_SEVERITY_V2

    def __init__(self, params: BKTParams | None = None):
        if params is not None and not isinstance(params, BKTParams):
            raise TypeError(f"params must be a BKTParams, got {type(params).__name__}")
        self.params = params or BKTParams()

    @property
    def propagation_depth(self) -> int:
        return self.params.propagation_max_depth

    def clamp(self, p: float) -> float:
        return min(self.params.p_max, max(self.params.p_min, p))

    def prior(self, stored: float | None) -> float:
        """The probability the update starts from: the clamped stored score, else ``p_init``."""
        return self.params.p_init if stored is None else self.clamp(float(stored))

    def _tempered(self, p: float, weight: float) -> float:
        odds = p / (1.0 - p) * self.params.incorrect_likelihood_ratio ** weight
        return odds / (1.0 + odds)

    def update(self, scores: Mapping[str, float], concept_id: str, observation: Observation,
               dependents: Mapping[str, int] | None = None) -> MasteryUpdate:
        deps = _validate_inputs(scores, concept_id, observation, dependents)
        prm = self.params
        stored = scores.get(concept_id)
        p = self.prior(stored)
        if observation.kind == "correct":
            post = p * (1.0 - prm.p_slip) / (p * (1.0 - prm.p_slip) + (1.0 - p) * prm.p_guess)
        else:
            post = self._tempered(p, prm.weight(observation.severity))
        new = self.clamp(post + (1.0 - post) * prm.p_transit)

        propagated: list[PropagatedChange] = []
        if observation.kind == "misconception" and prm.propagation_max_depth > 0:
            w = prm.weight(observation.severity)
            for dep_id, depth in sorted(deps.items(), key=lambda item: (item[1], item[0])):
                if depth > prm.propagation_max_depth or dep_id not in scores:
                    continue
                before = float(scores[dep_id])
                start = self.clamp(before)
                tempered = self._tempered(start, w * prm.propagation_decay ** depth)
                after = self.clamp(max(tempered, start - prm.propagation_max_drop))
                propagated.append(PropagatedChange(dep_id, depth, before, min(after, before)))
        return MasteryUpdate(self.name, concept_id, observation,
                             None if stored is None else float(stored), new, tuple(propagated))


class MasteryTracker:
    """Applies one named policy. ``params`` is only accepted for ``bkt_severity_v2``."""

    def __init__(self, policy: str = DEFAULT_POLICY, params: BKTParams | None = None):
        if policy == HARD_RESET_V1:
            if params is not None:
                raise ValueError("hard_reset_v1 has no parameters; pass params only with bkt_severity_v2")
            self._impl: HardResetV1Policy | BKTSeverityV2Policy = HardResetV1Policy()
        elif policy == BKT_SEVERITY_V2:
            self._impl = BKTSeverityV2Policy(params)
        else:
            raise ValueError(f"unknown mastery policy {policy!r}; expected one of {list(POLICIES)}")
        self.policy = policy

    @property
    def params(self) -> BKTParams | None:
        return getattr(self._impl, "params", None)

    @property
    def propagation_depth(self) -> int:
        """How many prerequisite hops below the observed concept an update may touch (0 = none)."""
        return self._impl.propagation_depth

    def update(self, scores: Mapping[str, float], concept_id: str, observation: Observation,
               dependents: Mapping[str, int] | None = None) -> MasteryUpdate:
        return self._impl.update(scores, concept_id, observation, dependents)

    def describe(self) -> dict[str, Any]:
        """Policy name and parameters, for run configs and logs."""
        params = self.params
        return {"policy": self.policy, "params": None if params is None else params.model_dump()}
