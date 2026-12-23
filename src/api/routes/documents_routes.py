from typing import Optional

from fastapi import APIRouter, Depends, File, Form, UploadFile
from starlette.concurrency import run_in_threadpool
from src.api.dependencies import get_current_user
from src.api.controllers.sessions_controller import signed_in_student
from src.api.controllers.documents_controller import (
    ExtractConceptsRequest,
    ResetRequest,
    list_documents_logic,
    extract_concepts_logic,
    upload_pdf_logic,
    delete_document_logic,
    delete_all_documents_logic,
    reset_data_logic
)

router = APIRouter(tags=["Documents"], dependencies=[Depends(get_current_user)])

# Every route acts for the signed-in student only. A ``student_id`` sent by older clients is still
# accepted but must be the signed-in student (403 otherwise) (KNOWN_DATA_ISSUES S2).


@router.get("/api/documents")
async def list_documents(student_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    return list_documents_logic(signed_in_student(current_user, student_id))


@router.post("/api/extract_concepts")
async def extract_concepts(req: ExtractConceptsRequest, current_user: dict = Depends(get_current_user)):
    # Blocking (model load + an LLM call per document): on a worker thread, not the event loop.
    return await run_in_threadpool(extract_concepts_logic, signed_in_student(current_user, req.student_id))


@router.post("/api/upload_pdf")
async def upload_pdf(student_id: Optional[str] = Form(None), file: UploadFile = File(...),
                     current_user: dict = Depends(get_current_user)):
    return await upload_pdf_logic(signed_in_student(current_user, student_id), file)


@router.delete("/api/documents/{document_id}")
async def delete_document(document_id: str, current_user: dict = Depends(get_current_user)):
    return delete_document_logic(signed_in_student(current_user), document_id)


@router.delete("/api/documents")
async def delete_all_documents(student_id: Optional[str] = None, current_user: dict = Depends(get_current_user)):
    return delete_all_documents_logic(signed_in_student(current_user, student_id))


@router.post("/api/reset")
async def reset_data(req: ResetRequest, current_user: dict = Depends(get_current_user)):
    return reset_data_logic(signed_in_student(current_user, req.student_id))
