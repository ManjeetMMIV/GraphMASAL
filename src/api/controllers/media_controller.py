"""Study-media generation: audio lecture (edge-tts), PowerPoint deck and short notes.

Each request does seconds-to-a-minute of blocking work (Neo4j, the embedding model, an LLM call), so
the routes are async and every blocking step runs in Starlette's thread pool. Called inline, one
generation froze the whole server: chat, other buttons and the host's health checks.
"""
import logging
import uuid
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from src.api.dependencies import get_neo4j_connection

logger = logging.getLogger(__name__)

# Resolve REPO_ROOT properly
REPO_ROOT = Path(__file__).resolve().parents[3]


class LectureRequest(BaseModel):
    student_id: str
    session_id: str
    concept_name: str


class PPTRequest(BaseModel):
    student_id: str
    session_id: str
    concept_name: str
    custom_prompt: str = ""


class NotesRequest(BaseModel):
    student_id: str
    session_id: str
    concept_name: str


def _open_connection():
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    return conn


def _build_lecture_script(req: LectureRequest) -> str:
    conn = _open_connection()
    try:
        from src.agents.lecturer_agent import LecturerAgent
        return LecturerAgent(conn).generate_script(req.concept_name, req.student_id)
    finally:
        conn.close()


def _build_presentation(req: PPTRequest) -> str:
    conn = _open_connection()
    try:
        from src.agents.ppt_agent import PPTAgent
        slides = PPTAgent(conn).generate_slides_json(req.concept_name, req.student_id, req.custom_prompt)
    finally:
        conn.close()
    if not slides:
        raise HTTPException(status_code=500, detail="Failed to generate slide content. Please try again.")
    from src.presentation.ppt_engine import PPTEngine
    engine = PPTEngine(output_dir=str(REPO_ROOT / "public" / "presentations"))
    return engine.generate_presentation(slides, filename_prefix=req.concept_name)


def _build_notes(req: NotesRequest) -> str:
    conn = _open_connection()
    try:
        from src.agents.notes_agent import NotesAgent
        return NotesAgent(conn).generate_notes(req.concept_name, req.student_id)
    finally:
        conn.close()


async def generate_lecture_logic(req: LectureRequest):
    try:
        script = await run_in_threadpool(_build_lecture_script, req)
        if not script or not script.strip():
            raise HTTPException(status_code=500, detail="Failed to generate script.")

        from src.audio.tts_engine import generate_audio_file
        filename = f"{uuid.uuid4().hex[:8]}.mp3"
        audio_path = REPO_ROOT / "public" / "audio" / filename
        await generate_audio_file(script, str(audio_path))
        return {"status": "ok", "audio_url": f"/audio/{filename}", "script": script}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("lecture generation failed for %r", req.concept_name)
        raise HTTPException(status_code=500, detail=str(e))


async def generate_ppt_logic(req: PPTRequest):
    try:
        url_path = await run_in_threadpool(_build_presentation, req)
        return {"status": "ok", "ppt_url": url_path}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("presentation generation failed for %r", req.concept_name)
        raise HTTPException(status_code=500, detail=str(e))


async def generate_notes_logic(req: NotesRequest):
    try:
        notes_markdown = await run_in_threadpool(_build_notes, req)
        if not notes_markdown or not notes_markdown.strip():
            raise HTTPException(status_code=500, detail="Failed to generate notes.")
        return {"status": "ok", "notes": notes_markdown, "concept_name": req.concept_name}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("notes generation failed for %r", req.concept_name)
        raise HTTPException(status_code=500, detail=str(e))
