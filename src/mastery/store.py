"""
Neo4j persistence for mastery updates, with fail-loud writes.

``MasteryStore.record_observation`` runs one write transaction (``session.execute_write``):

1. ``MERGE`` the Student node and bump ``s.mastery_version``. The SET takes a write lock on the
   student, so concurrent mastery updates for one student are serialized until commit.
2. Resolve the concept by id or case-insensitive name. Exactly one Concept must match: none
   raises ``UnknownConceptError``, several raise ``AmbiguousConceptError``.
3. Read the student's stored score for that concept (no edge = no score yet).
4. For a misconception under a propagating policy, read the dependents that already have a
   score: ``IS_PREREQUISITE_FOR`` descendants up to the policy's depth, at their minimum depth.
5. Compute the update with the pure ``MasteryTracker``.
6. Write every changed score (``score``, ``policy``, ``updated_at``) and check the row count.

Nothing is swallowed. A missing driver, a corrupt stored score (NULL, non-numeric or outside
[0, 1]), duplicate mastery edges, an unexpected row count or any Neo4j exception raises
``MasteryWriteError`` (the original exception chained), and the transaction is rolled back.
Each Cypher statement starts with a ``// mastery:<step>`` tag so tests can identify it.

This replaces v1's write path (``StudentManager.update_mastery`` through ``Neo4jConnection.query``),
which printed and returned None on a failed query and silently matched nothing for an unknown
concept. ``StudentManager`` itself is unchanged (seed scripts and evals still use it).

The policy comes from ``GRAPHMASAL_MASTERY_POLICY`` (default ``bkt_severity_v2``), read when a
store is created; an unknown value raises.
"""
from __future__ import annotations

import math
import os
from typing import Any

from src.mastery.tracker import DEFAULT_POLICY, POLICIES, MasteryTracker, MasteryUpdate, Observation, Severity

POLICY_ENV = "GRAPHMASAL_MASTERY_POLICY"


class MasteryWriteError(RuntimeError):
    """A mastery update could not be recorded; nothing was committed."""


class UnknownConceptError(MasteryWriteError):
    """No Concept node has the given id or name."""


class AmbiguousConceptError(MasteryWriteError):
    """More than one Concept node matches the given id or name."""


def active_policy_name() -> str:
    """The policy named by ``GRAPHMASAL_MASTERY_POLICY`` (unset or blank: the default)."""
    raw = os.getenv(POLICY_ENV)
    name = DEFAULT_POLICY if raw is None or not raw.strip() else raw.strip()
    if name not in POLICIES:
        raise ValueError(f"{POLICY_ENV}={raw!r} is not a mastery policy; expected one of {list(POLICIES)}")
    return name


def tracker_from_env() -> MasteryTracker:
    return MasteryTracker(active_policy_name())


Q_LOCK_STUDENT = """// mastery:lock_student
MERGE (s:Student {id: $student_id})
ON CREATE SET s.name = $student_id
SET s.mastery_version = coalesce(s.mastery_version, 0) + 1
RETURN s.mastery_version AS version"""

Q_RESOLVE_CONCEPT = """// mastery:resolve_concept
MATCH (c:Concept)
WHERE c.id = $concept_id OR toLower(c.name) = toLower($concept_id)
RETURN DISTINCT c.id AS id
ORDER BY id"""

Q_READ_SCORE = """// mastery:read_score
MATCH (:Student {id: $student_id})-[r:HAS_MASTERY_OF]->(:Concept {id: $concept_id})
RETURN r.score AS score"""

# The variable-length bound cannot be a Cypher parameter; ``depth`` is the tracker's validated int.
Q_READ_DEPENDENTS = """// mastery:read_dependents
MATCH p = (:Concept {{id: $concept_id}})-[:IS_PREREQUISITE_FOR*1..{depth}]->(d:Concept)
WHERE d.id <> $concept_id
WITH d, min(length(p)) AS depth
MATCH (:Student {{id: $student_id}})-[r:HAS_MASTERY_OF]->(d)
RETURN d.id AS id, depth, r.score AS score
ORDER BY depth, id"""

Q_WRITE = """// mastery:write
MATCH (s:Student {id: $student_id})
UNWIND $writes AS w
MATCH (c:Concept {id: w.concept_id})
MERGE (s)-[r:HAS_MASTERY_OF]->(c)
SET r.score = w.score, r.policy = $policy, r.updated_at = datetime()
RETURN count(r) AS written"""


def _stored_score(value: Any, student_id: str, concept_id: str) -> float:
    where = f"HAS_MASTERY_OF({student_id!r} -> {concept_id!r})"
    if value is None:
        raise MasteryWriteError(f"{where} exists but has no score; refusing to guess one")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MasteryWriteError(f"{where} has a non-numeric score {value!r}")
    value = float(value)
    if not (math.isfinite(value) and 0.0 <= value <= 1.0):
        raise MasteryWriteError(f"{where} has a score outside [0, 1]: {value!r}")
    return value


def _record_tx(tx, student_id: str, concept_query: str, observation: Observation,
               tracker: MasteryTracker) -> MasteryUpdate:
    if len(list(tx.run(Q_LOCK_STUDENT, student_id=student_id))) != 1:
        raise MasteryWriteError(f"could not lock Student {student_id!r}")

    ids = [row["id"] for row in tx.run(Q_RESOLVE_CONCEPT, concept_id=concept_query)]
    if not ids:
        raise UnknownConceptError(f"no Concept has id or name {concept_query!r}; mastery not recorded")
    if len(ids) > 1:
        raise AmbiguousConceptError(f"{concept_query!r} matches {len(ids)} concepts {ids}; mastery not recorded")
    concept_id = ids[0]
    if not isinstance(concept_id, str) or not concept_id:
        raise MasteryWriteError(f"Concept matching {concept_query!r} has no usable id: {concept_id!r}")

    score_rows = list(tx.run(Q_READ_SCORE, student_id=student_id, concept_id=concept_id))
    if len(score_rows) > 1:
        raise MasteryWriteError(f"{len(score_rows)} HAS_MASTERY_OF edges from {student_id!r} to {concept_id!r}")
    scores: dict[str, float] = {}
    if score_rows:
        scores[concept_id] = _stored_score(score_rows[0]["score"], student_id, concept_id)

    dependents: dict[str, int] = {}
    if observation.kind == "misconception" and tracker.propagation_depth > 0:
        query = Q_READ_DEPENDENTS.format(depth=int(tracker.propagation_depth))
        for row in tx.run(query, student_id=student_id, concept_id=concept_id):
            dep_id = row["id"]
            if dep_id in dependents:
                raise MasteryWriteError(f"duplicate HAS_MASTERY_OF edges from {student_id!r} to {dep_id!r}")
            dependents[dep_id] = int(row["depth"])
            scores[dep_id] = _stored_score(row["score"], student_id, dep_id)

    update = tracker.update(scores, concept_id, observation, dependents)
    writes = [{"concept_id": cid, "score": float(score)} for cid, score in update.writes.items()]
    result = list(tx.run(Q_WRITE, student_id=student_id, writes=writes, policy=tracker.policy))
    written = result[0]["written"] if result else 0
    if written != len(writes):
        raise MasteryWriteError(f"expected to write {len(writes)} mastery score(s) for {student_id!r}, "
                                f"wrote {written}; rolled back")
    return update


class MasteryStore:
    """Records mastery evidence for one Neo4j connection (``src.graph.db.Neo4jConnection`` or any
    object with a ``driver`` attribute)."""

    def __init__(self, conn: Any, tracker: MasteryTracker | None = None, *, database: str | None = None):
        if tracker is not None and not isinstance(tracker, MasteryTracker):
            raise TypeError(f"tracker must be a MasteryTracker, got {type(tracker).__name__}")
        self.conn = conn
        self.tracker = tracker if tracker is not None else tracker_from_env()
        self.database = database

    def record_observation(self, student_id: str, concept_id: str, observation: Observation) -> MasteryUpdate:
        for name, value in (("student_id", student_id), ("concept_id", concept_id)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string, got {value!r}")
        if not isinstance(observation, Observation):
            raise TypeError(f"observation must be an Observation, got {type(observation).__name__}")
        driver = getattr(self.conn, "driver", None)
        if driver is None:
            raise MasteryWriteError(f"no Neo4j driver (connection failed or closed); mastery for "
                                    f"{student_id!r} / {concept_id!r} was NOT recorded")
        session_kwargs = {"database": self.database} if self.database else {}
        try:
            with driver.session(**session_kwargs) as session:
                update = session.execute_write(_record_tx, student_id.strip(), concept_id.strip(),
                                               observation, self.tracker)
        except MasteryWriteError:
            raise
        except Exception as exc:  # noqa: BLE001 - re-raised with context, never swallowed
            raise MasteryWriteError(f"mastery write for {student_id!r} / {concept_id!r} failed: "
                                    f"{type(exc).__name__}: {exc}") from exc
        print(f"[Mastery] {describe_update(update, student_id)}")
        return update

    def record_misconception(self, student_id: str, concept_id: str, severity: Severity | str) -> MasteryUpdate:
        return self.record_observation(student_id, concept_id, Observation.misconception(severity))

    def record_correct_check(self, student_id: str, concept_id: str) -> MasteryUpdate:
        return self.record_observation(student_id, concept_id, Observation.correct_check())


def describe_update(update: MasteryUpdate, student_id: str) -> str:
    """One line for logs and tool results."""
    obs = update.observation
    what = "correct Quick Check" if obs.kind == "correct" else f"misconception ({obs.severity.value})"
    prior = "none" if update.prior is None else f"{update.prior:.3f}"
    line = (f"{update.policy}: {what} on {update.concept_id!r} for {student_id!r}: "
            f"{prior} -> {update.new_score:.3f}")
    lowered = [c for c in update.propagated if c.after < c.before]
    if lowered:
        line += "; dependents lowered: " + ", ".join(f"{c.concept_id} {c.before:.3f}->{c.after:.3f}" for c in lowered)
    return line
