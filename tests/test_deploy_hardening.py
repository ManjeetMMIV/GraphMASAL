"""Deployment hardening after the Render out-of-memory kills (deploy branch).

* the model backend defaults to ``onnx`` on Render when ``GRAPHMASAL_MODEL_BACKEND`` is unset;
* every model load prints a ``[models]`` line with backend and resident memory;
* the student upload and concept extraction run their blocking work on a worker thread;
* course-material ingestions cut off by a restart are marked failed at start-up;
* the app prints a ``[startup]`` line naming the backend.
"""
from __future__ import annotations

import asyncio
import io
import threading

import pytest
from fastapi import UploadFile

import fake_mongo
from src.retrieval import onnx_models
from src.retrieval.onnx_models import BACKEND_ENV, RENDER_ENV, get_model_backend


# --------------------------------------------------------------------------- #
# Backend default on Render
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("render, flag, expected", [
    (None, None, "torch"),       # local / eval runs: unchanged
    ("true", None, "onnx"),      # Render, service made without render.yaml
    ("true", "  ", "onnx"),      # blank counts as unset
    ("true", "torch", "torch"),  # an explicit choice still wins on Render
    (None, "onnx", "onnx"),
    ("", None, "torch"),         # RENDER present but empty is not Render
])
def test_backend_default_follows_render(monkeypatch, render, flag, expected):
    for name, value in ((RENDER_ENV, render), (BACKEND_ENV, flag)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert get_model_backend() == expected


def test_a_bad_backend_value_still_fails_on_render(monkeypatch):
    monkeypatch.setenv(RENDER_ENV, "true")
    monkeypatch.setenv(BACKEND_ENV, "tensorflow")
    with pytest.raises(ValueError):
        get_model_backend()


# --------------------------------------------------------------------------- #
# Memory logging
# --------------------------------------------------------------------------- #
def test_process_rss_reads_vmrss(tmp_path):
    status = tmp_path / "status"
    status.write_text("Name:\tpython\nVmPeak:\t  900000 kB\nVmRSS:\t  307200 kB\nThreads:\t4\n", encoding="ascii")
    assert onnx_models.process_rss_mb(str(status)) == pytest.approx(300.0)


@pytest.mark.parametrize("content", [None, "Name:\tpython\n", "VmRSS:\tlots kB\n"])
def test_process_rss_is_none_without_a_readable_vmrss(tmp_path, content):
    status = tmp_path / "status"
    if content is not None:
        status.write_text(content, encoding="ascii")
    assert onnx_models.process_rss_mb(str(status)) is None


def test_log_model_load_prints_backend_and_memory(monkeypatch, capsys):
    readings = iter([280.0, 412.5])
    monkeypatch.setattr(onnx_models, "process_rss_mb", lambda: next(readings))
    with onnx_models.log_model_load("sentence-encoder", "all-MiniLM-L6-v2", "onnx"):
        pass
    line = capsys.readouterr().out.strip()
    assert line.startswith("[models] loaded sentence-encoder all-MiniLM-L6-v2 backend=onnx")
    assert line.endswith("rss 280 MB -> 412 MB")


def test_log_model_load_without_proc(monkeypatch, capsys):
    monkeypatch.setattr(onnx_models, "process_rss_mb", lambda: None)
    with onnx_models.log_model_load("cross-encoder", "m", "torch"):
        pass
    assert capsys.readouterr().out.strip().endswith("rss n/a -> n/a")


def test_shared_onnx_loaders_log_once_per_model(monkeypatch, capsys):
    monkeypatch.setattr(onnx_models, "OnnxSentenceEncoder", lambda name: f"enc:{name}")
    monkeypatch.setattr(onnx_models, "OnnxCrossEncoder", lambda name, max_length: f"ce:{name}:{max_length}")
    onnx_models.get_onnx_sentence_encoder.cache_clear()
    onnx_models.get_onnx_cross_encoder.cache_clear()
    try:
        assert onnx_models.get_onnx_sentence_encoder("a") == "enc:a"
        assert onnx_models.get_onnx_sentence_encoder("a") == "enc:a"  # cached: no second load
        assert onnx_models.get_onnx_cross_encoder("c", 512) == "ce:c:512"
        lines = capsys.readouterr().out.strip().splitlines()
        assert [ln.split(" backend=")[0] for ln in lines] == [
            "[models] loaded sentence-encoder a", "[models] loaded cross-encoder c"]
        assert all("backend=onnx" in ln for ln in lines)
    finally:
        onnx_models.get_onnx_sentence_encoder.cache_clear()
        onnx_models.get_onnx_cross_encoder.cache_clear()


def test_torch_loaders_log_with_backend_torch(monkeypatch, capsys):
    from src.ingestion import pdf_pipeline
    from src.retrieval import cross_encoder, search

    monkeypatch.setattr(search, "_load_torch_sentence_transformer", lambda name: "st")
    monkeypatch.setattr(pdf_pipeline, "_load_torch_embedding_model", lambda name: "st-ingest")
    monkeypatch.setattr(cross_encoder, "_build_torch_cross_encoder", lambda name, n: "ce")
    caches = (search._get_torch_sentence_transformer, pdf_pipeline._get_torch_embedding_model,
              cross_encoder._load_torch_cross_encoder)
    for c in caches:
        c.cache_clear()
    try:
        assert search._get_torch_sentence_transformer("x") == "st"
        assert pdf_pipeline._get_torch_embedding_model("x") == "st-ingest"
        assert cross_encoder._load_torch_cross_encoder("y", 512) == "ce"
        lines = capsys.readouterr().out.strip().splitlines()
        assert len(lines) == 3 and all(ln.startswith("[models] loaded") and "backend=torch" in ln for ln in lines)
    finally:
        for c in caches:
            c.cache_clear()


# --------------------------------------------------------------------------- #
# Blocking work off the event loop
# --------------------------------------------------------------------------- #
def test_upload_ingests_on_a_worker_thread(monkeypatch):
    from src.api.controllers import documents_controller

    seen = {}

    def fake_ingest(student_id, file_name, data):
        seen.update(thread=threading.current_thread(), args=(student_id, file_name, data))
        return {"chunk_count": 3}

    monkeypatch.setattr(documents_controller, "ingest_upload", fake_ingest)

    async def run():
        seen["loop_thread"] = threading.current_thread()
        upload = UploadFile(file=io.BytesIO(b"%PDF-1.4 bytes"), filename="notes.pdf")
        return await documents_controller.upload_pdf_logic("s01", upload)

    assert asyncio.run(run()) == {"chunk_count": 3}
    assert seen["args"] == ("s01", "notes.pdf", b"%PDF-1.4 bytes")
    assert seen["thread"] is not seen["loop_thread"]


def test_ingest_upload_without_neo4j_is_a_500(monkeypatch):
    from fastapi import HTTPException

    from src.api.controllers import documents_controller

    monkeypatch.setattr(documents_controller, "get_neo4j_connection", lambda: None)
    with pytest.raises(HTTPException) as err:
        documents_controller.ingest_upload("s01", "notes.pdf", b"x")
    assert err.value.status_code == 500


def test_extract_concepts_runs_on_a_worker_thread(monkeypatch):
    from src.api.controllers.documents_controller import ExtractConceptsRequest
    from src.api.routes import documents_routes

    seen = {}

    def fake_logic(student_id):
        seen.update(thread=threading.current_thread(), student=student_id)
        return {"status": "ok"}

    monkeypatch.setattr(documents_routes, "extract_concepts_logic", fake_logic)

    async def run():
        seen["loop_thread"] = threading.current_thread()
        return await documents_routes.extract_concepts(ExtractConceptsRequest(),
                                                       {"role": "student", "user_id": "s01"})

    assert asyncio.run(run()) == {"status": "ok"}
    assert seen["student"] == "s01" and seen["thread"] is not seen["loop_thread"]


# --------------------------------------------------------------------------- #
# Interrupted course-material ingestions
# --------------------------------------------------------------------------- #
@pytest.fixture
def db(monkeypatch):
    return fake_mongo.install(monkeypatch)


def _material(db, mid, status, content_type="application/pdf"):
    db.course_materials.insert_one({"material_id": mid, "course_id": "c1", "content_type": content_type,
                                    "ingest_status": status, "ingest_error": None})


def test_restart_fails_unfinished_pdf_ingests_only(db, monkeypatch):
    from src.courses import materials

    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    for mid, status in (("a", "stored"), ("b", "ingesting"), ("c", "ingested"), ("d", "failed")):
        _material(db, mid, status)
    _material(db, "e", "not_pdf", content_type="image/png")

    assert materials.fail_interrupted_ingests() == 2
    by_id = {m["material_id"]: m for m in db.course_materials.find({})}
    for mid in ("a", "b"):
        assert by_id[mid]["ingest_status"] == "failed"
        assert by_id[mid]["ingest_error"] == materials.INTERRUPTED_ERROR
    assert by_id["c"]["ingest_status"] == "ingested" and by_id["c"]["ingest_error"] is None
    assert by_id["d"]["ingest_status"] == "failed" and by_id["d"]["ingest_error"] is None
    assert by_id["e"]["ingest_status"] == "not_pdf"
    assert materials.fail_interrupted_ingests() == 0  # nothing left to recover


def test_recovery_does_nothing_with_several_server_processes(db, monkeypatch):
    from src.courses import materials

    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    _material(db, "a", "ingesting")
    assert materials.fail_interrupted_ingests() == 0
    assert db.course_materials.find_one({"material_id": "a"})["ingest_status"] == "ingesting"


# --------------------------------------------------------------------------- #
# Start-up
# --------------------------------------------------------------------------- #
def test_startup_reports_backend_and_runs_recovery(monkeypatch, capsys):
    from fastapi.testclient import TestClient

    from src.api import server
    from src.courses import materials

    ran = threading.Event()
    monkeypatch.setattr(materials, "fail_interrupted_ingests", lambda: ran.set() or 0)
    monkeypatch.setenv(server.STARTUP_RECOVERY_ENV, "on")
    monkeypatch.delenv(RENDER_ENV, raising=False)
    monkeypatch.delenv(BACKEND_ENV, raising=False)
    with TestClient(server.app):
        assert ran.wait(5)
    out = capsys.readouterr().out
    assert "[startup] model backend=torch rss=" in out


def test_startup_recovery_can_be_switched_off(monkeypatch):
    from fastapi.testclient import TestClient

    from src.api import server
    from src.courses import materials

    ran = threading.Event()
    monkeypatch.setattr(materials, "fail_interrupted_ingests", lambda: ran.set() or 0)
    monkeypatch.setenv(server.STARTUP_RECOVERY_ENV, "off")
    with TestClient(server.app):
        pass
    assert not ran.wait(0.5)


def test_startup_recovery_survives_an_unreachable_mongodb(monkeypatch, capsys):
    from src.api import server
    from src.courses import materials

    def boom():
        raise RuntimeError("no MongoDB")

    monkeypatch.setattr(materials, "fail_interrupted_ingests", boom)
    server._recover_interrupted_ingests()  # must not raise
    assert "recovery skipped: no MongoDB" in capsys.readouterr().out
