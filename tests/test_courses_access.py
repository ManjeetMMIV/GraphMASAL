"""Access guards: a teacher only sees their own courses and the students enrolled in them; a student only
sees courses they are enrolled in."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

import fake_mongo
from src.courses import access, store


@pytest.fixture
def course(monkeypatch):
    fake_mongo.install(monkeypatch)
    c = store.create_course(teacher_id="prof", name="Networks")
    store.enroll(c["course_id"], "alice")
    return c


def _status(fn, *args):
    with pytest.raises(HTTPException) as e:
        fn(*args)
    return e.value.status_code


def test_a_teacher_sees_only_their_own_course(course):
    assert access.own_course(course["course_id"], "prof")["name"] == "Networks"
    assert _status(access.own_course, course["course_id"], "other-prof") == 404
    assert _status(access.own_course, "missing", "prof") == 404


def test_a_teacher_sees_only_enrolled_students(course):
    assert access.course_student(course, "alice") == "alice"
    assert _status(access.course_student, course, "bob") == 403


def test_a_student_sees_only_courses_they_joined(course):
    assert access.enrolled_course(course["course_id"], "alice")["course_id"] == course["course_id"]
    assert _status(access.enrolled_course, course["course_id"], "bob") == 403
    assert _status(access.enrolled_course, "missing", "alice") == 404


@pytest.mark.parametrize("user,role,ok", [
    ({"user_id": "prof", "role": "teacher"}, "teacher", True),
    ({"user_id": "alice", "role": "student"}, "teacher", False),
])
def test_signed_in_role(user, role, ok):
    if ok:
        assert access.signed_in(user, role) == "prof"
    else:
        with pytest.raises(HTTPException) as e:
            access.signed_in(user, role)
        assert e.value.status_code == 403
