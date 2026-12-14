"""
Unit tests for ``src.mastery.tracker``: probability bounds, monotonic recovery on correct answers,
non-collapse on a single careless slip, bounded propagation to dependents, frozen v1 semantics,
and fail-loud validation of parameters and inputs. Pure Python, offline.
"""
from __future__ import annotations

import random

import pytest

from src.mastery.tracker import (BKT_SEVERITY_V2, HARD_RESET_V1, MASTERY_THRESHOLD, SEVERITIES, BKTParams,
                                 MasteryTracker, Observation)

V2 = MasteryTracker(BKT_SEVERITY_V2)
V1 = MasteryTracker(HARD_RESET_V1)
CORRECT = Observation.correct_check()
MINOR, MODERATE, SEVERE = (Observation.misconception(s) for s in SEVERITIES)
P_MIN, P_MAX = 0.01, 0.99


def step(tracker: MasteryTracker, p: float | None, obs: Observation, cid: str = "c") -> float:
    """One update of a single concept whose stored score is ``p`` (None = no score yet)."""
    return tracker.update({} if p is None else {cid: p}, cid, obs).new_score


def clamp(p: float) -> float:
    return min(P_MAX, max(P_MIN, p))


# --------------------------------------------------------------------------- #
# Bounds
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("params", [
    BKTParams(),
    BKTParams(p_transit=0.0),
    BKTParams(p_slip=0.49, p_guess=0.49),
    BKTParams(p_slip=0.01, p_guess=0.01, weight_severe=8.0),
    BKTParams(propagation_decay=0.99, propagation_max_drop=1.0, propagation_max_depth=3),
], ids=["defaults", "no_learning", "near_degenerate", "sharp_evidence", "max_propagation"])
def test_every_v2_write_stays_within_bounds(params):
    rng = random.Random(42)
    tracker = MasteryTracker(BKT_SEVERITY_V2, params)
    chain = ["a", "b", "c", "d"]
    n_writes = 0
    for _ in range(300):
        scores = {cid: rng.choice([0.0, 1.0, rng.random()]) for cid in chain if rng.random() < 0.6}
        for _ in range(25):
            i = rng.randrange(len(chain))
            obs = CORRECT if rng.random() < 0.5 else Observation.misconception(rng.choice(SEVERITIES))
            update = tracker.update(scores, chain[i], obs, {chain[j]: j - i for j in range(i + 1, len(chain))})
            for value in update.writes.values():
                assert P_MIN <= value <= P_MAX
                n_writes += 1
            scores.update(update.writes)
    assert n_writes > 7500


def test_hard_reset_v1_writes_exactly_zero_or_one():
    for p in (None, 0.0, 0.42, 1.0):
        for sev in SEVERITIES:
            assert step(V1, p, Observation.misconception(sev)) == 0.0
        assert step(V1, p, CORRECT) == 1.0


# --------------------------------------------------------------------------- #
# The update rule
# --------------------------------------------------------------------------- #

def test_moderate_and_correct_updates_equal_textbook_bkt():
    s, g, t = 0.1, 0.2, 0.1
    for p in (0.05, 0.3, 0.7, 0.95):
        post_wrong = p * s / (p * s + (1 - p) * (1 - g))
        post_right = p * (1 - s) / (p * (1 - s) + (1 - p) * g)
        assert step(V2, p, MODERATE) == pytest.approx(post_wrong + (1 - post_wrong) * t, rel=1e-12)
        assert step(V2, p, CORRECT) == pytest.approx(post_right + (1 - post_right) * t, rel=1e-12)


def test_missing_score_starts_from_p_init():
    assert step(V2, None, CORRECT) == pytest.approx(step(V2, 0.3, CORRECT), rel=1e-15)


# --------------------------------------------------------------------------- #
# Monotonic recovery
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("p", [None, 0.0, 0.01, 0.05, 0.1, 0.3, 0.5, 0.7, 0.8, 0.9, 0.95, 0.98, 0.99, 1.0])
def test_correct_answer_raises_the_estimate_until_the_cap(p):
    start = 0.3 if p is None else clamp(p)
    new = step(V2, p, CORRECT)
    if start < P_MAX:
        assert new > start
    else:
        assert new == P_MAX


def test_consecutive_correct_checks_are_monotone_and_certify_in_two():
    p, values = None, []
    for _ in range(6):
        p = step(V2, p, CORRECT)
        values.append(p)
    assert values[:3] == pytest.approx([0.6927, 0.9192, 0.9827], abs=5e-4)
    assert values[0] < MASTERY_THRESHOLD <= values[1]
    assert all(b >= a for a, b in zip(values, values[1:]))
    assert values[-1] == P_MAX


@pytest.mark.parametrize("start", [0.0, 0.01, 0.3, 0.8, 0.99, 1.0])
def test_three_correct_checks_recover_from_a_severe_misconception(start):
    p = step(V2, start, SEVERE)
    for _ in range(3):
        p = step(V2, p, CORRECT)
    assert p >= MASTERY_THRESHOLD


# --------------------------------------------------------------------------- #
# Non-collapse on careless slips; severity ordering; smooth decay
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("p", [0.8, 0.85, 0.9, 0.92, 0.95, 0.983, 0.99])
def test_single_minor_slip_does_not_collapse_mastery(p):
    after = step(V2, p, MINOR)
    assert after >= 0.6
    if p >= 0.92:
        assert after >= MASTERY_THRESHOLD          # a well-established concept stays certified
    assert step(V1, p, MINOR) == 0.0               # v1 wipes it out


def test_single_slip_values_match_the_plan():
    assert step(V2, 0.983, MINOR) == pytest.approx(0.958, abs=1e-3)
    assert step(V2, 0.80, MINOR) == pytest.approx(0.627, abs=1e-3)
    assert step(V2, 0.983, SEVERE) == pytest.approx(0.527, abs=1e-3)


@pytest.mark.parametrize("p", [0.05, 0.3, 0.5, 0.8, 0.95, 0.99])
def test_drop_grows_with_severity(p):
    minor, moderate, severe = (step(V2, p, obs) for obs in (MINOR, MODERATE, SEVERE))
    assert minor > moderate > severe


def test_repeated_severe_misconceptions_decay_smoothly_to_the_learning_floor():
    p, seq = P_MAX, [P_MAX]
    for _ in range(8):
        p = step(V2, p, SEVERE)
        seq.append(p)
    assert all(b <= a for a, b in zip(seq, seq[1:]))
    assert seq[1] > 0.5                            # no single-step collapse from the cap
    # It settles at the fixed point p* = T + (1 - T) * post(p*), just above p_transit = 0.1.
    assert abs(seq[-1] - seq[-2]) < 1e-9
    assert seq[-1] == pytest.approx(0.1016, abs=1e-4)
    assert min(seq) >= 0.1


# --------------------------------------------------------------------------- #
# Propagation to dependents
# --------------------------------------------------------------------------- #

DEPS = {"child": 1, "grandchild": 2, "great": 3}
FULL = {"root": 0.9, "child": 0.9, "grandchild": 0.9, "great": 0.9}


@pytest.mark.parametrize("severity", SEVERITIES)
def test_propagation_is_bounded_attenuated_and_never_raises(severity):
    update = V2.update(FULL, "root", Observation.misconception(severity), DEPS)
    by_id = {c.concept_id: c for c in update.propagated}
    assert set(by_id) == {"child", "grandchild"}                  # depth 3 > max_depth 2
    drop1, drop2 = (0.9 - by_id[c].after for c in ("child", "grandchild"))
    assert 0.0 < drop2 <= drop1 <= 0.15 + 1e-12
    assert {c.depth for c in update.propagated} == {1, 2}
    assert "great" not in update.writes and update.writes["root"] == update.new_score


def test_severe_propagation_hits_the_cap():
    update = V2.update(FULL, "root", SEVERE, DEPS)
    assert {c.concept_id: c.after for c in update.propagated}["child"] == pytest.approx(0.75, abs=1e-12)


def test_propagation_skips_dependents_without_a_score():
    update = V2.update({"root": 0.9}, "root", SEVERE, {"child": 1})
    assert update.propagated == () and set(update.writes) == {"root"}


def test_propagation_never_lifts_a_legacy_zero():
    update = V2.update({"root": 0.9, "child": 0.0}, "root", SEVERE, {"child": 1})
    assert "child" not in update.writes


def test_correct_answers_and_v1_and_depth_zero_never_propagate():
    assert V2.update(FULL, "root", CORRECT, DEPS).propagated == ()
    v1 = V1.update(FULL, "root", SEVERE, DEPS)
    assert v1.propagated == () and v1.writes == {"root": 0.0}
    noprop = MasteryTracker(BKT_SEVERITY_V2, BKTParams(propagation_max_depth=0))
    assert noprop.update(FULL, "root", SEVERE, DEPS).propagated == ()
    assert noprop.propagation_depth == 0 and V1.propagation_depth == 0 and V2.propagation_depth == 2


def test_update_does_not_mutate_its_inputs():
    scores, deps = dict(FULL), dict(DEPS)
    V2.update(scores, "root", SEVERE, deps)
    assert scores == FULL and deps == DEPS


# --------------------------------------------------------------------------- #
# Fail-loud parameters
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("kwargs", [
    {"p_slip": 0.5}, {"p_slip": 0.0}, {"p_guess": 0.5}, {"p_guess": -0.1},
    {"p_init": 0.0}, {"p_init": 1.0}, {"p_init": 0.995},
    {"p_transit": 1.0}, {"p_transit": -0.01},
    {"p_init": float("nan")}, {"p_slip": float("inf")}, {"p_transit": True}, {"p_slip": "0.1"}, {"p_guess": None},
    {"weight_minor": 0.0}, {"weight_severe": -1.0}, {"weight_minor": 1.5}, {"weight_moderate": 3.0},
    {"propagation_decay": 1.0}, {"propagation_decay": -0.1},
    {"propagation_max_depth": -1}, {"propagation_max_depth": 1.5}, {"propagation_max_depth": True},
    {"propagation_max_depth": 11},
    {"propagation_max_drop": 1.5}, {"propagation_max_drop": -0.1},
    {"p_min": 0.5, "p_max": 0.4}, {"p_min": 0.0}, {"p_max": 1.0},
    {"unknown_field": 1},
])
def test_invalid_params_fail_loudly(kwargs):
    with pytest.raises(ValueError):          # pydantic.ValidationError subclasses ValueError
        BKTParams(**kwargs)


def test_params_are_frozen():
    with pytest.raises(ValueError):
        BKTParams().p_slip = 0.2


def test_unknown_policy_and_misplaced_params_fail_loudly():
    with pytest.raises(ValueError, match="unknown mastery policy"):
        MasteryTracker("bkt_v3")
    with pytest.raises(ValueError, match="no parameters"):
        MasteryTracker(HARD_RESET_V1, BKTParams())
    with pytest.raises(TypeError):
        MasteryTracker(BKT_SEVERITY_V2, {"p_slip": 0.1})


# --------------------------------------------------------------------------- #
# Fail-loud inputs
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("bad", ["catastrophic", "MINOR", "", None, 3])
def test_unknown_or_missing_severity_fails_loudly(bad):
    with pytest.raises(ValueError):
        Observation.misconception(bad)


def test_observation_kind_and_severity_must_match():
    for kwargs in ({"kind": "misconception"}, {"kind": "correct", "severity": "minor"}, {"kind": "wrong"},
                   {"kind": "correct", "confidence": 0.9}):
        with pytest.raises(ValueError):
            Observation(**kwargs)


@pytest.mark.parametrize("scores", [{"c": float("nan")}, {"c": -0.1}, {"c": 1.1}, {"c": "0.5"}, {"c": True},
                                    {"c": None}, {"other": float("inf")}])
def test_invalid_scores_fail_loudly(scores):
    for tracker in (V1, V2):
        with pytest.raises(ValueError):
            tracker.update(scores, "c", CORRECT)


@pytest.mark.parametrize("cid", ["", "   ", None, 7])
def test_invalid_concept_id_fails_loudly(cid):
    for tracker in (V1, V2):
        with pytest.raises(ValueError):
            tracker.update({}, cid, CORRECT)


@pytest.mark.parametrize("deps", [{"c": 1}, {"d": 0}, {"d": -1}, {"d": 1.0}, {"d": True}, {"": 1}])
def test_invalid_dependents_fail_loudly(deps):
    for tracker in (V1, V2):
        with pytest.raises(ValueError):
            tracker.update({}, "c", SEVERE, deps)


def test_wrongly_typed_arguments_fail_loudly():
    with pytest.raises(TypeError):
        V2.update({}, "c", "correct")
    with pytest.raises(TypeError):
        V2.update([("c", 0.5)], "c", CORRECT)
    with pytest.raises(TypeError):
        V2.update({}, "c", CORRECT, [("d", 1)])


def test_describe_reports_policy_and_params():
    assert V1.describe() == {"policy": "hard_reset_v1", "params": None}
    described = V2.describe()
    assert described["policy"] == "bkt_severity_v2"
    assert described["params"] == {"p_init": 0.3, "p_transit": 0.1, "p_slip": 0.1, "p_guess": 0.2,
                                   "weight_minor": 0.5, "weight_moderate": 1.0, "weight_severe": 2.0,
                                   "propagation_decay": 0.3, "propagation_max_depth": 2,
                                   "propagation_max_drop": 0.15, "p_min": 0.01, "p_max": 0.99}
