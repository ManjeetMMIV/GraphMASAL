"""
QA Session Store — persists every query/answer turn to a MongoDB database
alongside structured analysis fields from the LangGraph agent state.
"""

import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any
from pymongo import MongoClient, ASCENDING, DESCENDING
from passlib.context import CryptContext
from dotenv import load_dotenv

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


_mongo_client: Optional[MongoClient] = None


def _get_db():
    global _mongo_client
    if _mongo_client is None:
        load_dotenv(override=True)
        uri = os.getenv("MONGO_URI", "mongodb://localhost:27017")
        _mongo_client = MongoClient(uri)
    return _mongo_client.graphmasal


def _sessions_coll():
    return _get_db().sessions


def _turns_coll():
    return _get_db().qa_sessions


def _teachers_coll():
    return _get_db().teachers


def _users_coll():
    return _get_db().users


def _tokens_coll():
    return _get_db().auth_tokens


def get_db():
    """Public accessor for the database (used by server.py for plan selection)."""
    return _get_db()


def init_db() -> None:
    """Create indexes for the MongoDB collections."""
    try:
        sessions = _sessions_coll()
        sessions.create_index("student_id")
        sessions.create_index("session_id", unique=True)
        sessions.create_index([("student_id", ASCENDING), ("created_at", DESCENDING)])

        turns = _turns_coll()
        turns.create_index("student_id")
        turns.create_index("session_id")
        turns.create_index("timestamp")

        teachers = _teachers_coll()
        teachers.create_index("teacher_id", unique=True)

        users = _users_coll()
        users.create_index("user_id", unique=True)

        tokens = _tokens_coll()
        tokens.create_index("token", unique=True)
        tokens.create_index("expires_at", expireAfterSeconds=0)
    except Exception as e:
        print(f"Failed to initialize MongoDB: {e}")


# --------------------------------------------------------------------------- #
# Session Management
# --------------------------------------------------------------------------- #

def create_session(*, student_id: str, topic: str, learning_pace: str = "normal",
                   document_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    """Create a new chat session document. Returns the session dict.

    ``document_ids`` are the student's uploads this chat uses; None (the default) means all of them,
    including later uploads."""
    sessions = _sessions_coll()
    session_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    doc = {
        "session_id": session_id,
        "student_id": student_id,
        "topic": topic,
        "learning_pace": learning_pace,
        "document_ids": None if document_ids is None else list(document_ids),
        "created_at": now,
        "updated_at": now,
    }
    sessions.insert_one(doc)
    doc.pop("_id", None)
    return doc


def get_sessions_summary(student_id: str) -> List[Dict[str, Any]]:
    """Return a list of all sessions for a student, most recently active first."""
    sessions = _sessions_coll()
    turns = _turns_coll()

    session_docs = list(
        sessions.find(
            {"student_id": student_id},
            {"_id": 0, "session_id": 1, "topic": 1, "created_at": 1, "updated_at": 1},
        ).sort([("updated_at", DESCENDING), ("created_at", DESCENDING)])
    )

    # Attach turn count to each session
    for s in session_docs:
        s["turn_count"] = turns.count_documents({"session_id": s["session_id"]})

    return session_docs


# turn_meta keys the chat page shows under a reopened answer (route, tier, timings, warnings, the Quick
# Check result). The logged CRAG trace and retrieval ids stay server-side.
CLIENT_TURN_META_KEYS = ("route", "route_meta", "timing", "mastery_write_errors", "pipeline_warnings",
                         "abstained", "crag", "check_grade")


def client_turn_meta(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(meta, dict):
        return None
    out = {k: meta[k] for k in CLIENT_TURN_META_KEYS if k in meta}
    return out or None


def get_session_history(session_id: str) -> List[Dict[str, Any]]:
    """Return the full message history for a session as [{role, content, timestamp[, meta]}].

    Assistant messages carry ``meta`` (``client_turn_meta`` of the logged turn) when it was logged.
    """
    turns = _turns_coll()
    docs = turns.find({"session_id": session_id}).sort("timestamp", ASCENDING)

    history = []
    for d in docs:
        ts = d.get("timestamp")
        history.append({"role": "user", "content": d.get("user_input", ""), "timestamp": ts})
        assistant = {"role": "assistant", "content": d.get("final_response", ""), "timestamp": ts}
        meta = client_turn_meta(d.get("turn_meta"))
        if meta:
            assistant["meta"] = meta
        history.append(assistant)

    return history


def get_session_info(session_id: str) -> Optional[Dict[str, Any]]:
    """Return the metadata for a single session (topic, student, timestamps)."""
    sessions = _sessions_coll()
    doc = sessions.find_one({"session_id": session_id}, {"_id": 0})
    return doc


# --------------------------------------------------------------------------- #
# Turn Persistence
# --------------------------------------------------------------------------- #

def log_qa_turn(
    *,
    session_id: str,
    student_id: str,
    topic: str = "",
    user_input: str,
    final_response: str,
    route: str = "",
    route_reason: str = "",
    misconception_detected: bool = False,
    affected_concepts: list[str] | None = None,
    learning_paths: list[str] | None = None,
    retrieved_context: str = "",
    response_time_ms: Optional[int] = None,
    model_used: str = "",
    langsmith_run_id: str = "",
    turn_meta: Optional[Dict[str, Any]] = None,
) -> str:
    """Insert one Q&A turn into MongoDB. Returns the inserted ID string.

    ``turn_meta`` (Phase 4) is the SSE ``turn_meta`` payload: routing tier and confidences, mastery
    write errors, pipeline warnings, CRAG outcome and server-side timings.
    """
    turns = _turns_coll()
    now = datetime.now(timezone.utc).isoformat()

    doc = {
        "session_id": session_id,
        "student_id": student_id,
        "topic": topic,
        "timestamp": now,
        "user_input": user_input,
        "final_response": final_response,
        "route": route,
        "route_reason": route_reason,
        "misconception": int(misconception_detected),
        "affected_concepts": affected_concepts or [],
        "learning_paths": learning_paths or [],
        "retrieved_context": retrieved_context,
        "response_time_ms": response_time_ms,
        "model_used": model_used,
        "langsmith_run_id": langsmith_run_id,
        "turn_meta": turn_meta,
    }

    result = turns.insert_one(doc)

    # Also bump the session's updated_at timestamp
    _sessions_coll().update_one(
        {"session_id": session_id},
        {"$set": {"updated_at": now}},
    )

    return str(result.inserted_id)


# --------------------------------------------------------------------------- #
# Cleanup
# --------------------------------------------------------------------------- #

def set_session_documents(session_id: str, document_ids: Optional[List[str]]) -> bool:
    """Set the uploads a chat uses (None = all of the student's uploads). True if the session exists."""
    result = _sessions_coll().update_one(
        {"session_id": session_id},
        {"$set": {"document_ids": None if document_ids is None else list(document_ids),
                  "updated_at": datetime.now(timezone.utc).isoformat()}})
    return result.matched_count == 1


def forget_documents(student_id: str, document_ids: List[str], concept_ids: List[str]) -> None:
    """After documents are deleted: drop them from the student's chat selections and drop their
    concepts from the chats' active plans and "already known" marks."""
    sessions = _sessions_coll()
    if document_ids:
        sessions.update_many({"student_id": student_id, "document_ids": {"$type": "array"}},
                             {"$pull": {"document_ids": {"$in": list(document_ids)}}})
    if concept_ids:
        sessions.update_many({"student_id": student_id, "active_plan": {"$type": "array"}},
                             {"$pull": {"active_plan": {"$in": list(concept_ids)}}})
        sessions.update_many({"student_id": student_id, "known_concepts": {"$type": "array"}},
                             {"$pull": {"known_concepts": {"$in": list(concept_ids)}}})


def delete_student_history(student_id: str) -> int:
    """Deletes all sessions and turns for a specific student."""
    turns = _turns_coll()
    sessions = _sessions_coll()
    turns_deleted = turns.delete_many({"student_id": student_id}).deleted_count
    sessions.delete_many({"student_id": student_id})
    return turns_deleted

def delete_session(session_id: str) -> bool:
    """Deletes a specific session and its chat turns. Returns True if successful."""
    turns = _turns_coll()
    sessions = _sessions_coll()
    turns.delete_many({"session_id": session_id})
    result = sessions.delete_one({"session_id": session_id})
    return result.deleted_count > 0


# --------------------------------------------------------------------------- #
# Teacher Monitored Students Management
# --------------------------------------------------------------------------- #

def get_teacher_students(teacher_id: str) -> List[str]:
    """Return a list of student IDs monitored by the teacher."""
    doc = _teachers_coll().find_one({"teacher_id": teacher_id})
    if not doc:
        return []
    return doc.get("student_ids", [])


def add_teacher_student(teacher_id: str, student_id: str) -> None:
    """Add a student ID to the teacher's list of monitored students (deduplicated)."""
    _teachers_coll().update_one(
        {"teacher_id": teacher_id},
        {"$addToSet": {"student_ids": student_id}},
        upsert=True
    )


def remove_teacher_student(teacher_id: str, student_id: str) -> None:
    """Remove a student ID from the teacher's list."""
    _teachers_coll().update_one(
        {"teacher_id": teacher_id},
        {"$pull": {"student_ids": student_id}}
    )


# --------------------------------------------------------------------------- #
# Auth — User Registration & Login
# --------------------------------------------------------------------------- #

_TOKEN_TTL_HOURS = 24 * 7  # tokens live for 7 days


def register_user(user_id: str, password: str, role: str) -> bool:
    """
    Create a new user with a bcrypt-hashed password.
    role must be 'student' or 'teacher'.
    Returns False if the user_id already exists.
    """
    if role not in ("student", "teacher"):
        raise ValueError("role must be 'student' or 'teacher'")
    users = _users_coll()
    if users.find_one({"user_id": user_id}):
        return False
    hashed = _pwd_context.hash(password)
    users.insert_one({
        "user_id": user_id,
        "role": role,
        "password_hash": hashed,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    return True


def verify_user(user_id: str, password: str, role: str) -> bool:
    """Return True if user exists with matching password and role."""
    doc = _users_coll().find_one({"user_id": user_id, "role": role})
    if not doc:
        return False
    return _pwd_context.verify(password, doc["password_hash"])


def create_auth_token(user_id: str, role: str) -> str:
    """Generate a random token, persist it, and return it."""
    token = secrets.token_hex(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=_TOKEN_TTL_HOURS)
    _tokens_coll().insert_one({
        "token": token,
        "user_id": user_id,
        "role": role,
        "expires_at": expires_at,
    })
    return token


def verify_auth_token(token: str) -> Optional[Dict[str, str]]:
    """
    Return {"user_id": ..., "role": ...} if the token is valid and not expired,
    otherwise None.
    """
    doc = _tokens_coll().find_one({
        "token": token,
        "expires_at": {"$gt": datetime.now(timezone.utc)},
    })
    if not doc:
        return None
    return {"user_id": doc["user_id"], "role": doc["role"]}


def revoke_auth_token(token: str) -> None:
    """Delete a token (logout)."""
    _tokens_coll().delete_one({"token": token})

