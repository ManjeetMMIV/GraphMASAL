import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv

# Load env variables
load_dotenv()

# Phase 5: GRAPHMASAL_RETRIEVAL_GATE=v2 without a valid tau_gate calibration fails here, at start-up,
# not on the first chat turn (the graph itself is built lazily). Standard-library-only import.
from src.retrieval.tutor_retrieval import validate_gate_config  # noqa: E402

validate_gate_config()

# Fail at start-up on a bad GRAPHMASAL_MODEL_BACKEND value, not on the first chat turn or upload.
from src.retrieval.onnx_models import get_model_backend, process_rss_mb  # noqa: E402

MODEL_BACKEND = get_model_backend()
STARTUP_RECOVERY_ENV = "GRAPHMASAL_STARTUP_RECOVERY"  # "off" skips the MongoDB recovery job (tests)


def _recover_interrupted_ingests() -> None:
    try:
        from src.courses.materials import fail_interrupted_ingests

        fail_interrupted_ingests()
    except Exception as exc:  # MongoDB unreachable: the app still serves; the job retries next start
        print(f"[startup] interrupted-ingestion recovery skipped: {exc}", flush=True)


def startup_report() -> str:
    rss = process_rss_mb()
    return f"[startup] model backend={get_model_backend()} rss={'n/a' if rss is None else f'{rss:.0f} MB'}"


@asynccontextmanager
async def lifespan(_app):
    print(startup_report(), flush=True)
    if os.getenv(STARTUP_RECOVERY_ENV, "on").strip().lower() != "off":
        # On a thread: a slow or unreachable MongoDB must not delay the port opening.
        threading.Thread(target=_recover_interrupted_ingests, name="ingest-recovery", daemon=True).start()
    yield


# Initialize FastAPI
app = FastAPI(title="COMPASS API", version="1.0.0", lifespan=lifespan)

# Setup CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Import and include routers
from src.api.routes import (
    auth_routes,
    sessions_routes,
    graph_routes,
    documents_routes,
    teacher_routes,
    course_routes,
    media_routes,
    chat_routes,
    ui_routes
)

app.include_router(auth_routes.router)
app.include_router(sessions_routes.router)
app.include_router(sessions_routes.session_router)
app.include_router(graph_routes.router)
app.include_router(documents_routes.router)
app.include_router(teacher_routes.router)
app.include_router(course_routes.router)
app.include_router(course_routes.session_router)
app.include_router(media_routes.router)
app.include_router(chat_routes.router)
app.include_router(ui_routes.router)

# Mount static files (for css/js/audio/presentations)
REPO_ROOT = Path(__file__).resolve().parents[2]
public_dir = REPO_ROOT / "public"
audio_dir = public_dir / "audio"
presentations_dir = public_dir / "presentations"

# Ensure all static directories exist before mounting
public_dir.mkdir(parents=True, exist_ok=True)
audio_dir.mkdir(parents=True, exist_ok=True)
presentations_dir.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=str(public_dir)), name="static")
app.mount("/audio", StaticFiles(directory=str(audio_dir)), name="audio")
app.mount("/presentations", StaticFiles(directory=str(presentations_dir)), name="presentations")

if __name__ == "__main__":
    import uvicorn
    # Render binds to $PORT
    port = int(os.environ.get("PORT", 10000))
    uvicorn.run("src.api.server:app", host="0.0.0.0", port=port, reload=True)
