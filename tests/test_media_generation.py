"""Study-media generation: audio lecture (edge-tts), PowerPoint deck and short notes.

Offline: no Neo4j, LLM or speech service; the blocking builders and edge-tts are faked. The ``live`` test
calls Microsoft's real speech endpoint (it caught edge-tts 7.2.8 being rejected with HTTP 403).
"""
from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException

from src.agents.ppt_agent import parse_slides_json
from src.api.controllers import media_controller as mc
from src.audio import tts_engine

REPO = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# Slide JSON from the model
# --------------------------------------------------------------------------- #

def test_parse_slides_plain_array():
    raw = '[{"title": "Deadlock", "bullets": ["Four conditions"]}, {"title": "Avoidance", "bullets": ["Banker", "Safe state"]}]'
    assert parse_slides_json(raw) == [{"title": "Deadlock", "bullets": ["Four conditions"]},
                                      {"title": "Avoidance", "bullets": ["Banker", "Safe state"]}]


def test_parse_slides_tolerates_fences_and_chatter():
    raw = 'Sure! Here you go:\n```json\n[{"title": "T", "bullets": ["a"]}]\n```\nHope this helps.'
    assert parse_slides_json(raw) == [{"title": "T", "bullets": ["a"]}]


def test_parse_slides_normalizes_entries():
    raw = '[{"title": "  ", "bullets": "single"}, "junk", {"title": "X", "bullets": [1, null, " ", "ok"]}, {}]'
    assert parse_slides_json(raw) == [{"title": "Untitled Slide", "bullets": ["single"]},
                                      {"title": "X", "bullets": ["1", "ok"]}]


@pytest.mark.parametrize("raw", ["", None, "no json here", "[not valid", '{"title": "obj not list"}', "[]"])
def test_parse_slides_unusable_gives_empty(raw):
    assert parse_slides_json(raw) == []


# --------------------------------------------------------------------------- #
# Text-to-speech
# --------------------------------------------------------------------------- #

class _FakeCommunicate:
    payload: bytes | None = b"ID3fake-mp3"
    error: Exception | None = None

    def __init__(self, text, voice):
        self.text, self.voice = text, voice

    async def save(self, path):
        Path(path).write_bytes(b"partial")        # a failure mid-stream still leaves a file behind
        if self.error:
            raise self.error
        Path(path).write_bytes(self.payload or b"")


@pytest.fixture
def fake_tts(monkeypatch):
    monkeypatch.setattr(tts_engine.edge_tts, "Communicate", _FakeCommunicate)
    _FakeCommunicate.payload, _FakeCommunicate.error = b"ID3fake-mp3", None
    return _FakeCommunicate


def test_tts_writes_file(fake_tts, tmp_path):
    out = tmp_path / "sub" / "a.mp3"
    assert asyncio.run(tts_engine.generate_audio_file("hello", str(out))) == str(out)
    assert out.read_bytes() == b"ID3fake-mp3"


def test_tts_failure_is_clear_and_leaves_no_partial_file(fake_tts, tmp_path):
    fake_tts.error = RuntimeError("403, message='Invalid response status'")
    out = tmp_path / "a.mp3"
    with pytest.raises(tts_engine.TTSError, match="403.*upgrading"):
        asyncio.run(tts_engine.generate_audio_file("hello", str(out)))
    assert not out.exists()


def test_tts_empty_audio_is_an_error(fake_tts, tmp_path):
    fake_tts.payload = b""
    out = tmp_path / "a.mp3"
    with pytest.raises(tts_engine.TTSError, match="no audio"):
        asyncio.run(tts_engine.generate_audio_file("hello", str(out)))
    assert not out.exists()


def test_tts_rejects_empty_text(fake_tts, tmp_path):
    with pytest.raises(tts_engine.TTSError):
        asyncio.run(tts_engine.generate_audio_file("   ", str(tmp_path / "a.mp3")))


@pytest.mark.live
def test_tts_live_speech_service(tmp_path):
    out = tmp_path / "live.mp3"
    asyncio.run(tts_engine.generate_audio_file("This is a short test of the lecture audio.", str(out)))
    assert out.stat().st_size > 1000


# --------------------------------------------------------------------------- #
# Controllers: blocking work stays off the event loop
# --------------------------------------------------------------------------- #

PPT_REQ = mc.PPTRequest(student_id="s", session_id="x", concept_name="Deadlock")
NOTES_REQ = mc.NotesRequest(student_id="s", session_id="x", concept_name="Deadlock")
LECTURE_REQ = mc.LectureRequest(student_id="s", session_id="x", concept_name="Deadlock")


@pytest.mark.parametrize("builder,logic,req", [
    ("_build_presentation", mc.generate_ppt_logic, PPT_REQ),
    ("_build_notes", mc.generate_notes_logic, NOTES_REQ),
    ("_build_lecture_script", None, LECTURE_REQ),
])
def test_blocking_work_does_not_freeze_the_event_loop(monkeypatch, builder, logic, req):
    """The builder blocks until a coroutine *on the event loop* releases it. Run inline, it would deadlock."""
    released = threading.Event()
    seen = {}

    def blocking_builder(_req):
        seen["thread"] = threading.get_ident()
        assert released.wait(timeout=5), "event loop was blocked by the builder"
        return "/presentations/x.pptx" if builder == "_build_presentation" else "## notes"

    monkeypatch.setattr(mc, builder, blocking_builder)

    async def fake_tts(text, path):
        return path
    monkeypatch.setattr(tts_engine, "generate_audio_file", fake_tts)
    run = logic or mc.generate_lecture_logic

    async def main():
        loop_thread = threading.get_ident()
        task = asyncio.create_task(run(req))
        await asyncio.sleep(0.05)               # only runs if the loop is free while the builder blocks
        released.set()
        result = await asyncio.wait_for(task, timeout=5)
        return loop_thread, result

    loop_thread, result = asyncio.run(main())
    assert result["status"] == "ok"
    assert seen["thread"] != loop_thread


def test_lecture_returns_audio_url_and_script(monkeypatch):
    monkeypatch.setattr(mc, "_build_lecture_script", lambda req: "Hello listener.")
    calls = []

    async def fake_tts(text, path):
        calls.append((text, path))
        return path
    monkeypatch.setattr(tts_engine, "generate_audio_file", fake_tts)

    out = asyncio.run(mc.generate_lecture_logic(LECTURE_REQ))
    assert out["script"] == "Hello listener."
    assert re.fullmatch(r"/audio/[0-9a-f]{8}\.mp3", out["audio_url"])
    assert calls[0][0] == "Hello listener." and calls[0][1].endswith(out["audio_url"].split("/")[-1])


def test_lecture_tts_failure_is_a_500_with_the_reason(monkeypatch):
    monkeypatch.setattr(mc, "_build_lecture_script", lambda req: "Hello.")

    async def failing_tts(text, path):
        raise tts_engine.TTSError("Text-to-speech failed (403)")
    monkeypatch.setattr(tts_engine, "generate_audio_file", failing_tts)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(mc.generate_lecture_logic(LECTURE_REQ))
    assert exc.value.status_code == 500 and "403" in exc.value.detail


@pytest.mark.parametrize("logic,builder,req", [
    (mc.generate_lecture_logic, "_build_lecture_script", LECTURE_REQ),
    (mc.generate_notes_logic, "_build_notes", NOTES_REQ),
])
def test_empty_generation_is_an_error(monkeypatch, logic, builder, req):
    monkeypatch.setattr(mc, builder, lambda req: "  ")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(logic(req))
    assert exc.value.status_code == 500 and exc.value.detail.startswith("Failed")


def test_http_errors_pass_through_unwrapped(monkeypatch):
    def no_slides(req):
        raise HTTPException(status_code=500, detail="Failed to generate slide content. Please try again.")
    monkeypatch.setattr(mc, "_build_presentation", no_slides)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(mc.generate_ppt_logic(PPT_REQ))
    assert exc.value.detail == "Failed to generate slide content. Please try again."   # not "500: Failed ..."


def test_missing_neo4j_credentials(monkeypatch):
    monkeypatch.setattr(mc, "get_neo4j_connection", lambda: None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(mc.generate_notes_logic(NOTES_REQ))
    assert exc.value.detail == "Neo4j credentials are missing."


def test_presentation_is_written_from_parsed_slides(monkeypatch, tmp_path):
    class FakeConn:
        def close(self):
            self.closed = True

    class FakeAgent:
        def __init__(self, conn):
            pass

        def generate_slides_json(self, *a):
            return parse_slides_json('[{"title": "Deadlock", "bullets": ["sub"]}, {"title": "Cond", "bullets": ["a", "b"]}]')

    conn = FakeConn()
    monkeypatch.setattr(mc, "get_neo4j_connection", lambda: conn)
    monkeypatch.setattr("src.agents.ppt_agent.PPTAgent", FakeAgent)
    monkeypatch.setattr(mc, "REPO_ROOT", tmp_path)

    url = mc._build_presentation(PPT_REQ)
    assert conn.closed
    from pptx import Presentation
    deck = Presentation(str(tmp_path / "public" / "presentations" / url.split("/")[-1]))
    assert [s.shapes.title.text for s in deck.slides] == ["Deadlock", "Cond"]


# --------------------------------------------------------------------------- #
# Frontend: concept names never go into inline JS strings
# --------------------------------------------------------------------------- #

def test_media_buttons_pass_concept_names_via_data_attributes():
    js = (REPO / "public" / "js" / "app.js").read_text(encoding="utf-8")
    # an apostrophe in a name ("Little's Law") used to break onclick="fn('...', '${escapeHtml(name)}')"
    assert not re.search(r"onclick=\"\w+\([^\"]*'\$\{escapeHtml\(", js)
    # The card buttons carry the name in data attributes and one delegated listener reads it back:
    # no inline handler sees the name at all.
    assert 'data-media-start="${kind}" data-concept-name="${name}"' in js and "const name = escapeAttr(conceptName);" in js
    assert "startMediaJob(start.dataset.mediaStart, start.dataset.conceptName)" in js
    assert not re.search(r"onclick=\"(generatePodcast|generatePresentation|generateNotes|startMediaJob)\(", js)
    assert "function downloadNotesPdf()" in js
