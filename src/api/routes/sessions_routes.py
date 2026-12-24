from typing import Optional

from fastapi import APIRouter, Depends
from src.api.dependencies import get_current_user
from src.api.controllers.sessions_controller import (
    NewSessionRequest,
    RenameSessionRequest,
    SessionDocumentsRequest,
    create_new_session,
    set_session_documents_logic,
    list_sessions,
    get_session,
    delete_session_logic,
    rename_session_logic,
)

router = APIRouter(prefix="/api/sessions", tags=["Sessions"], dependencies=[Depends(get_current_user)])
session_router = APIRouter(prefix="/api/session", tags=["Session"], dependencies=[Depends(get_current_user)])

# Every route acts only for the signed-in student (FastAPI runs get_current_user once per request
# and reuses the result for the router-level dependency and the parameter).


@router.post("/new")
async def new_session_route(req: NewSessionRequest, current_user: dict = Depends(get_current_user)):
    return create_new_session(req, current_user)


@router.get("")
async def list_sessions_route(student_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    return list_sessions(student_id, current_user)


@session_router.get("/{session_id}")
async def get_session_route(session_id: str, current_user: dict = Depends(get_current_user)):
    return get_session(session_id, current_user)


@session_router.patch("/{session_id}")
async def rename_session_route(session_id: str, req: RenameSessionRequest,
                               current_user: dict = Depends(get_current_user)):
    return rename_session_logic(session_id, req, current_user)


@session_router.delete("/{session_id}")
async def delete_session_route(session_id: str, current_user: dict = Depends(get_current_user)):
    return delete_session_logic(session_id, current_user)


@session_router.put("/{session_id}/documents")
async def set_session_documents_route(session_id: str, req: SessionDocumentsRequest,
                                      current_user: dict = Depends(get_current_user)):
    return set_session_documents_logic(session_id, req, current_user)
