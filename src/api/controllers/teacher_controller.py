"""Teacher console: courses, their students, materials and the analytics of the course's students.

The teacher is always the signed-in user (``teacher_id`` comes from the token); a course of another
teacher is a 404 and a student outside the course is a 403 (KNOWN_DATA_ISSUES S2, teacher routes).
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, field_validator

from src.courses import access, analytics, graph, materials, store

MAX_NAME_CHARS = 120
MAX_DESCRIPTION_CHARS = 2000
MAX_DOMAINS = 20


def _clean_name(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    v = " ".join(v.split())
    if not v:
        raise ValueError("name is required")
    if len(v) > MAX_NAME_CHARS:
        raise ValueError(f"name must be at most {MAX_NAME_CHARS} characters")
    return v


def _clean_description(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    v = v.strip()
    if len(v) > MAX_DESCRIPTION_CHARS:
        raise ValueError(f"description must be at most {MAX_DESCRIPTION_CHARS} characters")
    return v


def _clean_domains(v: Optional[List[str]]) -> Optional[List[str]]:
    if v is None:
        return None
    out = list(dict.fromkeys(d.strip() for d in v if d and d.strip()))
    if len(out) > MAX_DOMAINS:
        raise ValueError(f"at most {MAX_DOMAINS} domains")
    return out


class CourseCreate(BaseModel):
    name: str
    description: str = ""
    domains: List[str] = []

    _n = field_validator("name")(classmethod(lambda cls, v: _clean_name(v)))
    _d = field_validator("description")(classmethod(lambda cls, v: _clean_description(v)))
    _c = field_validator("domains")(classmethod(lambda cls, v: _clean_domains(v)))


class CourseUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    domains: Optional[List[str]] = None
    regenerate_code: bool = False

    _n = field_validator("name")(classmethod(lambda cls, v: _clean_name(v)))
    _d = field_validator("description")(classmethod(lambda cls, v: _clean_description(v)))
    _c = field_validator("domains")(classmethod(lambda cls, v: _clean_domains(v)))


def _check_domains(domains: List[str]) -> None:
    """422 for a domain the knowledge graph does not have."""
    if not domains:
        return
    conn = graph.connect()
    try:
        known = set(graph.domains(conn))
    finally:
        conn.close()
    unknown = sorted(set(domains) - known)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown domain(s): {', '.join(unknown)}")


def _course_card(course: dict, students: int, n_materials: int) -> dict:
    return {**course, "student_count": students, "material_count": n_materials}


# --------------------------------------------------------------------------- #
# Courses
# --------------------------------------------------------------------------- #

def domains_logic():
    conn = graph.connect()
    try:
        return {"domains": graph.domains(conn)}
    finally:
        conn.close()


def list_courses_logic(teacher_id: str):
    courses = store.list_teacher_courses(teacher_id)
    counts = store.enrollment_counts(c["course_id"] for c in courses)
    return {"courses": [_course_card(c, counts.get(c["course_id"], 0), len(store.list_materials(c["course_id"])))
                        for c in courses]}


def create_course_logic(teacher_id: str, req: CourseCreate):
    _check_domains(req.domains)
    course = store.create_course(teacher_id=teacher_id, name=req.name, description=req.description,
                                 domains=req.domains)
    return _course_card(course, 0, 0)


def get_course_logic(teacher_id: str, course_id: str):
    course = access.own_course(course_id, teacher_id)
    return _course_card(course, len(store.course_student_ids(course_id)), len(store.list_materials(course_id)))


def update_course_logic(teacher_id: str, course_id: str, req: CourseUpdate):
    access.own_course(course_id, teacher_id)
    fields = {k: v for k, v in (("name", req.name), ("description", req.description), ("domains", req.domains))
              if v is not None}
    if "domains" in fields:
        _check_domains(fields["domains"])
    store.update_course(course_id, fields)
    if req.regenerate_code:
        store.regenerate_join_code(course_id)
    return get_course_logic(teacher_id, course_id)


def delete_course_logic(teacher_id: str, course_id: str):
    access.own_course(course_id, teacher_id)
    removed = [materials.delete_material(course_id, m) for m in store.list_materials(course_id)]
    conn = graph.connect()
    try:
        graph.query(conn, graph.Q_DELETE_COURSE_NODE, {"course_id": course_id}, "delete course node")
    finally:
        conn.close()
    store.delete_course(course_id)
    return {"status": "ok", "course_id": course_id, "materials_deleted": len(removed)}


# --------------------------------------------------------------------------- #
# Students and analytics
# --------------------------------------------------------------------------- #

def _graph_reads(student_ids: List[str], sessions: list, turns: list):
    """The students' mastery edges and the names of the concept ids their plans and doubts mention, over the
    dashboard's shared connection (``graph.reader``: not closed here)."""
    conn = graph.reader()
    rows = graph.mastery_rows(conn, student_ids)
    names = graph.concept_names(conn, analytics.referenced_concept_ids(sessions, turns))
    return rows, names


def students_logic(teacher_id: str, course_id: str):
    access.own_course(course_id, teacher_id)
    return {"students": store.course_enrollments(course_id)}


def remove_student_logic(teacher_id: str, course_id: str, student_id: str):
    access.own_course(course_id, teacher_id)
    if not store.unenroll(course_id, student_id):
        raise HTTPException(status_code=404, detail="Student not enrolled")
    return {"status": "ok", "student_id": student_id}


def analytics_logic(teacher_id: str, course_id: str):
    """Everything the course's students study, grouped by concept name (see ``src.courses.analytics``)."""
    course = access.own_course(course_id, teacher_id)
    student_ids = store.course_student_ids(course_id)
    sessions, turns = store.sessions_for(student_ids), store.turns_for(student_ids)
    rows, names = _graph_reads(student_ids, sessions, turns)
    return analytics.class_analytics(course=course, student_ids=student_ids, mastery_rows=rows, names=names,
                                     sessions=sessions, turns=turns)


def student_profile_logic(teacher_id: str, course_id: str, student_id: str):
    course = access.own_course(course_id, teacher_id)
    access.course_student(course, student_id)
    sessions, turns = store.sessions_for([student_id]), store.turns_for([student_id], with_responses=True)
    rows, names = _graph_reads([student_id], sessions, turns)
    return analytics.student_profile(course=course, student_id=student_id, mastery_rows=rows, names=names,
                                     sessions=sessions, turns=turns)


# --------------------------------------------------------------------------- #
# Materials
# --------------------------------------------------------------------------- #

def list_materials_logic(course_id: str):
    return {"materials": [materials.public_material(m) for m in store.list_materials(course_id)]}


def teacher_materials_logic(teacher_id: str, course_id: str):
    access.own_course(course_id, teacher_id)
    return list_materials_logic(course_id)


def upload_material_logic(teacher_id: str, course_id: str, file_name: str, data: bytes, title: str = ""):
    access.own_course(course_id, teacher_id)
    return materials.public_material(materials.store_material(course_id, teacher_id, file_name, data, title))


def delete_material_logic(teacher_id: str, course_id: str, material_id: str):
    access.own_course(course_id, teacher_id)
    m = store.get_material(course_id, material_id)
    if not m:
        raise HTTPException(status_code=404, detail="Material not found")
    return {"status": "ok", **materials.delete_material(course_id, m)}


def download_response(course_id: str, material_id: str) -> Response:
    m = store.get_material(course_id, material_id)
    if not m:
        raise HTTPException(status_code=404, detail="Material not found")
    data = store.read_file(m["gridfs_id"])
    name = m.get("file_name") or "download"
    ascii_name = name.encode("ascii", "ignore").decode().replace('"', "").strip() or "download"
    from urllib.parse import quote

    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
    return Response(content=data, media_type=m.get("content_type") or "application/octet-stream",
                    headers={"Content-Disposition": disposition, "X-Content-Type-Options": "nosniff"})


def teacher_download_logic(teacher_id: str, course_id: str, material_id: str) -> Response:
    access.own_course(course_id, teacher_id)
    return download_response(course_id, material_id)
