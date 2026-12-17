from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool

from src.api.controllers import course_controller as cc
from src.api.dependencies import get_current_user, require_role

router = APIRouter(prefix="/api/courses", tags=["Courses"])
session_router = APIRouter(prefix="/api/session", tags=["Session"])

# Every route acts for the signed-in student (from the token).
student = require_role("student")


@router.get("")
async def my_courses(user: dict = Depends(student)):
    return await run_in_threadpool(cc.my_courses_logic, user["user_id"])


@router.post("/join")
async def join_course(req: cc.JoinRequest, user: dict = Depends(student)):
    return await run_in_threadpool(cc.join_logic, user["user_id"], req)


@router.get("/{course_id}")
async def course_detail(course_id: str, user: dict = Depends(student)):
    return await run_in_threadpool(cc.course_detail_logic, user["user_id"], course_id)


@router.delete("/{course_id}")
async def leave_course(course_id: str, user: dict = Depends(student)):
    return await run_in_threadpool(cc.leave_logic, user["user_id"], course_id)


@router.get("/{course_id}/materials/{material_id}/download")
async def download_material(course_id: str, material_id: str, user: dict = Depends(student)):
    return await run_in_threadpool(cc.download_logic, user["user_id"], course_id, material_id)


@session_router.put("/{session_id}/course")
async def set_session_course(session_id: str, req: cc.SessionCourseRequest,
                             current_user: dict = Depends(get_current_user)):
    return await run_in_threadpool(cc.set_session_course_logic, session_id, req, current_user)
