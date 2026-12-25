"""Teacher-dashboard analytics: pure functions over rows already read from Neo4j and MongoDB.

Simple estimates that hold whatever PDF a student learns from (user decision, 2026-12-25; the old version
counted only the exact concept ids of the course's own PDF, so a student who studied a re-uploaded copy
showed 0%):

- A course counts everything its enrolled students study. Concepts are grouped by name (``concept_key``)
  across documents, so one topic in two students' PDFs, or in two copies of one PDF, is one concept. When a
  student has both, the most recently updated mastery edge wins.
- Per student: a concept with a mastery edge is started. It is mastered at >= 0.8, learning at 0.5-0.8 and
  struggling below 0.5. The average covers started concepts only (an untouched concept is not a zero).
- A doubt is a turn where the Diagnoser recorded a misconception or the Quick Check grader marked the answer
  wrong. Wrong answers are not written to mastery, so this is the only place a teacher sees them.
- Status: Not started (no mastery, no turns); Needs Attention (a struggling concept, or 3+ doubts on a
  concept not mastered yet); Excelling (3+ mastered, nothing struggling, average 75%+); else On Track.
  There is no time window: a flag clears once the concept is mastered.
- With 2+ students, the class concept list keeps the concepts that 2+ students study.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from src.mastery.tracker import MASTERY_THRESHOLD as MASTERED

STRUGGLING = 0.5
EXCELLING_PCT = 75
EXCELLING_MIN_MASTERED = 3
ATTENTION_DOUBTS = 3
COMMON_MIN_STUDENTS = 2
RECENT_LIMIT = 10
PROFILE_CHATS = 20
CONCEPT_ID_SEPARATOR = "::"   # src.ingestion.pdf_pipeline.CONCEPT_ID_SEPARATOR (not imported: heavy module)

NOT_STARTED = {"status": "Not started", "status_color": "slate"}
NEEDS_ATTENTION = {"status": "Needs Attention", "status_color": "red"}
EXCELLING = {"status": "Excelling", "status_color": "emerald"}
ON_TRACK = {"status": "On Track", "status_color": "amber"}
_STATUS_ORDER = {"Needs Attention": 0, "On Track": 1, "Excelling": 2, "Not started": 3}


# --------------------------------------------------------------------------- #
# Concepts by name
# --------------------------------------------------------------------------- #

def concept_key(text: Any) -> str:
    """Lowercase, every run of non-alphanumerics one space: 'Quantum  Bits' == 'quantum-bits'."""
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def fallback_name(concept_id: Any) -> str:
    """A readable name for an id whose concept is gone: its slug after ``::`` ('Quantum algorithms')."""
    words = concept_key(str(concept_id or "").rsplit(CONCEPT_ID_SEPARATOR, 1)[-1])
    return words.capitalize() if words else str(concept_id or "")


def _name(concept_id: Any, names: Mapping[str, str]) -> str:
    return names.get(concept_id) or fallback_name(concept_id)


def student_mastery(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """``{student_id: {concept_key: {"name", "score"}}}`` from mastery edges; the latest edge wins a name."""
    latest: Dict[Tuple[Any, str], Tuple[str, str, float]] = {}
    for r in rows:
        name = r.get("name") or fallback_name(r.get("concept_id"))
        key = concept_key(name)
        if not key:
            continue
        stamp = str(r.get("updated_at") or "")
        slot = (r.get("student_id"), key)
        if slot not in latest or stamp > latest[slot][0]:
            latest[slot] = (stamp, name, float(r.get("score") or 0.0))
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for (sid, key), (_, name, score) in latest.items():
        out.setdefault(sid, {})[key] = {"name": name, "score": score}
    return out


# --------------------------------------------------------------------------- #
# Doubts and turns
# --------------------------------------------------------------------------- #

def _parse_ts(ts: Any) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if isinstance(ts, str) and ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _newest_first(turns: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return sorted(turns, key=lambda t: str(t.get("timestamp") or ""), reverse=True)


def doubt_of(turn: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """``{"kind", "concept_ids"}`` when the turn is a doubt (one per turn), else None."""
    grade = (turn.get("turn_meta") or {}).get("check_grade") or {}
    misconception = turn.get("misconception") == 1
    wrong = bool(grade.get("answered_check")) and grade.get("correct") is False
    if not (misconception or wrong):
        return None
    ids = list(turn.get("affected_concepts") or []) if misconception else []
    if wrong and grade.get("concept_id"):
        ids.append(grade["concept_id"])
    return {"kind": "misconception" if misconception else "wrong_answer", "concept_ids": list(dict.fromkeys(ids))}


def _doubt_tally(turns: Iterable[Mapping[str, Any]], names: Mapping[str, str]
                 ) -> Tuple[int, Dict[str, int], Dict[str, str]]:
    """(doubt turns, ``{concept_key: doubts}``, ``{concept_key: display name}``); a turn counts once per concept."""
    total, per_key, label = 0, {}, {}
    for t in turns:
        d = doubt_of(t)
        if not d:
            continue
        total += 1
        seen = set()
        for cid in d["concept_ids"]:
            name = _name(cid, names)
            key = concept_key(name)
            if key and key not in seen:
                seen.add(key)
                per_key[key] = per_key.get(key, 0) + 1
                label.setdefault(key, name)
    return total, per_key, label


def _clean_turn(t: Mapping[str, Any], names: Mapping[str, str], with_response: bool = False) -> Dict[str, Any]:
    out = {k: t.get(k) for k in ("session_id", "student_id", "timestamp", "user_input", "topic")}
    if with_response:
        out["final_response"] = t.get("final_response")
    doubt = doubt_of(t)
    out["doubt_kind"] = doubt["kind"] if doubt else None
    out["concepts"] = [_name(c, names) for c in doubt["concept_ids"]] if doubt else []
    return out


# --------------------------------------------------------------------------- #
# Students
# --------------------------------------------------------------------------- #

def _avg_pct(scores: Iterable[float]) -> int:
    scores = list(scores)
    return round(100 * sum(scores) / len(scores)) if scores else 0


def student_status(scores: Mapping[str, float], doubts_by_key: Mapping[str, int],
                   has_turns: bool) -> Dict[str, Any]:
    """Status, colour and the concept keys behind a Needs Attention flag (``attention_keys``)."""
    if not scores and not has_turns:
        return {**NOT_STARTED, "attention_keys": []}
    attention = [k for k, v in scores.items() if v < STRUGGLING]
    attention += [k for k, n in doubts_by_key.items()
                  if n >= ATTENTION_DOUBTS and scores.get(k, 0.0) < MASTERED and k not in attention]
    if attention:
        return {**NEEDS_ATTENTION, "attention_keys": attention}
    mastered = sum(1 for v in scores.values() if v >= MASTERED)
    if mastered >= EXCELLING_MIN_MASTERED and _avg_pct(scores.values()) >= EXCELLING_PCT:
        return {**EXCELLING, "attention_keys": []}
    return {**ON_TRACK, "attention_keys": []}


def _student_summary(sid: str, concepts: Mapping[str, Mapping[str, Any]], turns: Sequence[Mapping[str, Any]],
                     n_chats: int, names: Mapping[str, str]) -> Tuple[Dict[str, Any], Dict[str, int], Dict[str, str]]:
    """(the student's row, ``{concept_key: doubts}``, ``{concept_key: display name}``)."""
    scores = {k: c["score"] for k, c in concepts.items()}
    n_doubts, doubts_by_key, label = _doubt_tally(turns, names)
    label.update({k: c["name"] for k, c in concepts.items()})
    stamps = [ts for ts in (_parse_ts(t.get("timestamp")) for t in turns) if ts]
    status = student_status(scores, doubts_by_key, bool(turns))
    row = {
        "student_id": sid,
        "mastery_rate": _avg_pct(scores.values()),
        "started_count": len(scores),
        "mastered_count": sum(1 for v in scores.values() if v >= MASTERED),
        "learning_count": sum(1 for v in scores.values() if STRUGGLING <= v < MASTERED),
        "struggling_count": sum(1 for v in scores.values() if v < STRUGGLING),
        "doubts_count": n_doubts,
        "sessions_count": n_chats,
        "last_active": max(stamps).isoformat() if stamps else None,
        "status": status["status"],
        "status_color": status["status_color"],
        "attention_concepts": [label[k] for k in status["attention_keys"]],
    }
    return row, doubts_by_key, label


def _by_student(rows: Iterable[Mapping[str, Any]], student_ids: Sequence[str]) -> Dict[str, List[Mapping[str, Any]]]:
    out: Dict[str, List[Mapping[str, Any]]] = {sid: [] for sid in student_ids}
    for r in rows:
        if r.get("student_id") in out:
            out[r["student_id"]].append(r)
    return out


# --------------------------------------------------------------------------- #
# Class view
# --------------------------------------------------------------------------- #

def class_analytics(*, course: Mapping[str, Any], student_ids: Sequence[str],
                    mastery_rows: Iterable[Mapping[str, Any]], names: Mapping[str, str],
                    sessions: Iterable[Mapping[str, Any]], turns: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    mastery = student_mastery(mastery_rows)
    turns_by = _by_student(turns, student_ids)
    chats_by = _by_student(sessions, student_ids)

    roster, stats = [], {}
    for sid in student_ids:
        concepts = mastery.get(sid, {})
        row, doubts_by_key, label = _student_summary(sid, concepts, turns_by[sid], len(chats_by[sid]), names)
        roster.append(row)
        for key in set(concepts) | set(doubts_by_key):
            s = stats.setdefault(key, {"name": label[key], "students": 0, "scores": [], "doubts": 0})
            s["students"] += 1
            s["doubts"] += doubts_by_key.get(key, 0)
            if key in concepts:
                s["scores"].append(concepts[key]["score"])
    roster.sort(key=lambda r: (_STATUS_ORDER.get(r["status"], 9), r["mastery_rate"], r["student_id"]))

    n_students = len(student_ids)
    concept_rows = [{
        "key": key,
        "name": s["name"],
        "students": s["students"],
        "mastered_students": sum(1 for v in s["scores"] if v >= MASTERED),
        "struggling_students": sum(1 for v in s["scores"] if v < STRUGGLING),
        "doubts": s["doubts"],
        "avg_mastery": _avg_pct(s["scores"]) if s["scores"] else None,
    } for key, s in stats.items()]
    if n_students >= COMMON_MIN_STUDENTS:
        concept_rows = [c for c in concept_rows if c["students"] >= COMMON_MIN_STUDENTS]
    concept_rows.sort(key=lambda c: (-c["struggling_students"], -c["doubts"], -c["students"],
                                     c["avg_mastery"] if c["avg_mastery"] is not None else 101, c["name"].lower()))

    doubt_turns = [t for sid in student_ids for t in turns_by[sid] if doubt_of(t)]
    started = [r["mastery_rate"] for r in roster if r["started_count"]]
    return {
        "course_id": course["course_id"],
        "total_students": n_students,
        "concepts_studied": len(stats),
        "class_avg_mastery": round(sum(started) / len(started)) if started else 0,
        "total_doubts": sum(r["doubts_count"] for r in roster),
        "at_risk_count": sum(1 for r in roster if r["status"] == NEEDS_ATTENTION["status"]),
        "common_only": n_students >= COMMON_MIN_STUDENTS,
        "students": roster,
        "concept_analytics": concept_rows,
        "recent_class_doubts": [_clean_turn(t, names) for t in _newest_first(doubt_turns)[:RECENT_LIMIT]],
    }


# --------------------------------------------------------------------------- #
# One student
# --------------------------------------------------------------------------- #

def student_profile(*, course: Mapping[str, Any], student_id: str,
                    mastery_rows: Iterable[Mapping[str, Any]], names: Mapping[str, str],
                    sessions: Iterable[Mapping[str, Any]], turns: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """One student; rows of other students are ignored."""
    concepts = student_mastery(r for r in mastery_rows if r.get("student_id") == student_id).get(student_id, {})
    turns = _newest_first(t for t in turns if t.get("student_id") == student_id)
    sessions = [s for s in sessions if s.get("student_id") == student_id]
    summary = _student_summary(student_id, concepts, turns, len(sessions), names)[0]

    mastered, learning, struggling = [], [], []
    for c in sorted(concepts.values(), key=lambda c: c["name"].lower()):
        row = {"name": c["name"], "mastery": c["score"], "mastery_pct": round(100 * c["score"])}
        (mastered if c["score"] >= MASTERED else learning if c["score"] >= STRUGGLING else struggling).append(row)
    struggling.sort(key=lambda r: r["mastery"])

    turn_counts: Dict[Any, int] = {}
    for t in turns:
        turn_counts[t.get("session_id")] = turn_counts.get(t.get("session_id"), 0) + 1
    chats = sorted(sessions, key=lambda s: str(s.get("updated_at") or s.get("created_at") or ""), reverse=True)
    return {
        "course_id": course["course_id"],
        **summary,
        "sessions": [{
            "session_id": s.get("session_id"),
            "topic": s.get("topic") or "",
            "created_at": s.get("created_at"),
            "updated_at": s.get("updated_at"),
            "turn_count": turn_counts.get(s.get("session_id"), 0),
            "active_plan_names": [_name(cid, names) for cid in (s.get("active_plan") or [])],
        } for s in chats[:PROFILE_CHATS]],
        "doubts": [_clean_turn(t, names, with_response=True) for t in turns if doubt_of(t)],
        "recent_activity": [_clean_turn(t, names, with_response=True) for t in turns[:RECENT_LIMIT]],
        "mastery_profile": {"mastered": mastered, "learning": learning, "struggling": struggling},
    }


def referenced_concept_ids(sessions: Iterable[Mapping[str, Any]], turns: Iterable[Mapping[str, Any]]) -> List[str]:
    """Concept ids that plans and doubts mention, whose names the dashboard needs."""
    ids: List[str] = []
    for s in sessions:
        ids.extend(s.get("active_plan") or [])
    for t in turns:
        d = doubt_of(t)
        if d:
            ids.extend(d["concept_ids"])
    return list(dict.fromkeys(i for i in ids if i))
