from typing import Literal, Optional

from fastapi import HTTPException
from pydantic import BaseModel, field_validator

from src.api.dependencies import bootstrap_student
from src.storage.qa_store import (
    create_session,
    get_sessions_summary,
    get_session_history,
    get_session_info,
    delete_session
)

MAX_TOPIC_CHARS = 120


class NewSessionRequest(BaseModel):
    # Defaults to the signed-in student; any other id is refused.
    student_id: Optional[str] = None
    # Optional: a chat started from "New chat" is titled by the client from its first message.
    topic: str = ""
    learning_pace: Literal["slow", "normal", "fast"] = "normal"

    @field_validator("topic")
    @classmethod
    def _clean_topic(cls, v: str) -> str:
        v = " ".join(v.split())
        if len(v) > MAX_TOPIC_CHARS:
            raise ValueError(f"topic must be at most {MAX_TOPIC_CHARS} characters")
        return v


def _signed_in_student(current_user: dict, student_id: Optional[str] = None) -> str:
    """The student the request acts for: the signed-in student, never anyone else."""
    if current_user.get("role") != "student":
        raise HTTPException(status_code=403, detail="Only students have chat sessions")
    user_id = current_user.get("user_id")
    if student_id is not None and student_id != user_id:
        raise HTTPException(status_code=403, detail="You can only access your own sessions")
    return user_id


def _owned_session(session_id: str, current_user: dict) -> dict:
    """The session document if it belongs to the signed-in student. A missing session and another
    student's session give the same 404, so session ids cannot be probed."""
    student_id = _signed_in_student(current_user)
    info = get_session_info(session_id)
    if not info or info.get("student_id") != student_id:
        raise HTTPException(status_code=404, detail="Session not found")
    return info


def create_new_session(req: NewSessionRequest, current_user: dict):
    """Create a new chat session and ensure the student exists in Neo4j."""
    student_id = _signed_in_student(current_user, req.student_id)
    bootstrap_student(student_id)
    return create_session(student_id=student_id, topic=req.topic, learning_pace=req.learning_pace)


def list_sessions(student_id: Optional[str], current_user: dict):
    """Return the signed-in student's sessions, most recently active first."""
    return {"sessions": get_sessions_summary(_signed_in_student(current_user, student_id))}


def get_session(session_id: str, current_user: dict):
    """Return session info + full message history (assistant messages carry their turn metadata)."""
    info = _owned_session(session_id, current_user)
    return {"info": info, "history": get_session_history(session_id)}


def delete_session_logic(session_id: str, current_user: dict):
    """Delete one of the signed-in student's sessions and its history."""
    _owned_session(session_id, current_user)
    if not delete_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "ok", "message": "Session deleted"}
