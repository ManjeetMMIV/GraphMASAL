"""Who may see what. The acting user always comes from the auth token, never from the URL or body.

- A teacher sees only their own courses (another teacher's course is a 404, like a missing one).
- A teacher sees a student only through a course of theirs the student is enrolled in (403 otherwise).
- A student sees a course's materials only while enrolled (403), and a missing course is a 404.
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import HTTPException

from src.courses import store


def signed_in(current_user: dict, role: str) -> str:
    if current_user.get("role") != role:
        raise HTTPException(status_code=403, detail=f"Only {role}s can do this")
    return current_user["user_id"]


def own_course(course_id: str, teacher_id: str) -> Dict[str, Any]:
    course = store.get_course(course_id)
    if not course or course.get("teacher_id") != teacher_id:
        raise HTTPException(status_code=404, detail="Course not found")
    return course


def enrolled_course(course_id: str, student_id: str) -> Dict[str, Any]:
    course = store.get_course(course_id)
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    if not store.is_enrolled(course_id, student_id):
        raise HTTPException(status_code=403, detail="You are not enrolled in this course")
    return course


def course_student(course: Dict[str, Any], student_id: str) -> str:
    """The student, if enrolled in the (teacher's own) course."""
    if not store.is_enrolled(course["course_id"], student_id):
        raise HTTPException(status_code=403, detail="This student is not enrolled in this course")
    return student_id
