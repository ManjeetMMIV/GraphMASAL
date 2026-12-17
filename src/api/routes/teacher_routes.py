from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, UploadFile
from fastapi.concurrency import run_in_threadpool

from src.api.dependencies import require_role
from src.api.controllers import teacher_controller as tc
from src.courses import materials

router = APIRouter(prefix="/api/teacher", tags=["Teacher"])

# Every route acts for the signed-in teacher (from the token): there is no teacher id in any URL.
teacher = require_role("teacher")


def _tid(user: dict) -> str:
    return user["user_id"]


@router.get("/domains")
async def list_domains(user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.domains_logic)


@router.get("/courses")
async def list_courses(user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.list_courses_logic, _tid(user))


@router.post("/courses")
async def create_course(req: tc.CourseCreate, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.create_course_logic, _tid(user), req)


@router.get("/courses/{course_id}")
async def get_course(course_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.get_course_logic, _tid(user), course_id)


@router.patch("/courses/{course_id}")
async def update_course(course_id: str, req: tc.CourseUpdate, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.update_course_logic, _tid(user), course_id, req)


@router.delete("/courses/{course_id}")
async def delete_course(course_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.delete_course_logic, _tid(user), course_id)


@router.get("/courses/{course_id}/analytics")
async def course_analytics(course_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.analytics_logic, _tid(user), course_id)


@router.get("/courses/{course_id}/students")
async def course_students(course_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.students_logic, _tid(user), course_id)


@router.get("/courses/{course_id}/students/{student_id}")
async def course_student_profile(course_id: str, student_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.student_profile_logic, _tid(user), course_id, student_id)


@router.delete("/courses/{course_id}/students/{student_id}")
async def remove_course_student(course_id: str, student_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.remove_student_logic, _tid(user), course_id, student_id)


@router.get("/courses/{course_id}/materials")
async def list_course_materials(course_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.teacher_materials_logic, _tid(user), course_id)


@router.post("/courses/{course_id}/materials")
async def upload_course_material(course_id: str, background: BackgroundTasks, file: UploadFile = File(...),
                                 title: str = Form(""), user: dict = Depends(teacher)):
    data = await file.read(materials.MAX_BYTES + 1)   # one byte over the limit is enough to refuse it
    out = await run_in_threadpool(tc.upload_material_logic, _tid(user), course_id, file.filename or "", data, title)
    if out["ingest_status"] == "stored":
        background.add_task(materials.ingest_material, course_id, out["material_id"])
    return out


@router.delete("/courses/{course_id}/materials/{material_id}")
async def delete_course_material(course_id: str, material_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.delete_material_logic, _tid(user), course_id, material_id)


@router.get("/courses/{course_id}/materials/{material_id}/download")
async def download_course_material(course_id: str, material_id: str, user: dict = Depends(teacher)):
    return await run_in_threadpool(tc.teacher_download_logic, _tid(user), course_id, material_id)
