"""
Simulated students for the mastery-tracking benchmark (pure CPU; no LLM, no Neo4j).

Model (``SIM_VERSION``; every parameter is written to the run's ``config.json``):

- **Curriculum:** a prerequisite chain c0 -> c1 -> c2 -> c3; the target is c3.
- **Latent state:** binary per concept. A concept can only be learned while its prerequisite is
  truly known (prerequisite gating), and nothing is forgotten, so ``L[c] = 1`` implies ``L[c-1] = 1``.
- **Tutor:** the same rule for every arm; only the mastery tracker differs. Each turn the focus is
  the first concept in plan order whose stored score is below 0.8, the planner's active-plan rule
  (a missing score reads as 0.0, as in every src reader). With probability ``p_review``, or on
  every turn once all concepts are certified, the turn is instead a REVIEW check of a uniformly
  drawn certified concept, with no teaching.
- **TEACH turn:** the student may first learn the focus concept (probability ``p_learn``, only if
  its prerequisite is known), then answers the Quick Check.
- **Answer:** correct with probability ``1 - slip`` if the concept is known, ``guess`` if not.
- **Diagnoser:** a wrong answer is flagged as a misconception with probability ``p_flag``, with
  severity drawn from ``P(severity | cause)``, cause in {slip, unlearned, persistent}. Unflagged
  wrong answers are not recorded by any arm: production records only Diagnoser flags and
  correct Quick Checks.
- **Common random numbers:** a student's ``(turns x 6)`` uniform matrix is drawn once; every arm
  consumes the same row on the same turn and starts from the same latent state.

Seeds come from SHA-256 of (base seed, archetype, index), and no code path iterates a set, so
results do not depend on PYTHONHASHSEED.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass
from typing import Any, Mapping, Sequence

import numpy as np

from src.mastery.tracker import (BKT_SEVERITY_V2, HARD_RESET_V1, MASTERY_THRESHOLD, SEVERITIES, BKTParams,
                                 MasteryTracker, Observation, Severity)

SIM_VERSION = "1"
CONCEPTS: tuple[str, ...] = ("c0", "c1", "c2", "c3")
TARGET = CONCEPTS[-1]
THRESHOLD = MASTERY_THRESHOLD
DEFAULT_TURNS = 20
DEFAULT_P_REVIEW = 0.2
DEFAULT_P_FLAG = 1.0
U_COLUMNS: tuple[str, ...] = ("review", "pick", "learn", "response", "flag", "severity")
_U = {name: i for i, name in enumerate(U_COLUMNS)}


class SimulationInvariantError(AssertionError):
    """A simulated trajectory broke a model invariant (score bounds, gating, no forgetting)."""


# --------------------------------------------------------------------------- #
# Archetypes, severity channels, arms
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Archetype:
    name: str
    initial: tuple[int, ...]           # latent L0 per concept, in plan order
    slip: float
    guess: float
    p_learn: tuple[float, ...]         # per concept, on a TEACH turn
    persistent_concept: str | None     # wrong answers on it (while unknown) use the "persistent" channel
    description: str


ARCHETYPES: dict[str, Archetype] = {a.name: a for a in (
    Archetype("fast_learner", (0, 0, 0, 0), 0.05, 0.10, (0.60, 0.60, 0.60, 0.60), None,
              "knows nothing yet, learns quickly from teaching"),
    Archetype("careless_slipper", (1, 1, 1, 0), 0.20, 0.10, (0.40, 0.40, 0.40, 0.40), None,
              "high true mastery (knows c0-c2), 20% slip rate"),
    Archetype("lucky_guesser", (0, 0, 0, 0), 0.05, 0.25, (0.25, 0.25, 0.25, 0.25), None,
              "low true mastery, 25% guess rate"),
    Archetype("persistent_misconception", (1, 0, 0, 0), 0.05, 0.10, (0.40, 0.08, 0.40, 0.40), "c1",
              "knows c0; holds a persistent misconception on c1 (slow to learn, severe-leaning flags)"),
)}
ARCHETYPE_ORDER: tuple[str, ...] = tuple(ARCHETYPES)

# P(minor, moderate, severe | cause)
SEVERITY_CHANNELS: dict[str, dict[str, tuple[float, float, float]]] = {
    "informative": {"slip": (0.70, 0.25, 0.05), "unlearned": (0.25, 0.50, 0.25),
                    "persistent": (0.05, 0.25, 0.70)},
    "uninformative": {"slip": (0.25, 0.50, 0.25), "unlearned": (0.25, 0.50, 0.25),
                      "persistent": (0.25, 0.50, 0.25)},
}

ARMS: dict[str, tuple[str, BKTParams | None]] = {
    "hard_reset_v1": (HARD_RESET_V1, None),
    "bkt_severity_v2": (BKT_SEVERITY_V2, BKTParams()),
    "bkt_v2_noprop": (BKT_SEVERITY_V2, BKTParams(propagation_max_depth=0)),
    "bkt_plain": (BKT_SEVERITY_V2, BKTParams(weight_minor=1.0, weight_moderate=1.0, weight_severe=1.0,
                                             propagation_max_depth=0)),
}
ARM_DESCRIPTIONS = {
    "hard_reset_v1": "v1: misconception -> 0.0, correct Quick Check -> 1.0 (parity with baseline_v1 is "
                     "asserted in tests/test_mastery_store.py)",
    "bkt_severity_v2": "BKT + severity-weighted misconception evidence + bounded propagation (src default)",
    "bkt_v2_noprop": "ablation: bkt_severity_v2 without propagation to dependents",
    "bkt_plain": "ablation: standard BKT (every misconception weight 1.0, no propagation)",
}
PRIMARY_ARM = "bkt_severity_v2"
REFERENCE_ARM = "hard_reset_v1"


def _check_tables() -> None:
    for name, a in ARCHETYPES.items():
        if len(a.initial) != len(CONCEPTS) or len(a.p_learn) != len(CONCEPTS):
            raise ValueError(f"archetype {name}: one initial state and one p_learn per concept")
        if any(a.initial[j] and not a.initial[j - 1] for j in range(1, len(CONCEPTS))):
            raise ValueError(f"archetype {name}: initial state breaks prerequisite gating")
    for name, table in SEVERITY_CHANNELS.items():
        for cause, probs in table.items():
            if len(probs) != len(SEVERITIES) or min(probs) < 0 or abs(sum(probs) - 1.0) > 1e-12:
                raise ValueError(f"severity channel {name}/{cause} is not a distribution: {probs}")


_check_tables()


def make_tracker(arm: str) -> MasteryTracker:
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}; expected one of {list(ARMS)}")
    policy, params = ARMS[arm]
    return MasteryTracker(policy, params)


def arm_config(arms: Sequence[str]) -> dict[str, Any]:
    return {arm: {"description": ARM_DESCRIPTIONS[arm], **make_tracker(arm).describe()} for arm in arms}


def sim_config(*, turns: int, p_review: float, p_flag: float, channel: str) -> dict[str, Any]:
    """Every model parameter, for ``config.json``."""
    return {
        "sim_version": SIM_VERSION, "concepts": list(CONCEPTS), "target": TARGET,
        "prerequisites": [[CONCEPTS[j - 1], CONCEPTS[j]] for j in range(1, len(CONCEPTS))],
        "mastered_threshold": THRESHOLD, "turns": turns, "p_review": p_review, "p_flag": p_flag,
        "severity_channel": {"name": channel, "order": [s.value for s in SEVERITIES],
                             "p_severity_given_cause": {k: list(v) for k, v in SEVERITY_CHANNELS[channel].items()}},
        "archetypes": {name: {**asdict(a), "initial": list(a.initial), "p_learn": list(a.p_learn)}
                       for name, a in ARCHETYPES.items()},
        "uniform_columns": list(U_COLUMNS),
        "seeding": "student seed = first 8 bytes of SHA-256('mastery_sim|sim<v>|<base_seed>|<archetype>|<index>'); "
                   "uniforms = numpy default_rng(seed).random((turns, 6)), shared by every arm",
        "roster": "round-robin over archetypes in the order above (student k -> archetype k mod 4, index k // 4)",
        "tutor_rule": "TEACH the first concept in plan order with score < threshold (missing = 0.0); REVIEW a "
                      "uniformly drawn certified concept with probability p_review, or always once all are certified",
        "observation_rule": "correct -> correct-check evidence; wrong and flagged (p_flag) -> misconception with "
                            "severity ~ P(severity | cause); wrong and unflagged -> not recorded (both arms)",
    }


# --------------------------------------------------------------------------- #
# Students
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Student:
    student_id: str
    archetype: str
    index: int
    seed: int
    uniforms: np.ndarray        # (turns, len(U_COLUMNS)), read-only


def student_seed(base_seed: int, archetype: str, index: int) -> int:
    """64-bit seed from SHA-256: stable across platforms and independent of PYTHONHASHSEED."""
    tag = f"mastery_sim|sim{SIM_VERSION}|{base_seed}|{archetype}|{index}"
    return int.from_bytes(hashlib.sha256(tag.encode()).digest()[:8], "big")


def make_student(base_seed: int, archetype: str, index: int, turns: int) -> Student:
    if archetype not in ARCHETYPES:
        raise ValueError(f"unknown archetype {archetype!r}")
    seed = student_seed(base_seed, archetype, index)
    uniforms = np.random.default_rng(seed).random((turns, len(U_COLUMNS)))
    uniforms.setflags(write=False)
    return Student(f"{archetype}-{index:03d}", archetype, index, seed, uniforms)


def roster(n_students: int, base_seed: int, turns: int) -> list[Student]:
    """Student k is archetype k mod 4, index k // 4, so any prefix is balanced to within one
    student and a smoke run's students are the first students of the full run."""
    if n_students < 1 or turns < 1:
        raise ValueError("n_students and turns must be >= 1")
    return [make_student(base_seed, ARCHETYPE_ORDER[k % len(ARCHETYPE_ORDER)], k // len(ARCHETYPE_ORDER), turns)
            for k in range(n_students)]


def draw_severity(probs: tuple[float, float, float], u: float) -> Severity:
    cumulative = 0.0
    for severity, p in zip(SEVERITIES, probs):
        cumulative += p
        if u < cumulative:
            return severity
    return SEVERITIES[-1]


# --------------------------------------------------------------------------- #
# One student under one arm
# --------------------------------------------------------------------------- #

def _check_turn(t: int, arm: str, tracker: MasteryTracker, scores: Mapping[str, float], latent: Sequence[int],
                previous_latent: Sequence[int]) -> None:
    params = tracker.params
    for cid, value in scores.items():
        if not isinstance(value, float) or math.isnan(value):
            raise SimulationInvariantError(f"turn {t} {arm}: score of {cid} is {value!r}")
        if tracker.policy == HARD_RESET_V1:
            if value not in (0.0, 1.0):
                raise SimulationInvariantError(f"turn {t} {arm}: v1 score of {cid} is {value!r}, not 0.0 or 1.0")
        elif not params.p_min <= value <= params.p_max:
            raise SimulationInvariantError(f"turn {t} {arm}: score of {cid} = {value!r} is outside "
                                           f"[{params.p_min}, {params.p_max}]")
    for j in range(len(CONCEPTS)):
        if previous_latent[j] and not latent[j]:
            raise SimulationInvariantError(f"turn {t} {arm}: {CONCEPTS[j]} was forgotten")
        if j and latent[j] and not latent[j - 1]:
            raise SimulationInvariantError(f"turn {t} {arm}: {CONCEPTS[j]} known without {CONCEPTS[j - 1]}")


def simulate(student: Student, arm: str, *, p_review: float = DEFAULT_P_REVIEW, p_flag: float = DEFAULT_P_FLAG,
             channel: str = "informative", archetype: Archetype | None = None) -> dict[str, Any]:
    """Run every turn of ``student.uniforms`` under ``arm``; returns the full trajectory and metrics.

    A broken invariant raises ``SimulationInvariantError`` whose ``partial`` attribute holds the
    trajectory up to the failing turn, so the bench can log the offending row."""
    arche = archetype or ARCHETYPES[student.archetype]
    if channel not in SEVERITY_CHANNELS:
        raise ValueError(f"unknown severity channel {channel!r}; expected one of {list(SEVERITY_CHANNELS)}")
    for name, p in (("p_review", p_review), ("p_flag", p_flag)):
        if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0.0 <= p <= 1.0:
            raise ValueError(f"{name} must be a probability in [0, 1], got {p!r}")
    severity_table = SEVERITY_CHANNELS[channel]
    tracker = make_tracker(arm)
    turns, k_max = student.uniforms.shape[0], len(CONCEPTS)
    target_idx = CONCEPTS.index(TARGET)

    latent = list(arche.initial)
    scores: dict[str, float] = {}
    first_certified: dict[str, int] = {}         # concept -> first turn it reached the threshold
    false_reset_open: dict[str, bool] = {}       # concept -> uncertified because of a false reset
    log: dict[str, list] = {k: [] for k in ("action", "concept", "learned", "correct", "flagged", "cause",
                                            "severity", "latent", "scores", "propagated")}
    unnecessary_reteach = teach_while_known = false_resets = premature = n_flagged = 0
    sq_err = 0.0
    turns_to_target = 0 if latent[target_idx] else None
    turns_to_certified = None

    for t in range(1, turns + 1):
        u = student.uniforms[t - 1]
        previous_latent = list(latent)
        uncertified = [c for c in CONCEPTS if scores.get(c, 0.0) < THRESHOLD]
        certified = [c for c in CONCEPTS if scores.get(c, 0.0) >= THRESHOLD]
        if certified and (not uncertified or u[_U["review"]] < p_review):
            action, concept = "review", certified[min(int(u[_U["pick"]] * len(certified)), len(certified) - 1)]
        else:
            action, concept = "teach", uncertified[0]
        k = CONCEPTS.index(concept)

        learned = False
        if action == "teach":
            if latent[k]:
                teach_while_known += 1
                if false_reset_open.get(concept):
                    unnecessary_reteach += 1
            elif (k == 0 or latent[k - 1]) and u[_U["learn"]] < arche.p_learn[k]:
                latent[k], learned = 1, True

        correct = bool(u[_U["response"]] < ((1.0 - arche.slip) if latent[k] else arche.guess))
        cause = severity = None
        flagged = False
        observation = Observation.correct_check() if correct else None
        if not correct:
            cause = "slip" if latent[k] else ("persistent" if concept == arche.persistent_concept else "unlearned")
            if u[_U["flag"]] < p_flag:
                flagged = True
                n_flagged += 1
                severity = draw_severity(severity_table[cause], float(u[_U["severity"]]))
                observation = Observation.misconception(severity)

        before = [scores.get(c, 0.0) for c in CONCEPTS]
        propagated: list[list] = []
        if observation is not None:
            update = tracker.update(scores, concept, observation,
                                    {CONCEPTS[j]: j - k for j in range(k + 1, k_max)})
            scores.update(update.writes)
            propagated = [[ch.concept_id, ch.depth, ch.before, ch.after]
                          for ch in update.propagated if ch.after < ch.before]
        try:
            _check_turn(t, arm, tracker, scores, latent, previous_latent)
        except SimulationInvariantError as exc:
            exc.partial = {"turn": t, "action": action, "concept": concept, "correct": correct,
                           "severity": None if severity is None else severity.value,
                           "scores_before": before, "scores_after": dict(scores), "latent": list(latent),
                           "turn_log": log}
            raise
        after = [scores.get(c, 0.0) for c in CONCEPTS]

        for j, c in enumerate(CONCEPTS):
            if before[j] >= THRESHOLD > after[j] and latent[j]:
                # Only concept k can be learned this turn, and only while uncertified, so latent[j]
                # here is the state the score was lowered on: the student knew it (no forgetting).
                false_resets += 1
                false_reset_open[c] = True
            if after[j] >= THRESHOLD:
                first_certified.setdefault(c, t)
                false_reset_open[c] = False
                if not latent[j]:
                    premature += 1
            sq_err += (after[j] - latent[j]) ** 2
        if turns_to_target is None and latent[target_idx]:
            turns_to_target = t
        if turns_to_certified is None and latent[target_idx] and after[target_idx] >= THRESHOLD:
            turns_to_certified = t

        log["action"].append(action)
        log["concept"].append(concept)
        log["learned"].append(learned)
        log["correct"].append(correct)
        log["flagged"].append(flagged)
        log["cause"].append(cause)
        log["severity"].append(None if severity is None else severity.value)
        log["latent"].append(list(latent))
        log["scores"].append(after)
        log["propagated"].append(propagated)

    metrics = {
        "rmse": math.sqrt(sq_err / (turns * k_max)),
        "unnecessary_reteach_turns": unnecessary_reteach,
        "turns_to_target": turns_to_target,
        "reached_target": turns_to_target is not None,
        "turns_to_target_restricted": turns_to_target if turns_to_target is not None else turns + 1,
        "false_resets": false_resets,
        "premature_certification_turns": premature,
        "teach_turns_while_known": teach_while_known,
        "turns_to_certified_target": turns_to_certified,
        "reached_certified_target": turns_to_certified is not None,
        "turns_to_certified_target_restricted": turns_to_certified if turns_to_certified is not None else turns + 1,
        "first_certified_turn": [first_certified.get(c) for c in CONCEPTS],
        "n_teach": log["action"].count("teach"),
        "n_review": log["action"].count("review"),
        "n_correct": sum(log["correct"]),
        "n_flagged": n_flagged,
        "final_latent": list(latent),
        "final_scores": [scores.get(c, 0.0) for c in CONCEPTS],
    }
    return {
        "student_id": student.student_id, "archetype": student.archetype, "student_index": student.index,
        "seed": student.seed, "arm": arm, "policy": tracker.policy,
        "input": {"archetype": student.archetype, "initial_latent": list(arche.initial),
                  "turns": turns, "p_review": p_review, "p_flag": p_flag, "severity_channel": channel},
        "turn_log": log,
        **metrics,
    }
