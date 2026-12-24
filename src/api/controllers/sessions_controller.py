from typing import List, Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, field_validator

from src.api.dependencies import bootstrap_student
from src.storage.qa_store import (
    create_session,
    get_sessions_summary,
    get_session_history,
    get_session_info,
    delete_session,
    set_session_documents,
    rename_session,
)

MAX_TOPIC_CHARS = 120
MAX_DOCUMENT_IDS = 200


def _dedupe(ids: Optional[List[str]]) -> Optional[List[str]]:
    if ids is None:
        return None
    if len(ids) > MAX_DOCUMENT_IDS:
        raise ValueError(f"at most {MAX_DOCUMENT_IDS} document ids")
    return list(dict.fromkeys(i.strip() for i in ids if i and i.strip()))


def _clean_topic(v: str) -> str:
    """Collapse whitespace; at most MAX_TOPIC_CHARS characters."""
    v = " ".join(v.split())
    if len(v) > MAX_TOPIC_CHARS:
        raise ValueError(f"topic must be at most {MAX_TOPIC_CHARS} characters")
    return v


class NewSessionRequest(BaseModel):
    # Defaults to the signed-in student; any other id is refused.
    student_id: Optional[str] = None
    # Optional: a chat started from "New chat" is titled by the client from its first message.
    topic: str = ""
    learning_pace: Literal["slow", "normal", "fast"] = "normal"
    # The student's uploads this chat uses; None (default) = all of them, including later uploads.
    document_ids: Optional[List[str]] = None
    # Optional course tag: must be a course the student is enrolled in.
    course_id: Optional[str] = None

    _dedupe_ids = field_validator("document_ids")(classmethod(lambda cls, v: _dedupe(v)))

    _topic_ok = field_validator("topic")(classmethod(lambda cls, v: _clean_topic(v)))


class RenameSessionRequest(BaseModel):
    # The chat's new title: whitespace collapsed, 1..MAX_TOPIC_CHARS characters.
    topic: str

    @field_validator("topic")
    @classmethod
    def _non_empty_topic(cls, v: str) -> str:
        v = _clean_topic(v)
        if not v:
            raise ValueError("topic must not be empty")
        return v


def signed_in_student(current_user: dict, student_id: Optional[str] = None) -> str:
    """The student the request acts for: the signed-in student, never anyone else."""
    if current_user.get("role") != "student":
        raise HTTPException(status_code=403, detail="Only students can do this")
    user_id = current_user.get("user_id")
    if student_id is not None and student_id != user_id:
        raise HTTPException(status_code=403, detail="You can only access your own data")
    return user_id


def owned_session(session_id: str, current_user: dict) -> dict:
    """The session document if it belongs to the signed-in student. A missing session and another
    student's session give the same 404, so session ids cannot be probed."""
    student_id = signed_in_student(current_user)
    info = get_session_info(session_id)
    if not info or info.get("student_id") != student_id:
        raise HTTPException(status_code=404, detail="Session not found")
    return info


class SessionDocumentsRequest(BaseModel):
    # None = all of the student's uploads (the default for a chat); a list = only these.
    document_ids: Optional[List[str]] = None

    _dedupe_ids = field_validator("document_ids")(classmethod(lambda cls, v: _dedupe(v)))


def _check_own_documents(student_id: str, document_ids: Optional[List[str]]) -> None:
    """422 if a chat would be given a document the student did not upload."""
    if not document_ids:
        return
    from src.api.dependencies import get_neo4j_connection
    from src.api.controllers.documents_controller import own_document_ids

    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=503, detail="Knowledge graph unavailable")
    try:
        unknown = sorted(set(document_ids) - set(own_document_ids(conn, student_id)))
    finally:
        conn.close()
    if unknown:
        raise HTTPException(status_code=422, detail=f"Not one of your documents: {', '.join(unknown)}")


def create_new_session(req: NewSessionRequest, current_user: dict):
    """Create a new chat session and ensure the student exists in Neo4j."""
    student_id = signed_in_student(current_user, req.student_id)
    _check_own_documents(student_id, req.document_ids)
    if req.course_id is not None:
        from src.courses.access import enrolled_course
        enrolled_course(req.course_id, student_id)
    bootstrap_student(student_id)
    return create_session(student_id=student_id, topic=req.topic, learning_pace=req.learning_pace,
                          document_ids=req.document_ids, course_id=req.course_id)


def set_session_documents_logic(session_id: str, req: SessionDocumentsRequest, current_user: dict):
    """Choose which of the student's uploads one of their chats uses."""
    info = owned_session(session_id, current_user)
    _check_own_documents(info["student_id"], req.document_ids)
    if not set_session_documents(session_id, req.document_ids):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "ok", "session_id": session_id, "document_ids": req.document_ids}


def list_sessions(student_id: Optional[str], current_user: dict):
    """Return the signed-in student's sessions, most recently active first."""
    return {"sessions": get_sessions_summary(signed_in_student(current_user, student_id))}


def get_session(session_id: str, current_user: dict):
    """Return session info + full message history (assistant messages carry their turn metadata)."""
    info = owned_session(session_id, current_user)
    return {"info": info, "history": get_session_history(session_id)}


def rename_session_logic(session_id: str, req: RenameSessionRequest, current_user: dict):
    """Rename one of the signed-in student's chats."""
    owned_session(session_id, current_user)
    if not rename_session(session_id, req.topic):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "ok", "session_id": session_id, "topic": req.topic}


def delete_session_logic(session_id: str, current_user: dict):
    """Delete one of the signed-in student's sessions and its history."""
    owned_session(session_id, current_user)
    if not delete_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "ok", "message": "Session deleted"}
