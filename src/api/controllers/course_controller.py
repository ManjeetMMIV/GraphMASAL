"""Student side of courses: join with a code, list and leave courses, download materials, and tag a chat
with a course. The student is always the signed-in user."""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel

from src.api.controllers.teacher_controller import download_response, list_materials_logic
from src.courses import access, store

MAX_CODE_CHARS = 32


class JoinRequest(BaseModel):
    code: str


class SessionCourseRequest(BaseModel):
    course_id: Optional[str] = None


def _student_card(course: dict) -> dict:
    keep = ("course_id", "name", "description", "teacher_id", "domains", "created_at")
    return {k: course.get(k) for k in keep}


def my_courses_logic(student_id: str):
    return {"courses": [_student_card(c) for c in store.get_courses(store.student_course_ids(student_id))]}


def join_logic(student_id: str, req: JoinRequest):
    code = store.normalize_join_code(req.code)
    if not code or len(code) > MAX_CODE_CHARS:
        raise HTTPException(status_code=422, detail="Enter a course code")
    course = store.find_course_by_code(code)
    if not course:
        raise HTTPException(status_code=404, detail="No course has this code")
    newly = store.enroll(course["course_id"], student_id)
    return {"status": "joined" if newly else "already_enrolled", "course": _student_card(course)}


def leave_logic(student_id: str, course_id: str):
    access.enrolled_course(course_id, student_id)
    store.unenroll(course_id, student_id)
    return {"status": "ok", "course_id": course_id}


def course_detail_logic(student_id: str, course_id: str):
    course = access.enrolled_course(course_id, student_id)
    return {"course": _student_card(course), **list_materials_logic(course_id)}


def download_logic(student_id: str, course_id: str, material_id: str):
    access.enrolled_course(course_id, student_id)
    return download_response(course_id, material_id)


def set_session_course_logic(session_id: str, req: SessionCourseRequest, current_user: dict):
    from src.api.controllers.sessions_controller import owned_session

    info = owned_session(session_id, current_user)
    if req.course_id is not None:
        access.enrolled_course(req.course_id, info["student_id"])
    if not store.set_session_course(session_id, req.course_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "ok", "session_id": session_id, "course_id": req.course_id}
