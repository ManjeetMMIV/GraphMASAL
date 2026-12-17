"""Course analytics as pure functions over rows already read from Neo4j and MongoDB.

Scope rules:
- A course's concepts are the curriculum concepts of its domains plus the concepts extracted from its
  ingested materials (``Concept.source_document`` in the course's KG document ids).
- Mastery averages count only those concepts (a concept with no ``HAS_MASTERY_OF`` edge counts as 0).
- A chat turn belongs to the course when its chat is tagged with the course, or when the turn's
  ``affected_concepts`` (ids or names) include a course concept.
- A "doubt" is a turn logged with ``misconception == 1``.

Thresholds (unchanged from the old console): mastered >= 0.8; a student needs attention below 40% or
with 3+ doubts, and is excelling at 75%+.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

MASTERED = 0.8
STRUGGLING = 0.5
ATTENTION_PCT = 40
EXCELLING_PCT = 75
ATTENTION_DOUBTS = 3
ACTIVE_DAYS = 7
RECENT_LIMIT = 10


def course_concepts(concept_rows: Iterable[Mapping[str, Any]], domains: Sequence[str],
                    material_doc_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    domains, docs = set(domains or []), set(material_doc_ids or [])
    out: Dict[str, Dict[str, Any]] = {}
    for r in concept_rows:
        cid = r.get("id")
        if not cid:
            continue
        from_domain = r.get("domain") is not None and r.get("domain") in domains
        from_material = r.get("source_document") is not None and r.get("source_document") in docs
        if from_domain or from_material:
            out[cid] = {"name": r.get("name") or cid,
                        "domain": r.get("domain") or "Course material",
                        "desc": r.get("desc") or ""}
    return out


def _concept_keys(concepts: Mapping[str, Mapping[str, Any]]) -> set:
    keys = set()
    for cid, c in concepts.items():
        keys.add(str(cid).lower())
        if c.get("name"):
            keys.add(str(c["name"]).lower())
    return keys


def course_turns(turns: Iterable[Mapping[str, Any]], course_id: str,
                 session_course: Mapping[str, Optional[str]],
                 concepts: Mapping[str, Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Turns that belong to the course (tagged chat, or touching a course concept)."""
    keys = _concept_keys(concepts)
    out = []
    for t in turns:
        if session_course.get(t.get("session_id")) == course_id:
            out.append(t)
            continue
        affected = {str(a).lower() for a in (t.get("affected_concepts") or [])}
        if affected & keys:
            out.append(t)
    return out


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


def student_status(mastery_pct: int, doubts: int) -> Dict[str, str]:
    if mastery_pct < ATTENTION_PCT or doubts >= ATTENTION_DOUBTS:
        return {"status": "Needs Attention", "status_color": "red"}
    if mastery_pct >= EXCELLING_PCT:
        return {"status": "Excelling", "status_color": "emerald"}
    return {"status": "On Track", "status_color": "amber"}


def _avg_pct(scores: Mapping[str, float], concepts: Mapping[str, Any]) -> int:
    if not concepts:
        return 0
    return round(100 * sum(float(scores.get(cid, 0.0) or 0.0) for cid in concepts) / len(concepts))


def _clean_turn(t: Mapping[str, Any]) -> Dict[str, Any]:
    keep = ("session_id", "student_id", "timestamp", "user_input", "final_response", "affected_concepts",
            "misconception", "topic")
    return {k: t.get(k) for k in keep}


def class_analytics(*, course: Mapping[str, Any], student_ids: Sequence[str],
                    concepts: Mapping[str, Mapping[str, Any]],
                    mastery: Mapping[str, Mapping[str, float]],
                    sessions: Iterable[Mapping[str, Any]],
                    turns: Iterable[Mapping[str, Any]],
                    now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    course_id = course["course_id"]
    sessions = list(sessions)
    session_course = {s.get("session_id"): s.get("course_id") for s in sessions}
    cturns = course_turns(turns, course_id, session_course, concepts)
    active_since = now - timedelta(days=ACTIVE_DAYS)

    doubts: Dict[str, int] = {}
    last_seen: Dict[str, datetime] = {}
    for t in cturns:
        sid = t.get("student_id")
        if t.get("misconception") == 1:
            doubts[sid] = doubts.get(sid, 0) + 1
        ts = _parse_ts(t.get("timestamp"))
        if ts and (sid not in last_seen or ts > last_seen[sid]):
            last_seen[sid] = ts
    tagged_sessions: Dict[str, int] = {}
    for s in sessions:
        if s.get("course_id") == course_id:
            tagged_sessions[s.get("student_id")] = tagged_sessions.get(s.get("student_id"), 0) + 1

    roster = []
    for sid in student_ids:
        scores = mastery.get(sid, {})
        in_course = {cid: float(scores.get(cid, 0.0) or 0.0) for cid in concepts}
        pct = _avg_pct(in_course, concepts)
        mastered = sum(1 for v in in_course.values() if v >= MASTERED)
        learning = sum(1 for v in in_course.values() if 0.0 < v < MASTERED)
        seen = last_seen.get(sid)
        roster.append({
            "student_id": sid,
            "mastery_rate": pct,
            "strong_count": mastered,
            "weak_count": learning,
            "unstarted_count": len(concepts) - mastered - learning,
            "doubts_count": doubts.get(sid, 0),
            "sessions_count": tagged_sessions.get(sid, 0),
            "last_active": seen.isoformat() if seen else None,
            **student_status(pct, doubts.get(sid, 0)),
        })
    roster.sort(key=lambda r: (r["mastery_rate"], r["student_id"]))

    concept_rows = []
    for cid, c in concepts.items():
        scores = [float(mastery.get(sid, {}).get(cid, 0.0) or 0.0) for sid in student_ids]
        n = len(scores)
        concept_rows.append({
            "concept_id": cid,
            "name": c["name"],
            "domain": c["domain"],
            "avg_mastery": round(100 * sum(scores) / n) if n else 0,
            "mastered_students": sum(1 for v in scores if v >= MASTERED),
            "struggling_students": sum(1 for v in scores if 0.0 < v < STRUGGLING),
            "not_started_students": sum(1 for v in scores if v == 0.0),
        })
    concept_rows.sort(key=lambda r: (r["avg_mastery"], r["name"]))

    recent_doubts = sorted((t for t in cturns if t.get("misconception") == 1),
                           key=lambda t: str(t.get("timestamp") or ""), reverse=True)[:RECENT_LIMIT]

    n_students = len(student_ids)
    return {
        "course_id": course_id,
        "total_students": n_students,
        "total_concepts": len(concepts),
        "class_avg_mastery": round(sum(r["mastery_rate"] for r in roster) / n_students) if n_students else 0,
        "total_doubts": sum(doubts.get(sid, 0) for sid in student_ids),
        "at_risk_count": sum(1 for r in roster if r["status"] == "Needs Attention"),
        "active_students": sum(1 for sid in student_ids if last_seen.get(sid) and last_seen[sid] >= active_since),
        "students": roster,
        "concept_analytics": concept_rows,
        "recent_class_doubts": [_clean_turn(t) for t in recent_doubts],
    }


def student_profile(*, course: Mapping[str, Any], student_id: str,
                    concepts: Mapping[str, Mapping[str, Any]],
                    scores: Mapping[str, float],
                    sessions: Iterable[Mapping[str, Any]],
                    turns: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """One student within one course. ``sessions``/``turns`` are that student's."""
    course_id = course["course_id"]
    sessions = [s for s in sessions if s.get("student_id") == student_id]
    session_course = {s.get("session_id"): s.get("course_id") for s in sessions}
    cturns = course_turns([t for t in turns if t.get("student_id") == student_id], course_id,
                          session_course, concepts)
    cturns = sorted(cturns, key=lambda t: str(t.get("timestamp") or ""), reverse=True)

    strong, weak, unstarted = [], [], []
    for cid, c in sorted(concepts.items(), key=lambda kv: kv[1]["name"].lower()):
        m = float(scores.get(cid, 0.0) or 0.0)
        row = {"id": cid, "name": c["name"], "domain": c["domain"], "desc": c.get("desc", ""),
               "mastery": m, "mastery_pct": round(100 * m)}
        (strong if m >= MASTERED else weak if m > 0.0 else unstarted).append(row)

    names = {cid: c["name"] for cid, c in concepts.items()}
    course_sessions = []
    for s in sessions:
        if s.get("course_id") != course_id:
            continue
        course_sessions.append({
            "session_id": s.get("session_id"),
            "topic": s.get("topic") or "",
            "created_at": s.get("created_at"),
            "updated_at": s.get("updated_at"),
            "turn_count": sum(1 for t in cturns if t.get("session_id") == s.get("session_id")),
            "active_plan_names": [names.get(cid, cid) for cid in (s.get("active_plan") or [])],
        })
    course_sessions.sort(key=lambda s: str(s.get("updated_at") or s.get("created_at") or ""), reverse=True)

    doubts = [_clean_turn(t) for t in cturns if t.get("misconception") == 1]
    pct = _avg_pct(scores, concepts)
    return {
        "course_id": course_id,
        "student_id": student_id,
        "mastery_rate": pct,
        "total_concepts": len(concepts),
        **student_status(pct, len(doubts)),
        "sessions": course_sessions,
        "doubts": doubts,
        "recent_activity": [_clean_turn(t) for t in cturns[:RECENT_LIMIT]],
        "mastery_profile": {"strong_topics": strong, "weak_topics": weak, "unstarted_topics": unstarted},
    }
