"""MongoDB storage for courses, enrollments and course materials (metadata + GridFS file bytes).

Every function reads the database through ``_db()`` so tests can swap in an in-memory fake.
"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

# No 0/O, 1/I/L: codes are read aloud and typed by hand.
JOIN_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
JOIN_CODE_LENGTH = 6
GRIDFS_BUCKET = "course_files"

_NO_ID = {"_id": 0}


def _db():
    from src.storage.qa_store import get_db

    return get_db()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_join_code(choice=secrets.choice) -> str:
    return "".join(choice(JOIN_CODE_ALPHABET) for _ in range(JOIN_CODE_LENGTH))


def normalize_join_code(code: str) -> str:
    return "".join((code or "").split()).upper()


def init_indexes(db=None) -> None:
    db = db if db is not None else _db()
    db.courses.create_index("course_id", unique=True)
    db.courses.create_index("join_code", unique=True)
    db.courses.create_index("teacher_id")
    db.enrollments.create_index([("course_id", 1), ("student_id", 1)], unique=True)
    db.enrollments.create_index("student_id")
    db.course_materials.create_index("material_id", unique=True)
    db.course_materials.create_index("course_id")
    db.sessions.create_index("course_id")


# --------------------------------------------------------------------------- #
# Courses
# --------------------------------------------------------------------------- #

def _unused_join_code(attempts: int = 20) -> str:
    courses = _db().courses
    for _ in range(attempts):
        code = new_join_code()
        if courses.find_one({"join_code": code}) is None:
            return code
    raise RuntimeError("could not find an unused join code")


def create_course(*, teacher_id: str, name: str, description: str = "", domains: Iterable[str] = ()) -> Dict[str, Any]:
    doc = {
        "course_id": str(uuid.uuid4()),
        "teacher_id": teacher_id,
        "name": name,
        "description": description,
        "domains": list(domains),
        "join_code": _unused_join_code(),
        "created_at": _now(),
        "updated_at": _now(),
    }
    _db().courses.insert_one(doc)
    doc.pop("_id", None)
    return doc


def get_course(course_id: str) -> Optional[Dict[str, Any]]:
    return _db().courses.find_one({"course_id": course_id}, _NO_ID)


def find_course_by_code(code: str) -> Optional[Dict[str, Any]]:
    return _db().courses.find_one({"join_code": normalize_join_code(code)}, _NO_ID)


def list_teacher_courses(teacher_id: str) -> List[Dict[str, Any]]:
    return list(_db().courses.find({"teacher_id": teacher_id}, _NO_ID).sort("created_at", -1))


def get_courses(course_ids: Iterable[str]) -> List[Dict[str, Any]]:
    ids = list(course_ids)
    if not ids:
        return []
    return list(_db().courses.find({"course_id": {"$in": ids}}, _NO_ID).sort("created_at", -1))


def update_course(course_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if fields:
        _db().courses.update_one({"course_id": course_id}, {"$set": {**fields, "updated_at": _now()}})
    return get_course(course_id)


def regenerate_join_code(course_id: str) -> Optional[Dict[str, Any]]:
    return update_course(course_id, {"join_code": _unused_join_code()})


def delete_course(course_id: str) -> None:
    """Remove the course, its enrollments and its material records, and untag chats.
    (File bytes and KG links are removed by ``materials.delete_material`` first.)"""
    db = _db()
    db.course_materials.delete_many({"course_id": course_id})
    db.enrollments.delete_many({"course_id": course_id})
    db.sessions.update_many({"course_id": course_id}, {"$set": {"course_id": None}})
    db.courses.delete_one({"course_id": course_id})


# --------------------------------------------------------------------------- #
# Enrollment
# --------------------------------------------------------------------------- #

def enroll(course_id: str, student_id: str) -> bool:
    """True if the student was newly enrolled, False if already enrolled."""
    res = _db().enrollments.update_one(
        {"course_id": course_id, "student_id": student_id},
        {"$setOnInsert": {"course_id": course_id, "student_id": student_id, "joined_at": _now()}},
        upsert=True,
    )
    return res.upserted_id is not None


def unenroll(course_id: str, student_id: str) -> bool:
    db = _db()
    removed = db.enrollments.delete_one({"course_id": course_id, "student_id": student_id}).deleted_count > 0
    if removed:
        db.sessions.update_many({"student_id": student_id, "course_id": course_id}, {"$set": {"course_id": None}})
    return removed


def is_enrolled(course_id: str, student_id: str) -> bool:
    return _db().enrollments.find_one({"course_id": course_id, "student_id": student_id}) is not None


def course_enrollments(course_id: str) -> List[Dict[str, Any]]:
    return list(_db().enrollments.find({"course_id": course_id}, _NO_ID).sort("joined_at", 1))


def course_student_ids(course_id: str) -> List[str]:
    return [e["student_id"] for e in course_enrollments(course_id)]


def student_course_ids(student_id: str) -> List[str]:
    return [e["course_id"] for e in _db().enrollments.find({"student_id": student_id}, _NO_ID)]


def enrollment_counts(course_ids: Iterable[str]) -> Dict[str, int]:
    ids = list(course_ids)
    counts = {cid: 0 for cid in ids}
    if ids:
        for e in _db().enrollments.find({"course_id": {"$in": ids}}, _NO_ID):
            counts[e["course_id"]] = counts.get(e["course_id"], 0) + 1
    return counts


# --------------------------------------------------------------------------- #
# Materials (metadata)
# --------------------------------------------------------------------------- #

def add_material(doc: Dict[str, Any]) -> Dict[str, Any]:
    doc = {"material_id": str(uuid.uuid4()), "uploaded_at": _now(), **doc}
    _db().course_materials.insert_one(doc)
    doc.pop("_id", None)
    return doc


def list_materials(course_id: str) -> List[Dict[str, Any]]:
    return list(_db().course_materials.find({"course_id": course_id}, _NO_ID).sort("uploaded_at", -1))


def get_material(course_id: str, material_id: str) -> Optional[Dict[str, Any]]:
    return _db().course_materials.find_one({"course_id": course_id, "material_id": material_id}, _NO_ID)


def update_material(material_id: str, fields: Dict[str, Any]) -> None:
    _db().course_materials.update_one({"material_id": material_id}, {"$set": fields})


def fail_unfinished_ingests(statuses: List[str], error: str) -> int:
    """Mark every PDF material whose ``ingest_status`` is in ``statuses`` as failed; returns how many."""
    res = _db().course_materials.update_many(
        {"content_type": "application/pdf", "ingest_status": {"$in": list(statuses)}},
        {"$set": {"ingest_status": "failed", "ingest_error": error}},
    )
    return res.matched_count


def delete_material_record(material_id: str) -> None:
    _db().course_materials.delete_one({"material_id": material_id})


def material_document_ids(course_id: str) -> List[str]:
    """Knowledge-graph document ids of the course's ingested PDFs."""
    return [m["kg_document_id"] for m in _db().course_materials.find({"course_id": course_id}, _NO_ID)
            if m.get("kg_document_id")]


# --------------------------------------------------------------------------- #
# File bytes (GridFS)
# --------------------------------------------------------------------------- #

def _bucket():
    import gridfs

    return gridfs.GridFSBucket(_db(), bucket_name=GRIDFS_BUCKET)


def put_file(file_name: str, data: bytes, content_type: str) -> Any:
    return _bucket().upload_from_stream(file_name, data, metadata={"content_type": content_type})


def read_file(gridfs_id: Any) -> bytes:
    with _bucket().open_download_stream(gridfs_id) as stream:
        return stream.read()


def delete_file(gridfs_id: Any) -> None:
    import gridfs

    try:
        _bucket().delete(gridfs_id)
    except gridfs.errors.NoFile:
        pass


# --------------------------------------------------------------------------- #
# Sessions tagged with a course
# --------------------------------------------------------------------------- #

_SESSION_FIELDS = {"_id": 0, "session_id": 1, "student_id": 1, "course_id": 1, "topic": 1, "created_at": 1,
                   "updated_at": 1, "active_plan": 1}
# The Quick Check grader's verdict (``turn_meta.check_grade``): a wrong answer counts as a doubt on the dashboard.
_TURN_FIELDS = {"_id": 0, "session_id": 1, "student_id": 1, "timestamp": 1, "user_input": 1,
                "affected_concepts": 1, "misconception": 1, "topic": 1,
                "turn_meta.check_grade.answered_check": 1, "turn_meta.check_grade.correct": 1,
                "turn_meta.check_grade.concept_id": 1}


def sessions_for(student_ids: Iterable[str]) -> List[Dict[str, Any]]:
    ids = list(student_ids)
    return list(_db().sessions.find({"student_id": {"$in": ids}}, _SESSION_FIELDS)) if ids else []


def turns_for(student_ids: Iterable[str], with_responses: bool = False) -> List[Dict[str, Any]]:
    """The students' chat turns. The tutor's reply text is read only when asked (the student profile shows
    it; the class overview does not)."""
    ids = list(student_ids)
    if not ids:
        return []
    fields = {**_TURN_FIELDS, "final_response": 1} if with_responses else _TURN_FIELDS
    return list(_db().qa_sessions.find({"student_id": {"$in": ids}}, fields))


def set_session_course(session_id: str, course_id: Optional[str]) -> bool:
    res = _db().sessions.update_one({"session_id": session_id},
                                    {"$set": {"course_id": course_id, "updated_at": _now()}})
    return res.matched_count == 1
