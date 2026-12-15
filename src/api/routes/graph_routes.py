from typing import Optional

from fastapi import APIRouter, Depends
from src.api.dependencies import get_current_user
from src.api.controllers.sessions_controller import owned_session, signed_in_student
from src.api.controllers.graph_controller import (
    ComputePathRequest,
    SelectPlanRequest,
    get_roadmap_logic,
    list_concepts_logic,
    compute_path_logic,
    select_plan_logic,
    get_knowledge_graph_logic,
    get_videos_logic,
)

router = APIRouter(tags=["Graph"], dependencies=[Depends(get_current_user)])

# Every route acts for the signed-in student; a given session must be theirs (404 otherwise)
# (KNOWN_DATA_ISSUES S2). ``student_id`` stays accepted for older clients but must match.


def _student(current_user: dict, student_id: Optional[str], session_id: str = "") -> str:
    sid = signed_in_student(current_user, student_id)
    if session_id:
        owned_session(session_id, current_user)
    return sid


def _document_ids(raw: Optional[str]) -> Optional[list]:
    """``?document_ids=a,b`` -> ["a", "b"]; absent -> None (all uploads); empty -> [] (none)."""
    if raw is None:
        return None
    return [d for d in (p.strip() for p in raw.split(",")) if d]


@router.get("/api/roadmap")
async def get_roadmap(student_id: Optional[str] = None, session_id: str = "",
                      current_user: dict = Depends(get_current_user)):
    return get_roadmap_logic(_student(current_user, student_id, session_id), session_id)


@router.get("/api/concepts")
async def list_concepts(student_id: Optional[str] = None, document_ids: Optional[str] = None,
                        current_user: dict = Depends(get_current_user)):
    return list_concepts_logic(_student(current_user, student_id), _document_ids(document_ids))


@router.post("/api/compute_path")
async def compute_path(req: ComputePathRequest, current_user: dict = Depends(get_current_user)):
    req.student_id = _student(current_user, req.student_id)
    return compute_path_logic(req)


@router.post("/api/select_plan")
async def select_plan(req: SelectPlanRequest, current_user: dict = Depends(get_current_user)):
    req.student_id = _student(current_user, req.student_id, req.session_id)
    return select_plan_logic(req)


@router.get("/api/knowledge_graph")
async def get_knowledge_graph(student_id: Optional[str] = None, session_id: str = "",
                              current_user: dict = Depends(get_current_user)):
    return get_knowledge_graph_logic(_student(current_user, student_id, session_id), session_id)


@router.get("/api/videos")
async def get_videos(student_id: Optional[str] = None, session_id: str = "",
                     current_user: dict = Depends(get_current_user)):
    return get_videos_logic(_student(current_user, student_id, session_id), session_id)
