import logging
import time
from typing import List

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, field_validator
from sse_starlette.sse import EventSourceResponse

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 4000

# Lazy import - only load the heavy LangGraph workflow on first request
# so Render can bind to the port before hitting memory limits
_graph_app = None

def _logged_turn_meta(streamer) -> dict | None:
    """The turn log keeps the full CRAG v2 trace (verifier output, quoted claims) that the client's
    ``turn_meta.crag`` omits. A crag_v1 turn is logged exactly as before."""
    meta = streamer.turn_meta
    crag = streamer.result.get("crag") or {}
    if meta is not None and crag.get("policy") == "crag_v2":
        return {**meta, "crag_trace": crag}
    return meta


def _get_graph():
    global _graph_app
    if _graph_app is None:
        from src.agents.workflow import build_graph
        _graph_app = build_graph()
    return _graph_app

class ChatMessage(BaseModel):
    role: str
    content: str

class ChatRequest(BaseModel):
    student_id: str
    session_id: str = ""
    topic: str = ""
    message: str
    chat_history: List[ChatMessage] = []

    @field_validator("message")
    @classmethod
    def _message_length(cls, v: str) -> str:
        # Phase 4: an empty or oversized message is a client error (422), not an LLM call.
        n = len(v.strip())
        if not 1 <= n <= MAX_MESSAGE_CHARS:
            raise ValueError(f"message must be 1-{MAX_MESSAGE_CHARS} characters after trimming (got {n})")
        return v


def _find_session(session_id: str):
    from src.storage.qa_store import get_db as _qa_get_db

    return _qa_get_db()["sessions"].find_one({"session_id": session_id})


def _allowed_courses(student_id: str, course_id) -> list:
    """Courses whose materials this turn may use: the chat's course if the student is still enrolled in
    it, else (untagged chat) every course the student is enrolled in."""
    from src.courses import store as course_store

    enrolled = course_store.student_course_ids(student_id)
    if course_id:
        return [course_id] if course_id in enrolled else []
    return enrolled


def _scope_documents(student_id: str, selection, course_id=None) -> tuple[list, list, list]:
    """(excluded, visible uploaded documents, allowed courses) of this turn; see ``_excluded_documents``."""
    from src.api.dependencies import get_neo4j_connection
    from src.retrieval.document_scope import DocumentScopeError, scope_for

    try:
        allowed = _allowed_courses(student_id, course_id)
    except Exception as exc:
        logger.exception("chat: enrollment lookup failed")
        raise HTTPException(status_code=503, detail="Course store unavailable") from exc
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=503, detail="Knowledge graph unavailable")
    try:
        excluded, visible = scope_for(conn, student_id, selection, allowed)
        return excluded, visible, allowed
    except DocumentScopeError as exc:
        logger.error("chat: %s", exc)
        raise HTTPException(status_code=503, detail="Knowledge graph unavailable") from exc
    finally:
        conn.close()


def _excluded_documents(student_id: str, selection, course_id=None) -> list:
    """Uploaded documents this turn must not retrieve from: other students' uploads, the student's own
    uploads not ticked for this chat (``selection`` None = all own uploads) and course materials outside
    the allowed courses. Fails closed: without the lookups the turn cannot be scoped, so it is refused
    rather than run over everyone's uploads."""
    return _scope_documents(student_id, selection, course_id)[0]


def _chat_scope(student_id: str, selection, course_id=None) -> dict:
    """The turn's document scope plus, for plan chats, its materials: the visible uploads and course
    materials, and the seeded domains of the chat's course (only while the student is enrolled in it).

    The exclusions fail closed (as ``_excluded_documents``). The course domains only widen a plan chat's
    materials, so a failed course read leaves them out and is logged rather than refusing the turn."""
    excluded, visible, allowed = _scope_documents(student_id, selection, course_id)
    domains: list = []
    if course_id and course_id in allowed:
        from src.courses import store as course_store

        try:
            domains = list((course_store.get_course(course_id) or {}).get("domains") or [])
        except Exception:  # noqa: BLE001 - logged; the plan's own materials still apply
            logger.exception("chat: course lookup for the plan-chat materials failed")
    return {"excluded": excluded, "material_document_ids": visible, "material_domains": domains}


async def authorize_chat(body: ChatRequest, current_user: dict) -> dict | None:
    """Ownership checks (Phase 4). Returns the session document, if any.

    The caller may only chat as itself: ``body.student_id`` must be the authenticated user, and a
    given ``session_id`` must exist and belong to that student. Both checks run before the graph or
    any write. 403 is used for a missing session too, so session ids cannot be probed.
    """
    if body.student_id != current_user.get("user_id"):
        raise HTTPException(status_code=403, detail="You can only chat as the signed-in student")
    if not body.session_id:
        return None
    try:
        session_doc = await run_in_threadpool(_find_session, body.session_id)
    except Exception as exc:
        # Fail closed: without the session store the ownership check cannot be made.
        logger.exception("chat: session lookup failed")
        raise HTTPException(status_code=503, detail="Session store unavailable") from exc
    if not session_doc or session_doc.get("student_id") != body.student_id:
        raise HTTPException(status_code=403, detail="This session does not belong to the signed-in student")
    return session_doc


async def chat_stream_logic(request: Request, body: ChatRequest, current_user: dict):
    t_start = time.perf_counter()
    session_doc = await authorize_chat(body, current_user)
    active_plan = (session_doc or {}).get("active_plan", [])
    learning_pace = (session_doc or {}).get("learning_pace", "normal")
    scope = await run_in_threadpool(_chat_scope, body.student_id, (session_doc or {}).get("document_ids"),
                                    (session_doc or {}).get("course_id"))
    excluded = scope["excluded"]

    from src.agents.workflow import initial_state
    from src.api.streaming import TurnStreamer

    state = initial_state(
        body.message,
        body.student_id,
        [{"role": m.role, "content": m.content} for m in body.chat_history],
        active_plan=active_plan,
        known_concepts=(session_doc or {}).get("known_concepts") or [],
        topic=body.topic,
        learning_pace=learning_pace,
        excluded_document_ids=excluded,
        material_document_ids=scope["material_document_ids"],
        material_domains=scope["material_domains"],
    )

    run_cfg = {
        "run_name": f"graphmasal-api-{body.session_id[:8]}",
        "metadata": {
            "session_id": body.session_id,
            "student_id": body.student_id,
        },
    }

    async def log_turn(streamer: TurnStreamer) -> None:
        result = streamer.result
        if not (result.get("final_response") and body.session_id):
            return
        from src.agents.llm import describe_chat_model
        from src.storage.qa_store import log_qa_turn

        await run_in_threadpool(
            log_qa_turn,
            session_id=body.session_id,
            student_id=body.student_id,
            topic=body.topic,
            user_input=body.message,
            final_response=result["final_response"],
            route=result.get("route", ""),
            route_reason=result.get("route_reason", ""),
            misconception_detected=bool(result.get("misconception_detected", False)),
            affected_concepts=result.get("affected_concepts", []),
            learning_paths=result.get("learning_paths", []),
            retrieved_context=result.get("retrieved_context", ""),
            response_time_ms=int(streamer.total_ms) if streamer.total_ms is not None else None,
            model_used=describe_chat_model(),
            turn_meta=_logged_turn_meta(streamer),
        )

    streamer = TurnStreamer(_get_graph(), state, config=run_cfg, t_start=t_start, after_turn=log_turn)
    return EventSourceResponse(streamer.events(is_disconnected=request.is_disconnected))
