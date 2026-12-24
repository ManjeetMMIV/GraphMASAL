"""Static checks on the Oracle Cloud deployment files (Dockerfile, .dockerignore, compose, Caddyfile).

Docker is not needed: these read the files as text (and the compose file as YAML when PyYAML is
installed) and pin the settings the deployment depends on.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ORACLE_DIR = REPO_ROOT / "deploy" / "oracle"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _dockerignore_patterns() -> list[str]:
    lines = _read(REPO_ROOT / ".dockerignore").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def test_dockerfile_uses_onnx_backend_and_no_reload():
    text = _read(REPO_ROOT / "Dockerfile")
    assert "GRAPHMASAL_MODEL_BACKEND=onnx" in text
    assert "python -m src.retrieval.onnx_models --prefetch" in text
    cmd = re.search(r"^CMD (.+?)(?:\n\S|\Z)", text, flags=re.M | re.S)
    assert cmd is not None, "Dockerfile has no CMD"
    assert '"uvicorn", "main:app"' in cmd.group(1)
    assert "--reload" not in cmd.group(1)
    assert '"--workers", "1"' in cmd.group(1)
    # CPU-only torch wheel (the default amd64 wheel pulls CUDA libraries).
    assert "download.pytorch.org/whl/cpu" in text


def test_dockerignore_keeps_secrets_out_and_runtime_thresholds_in():
    patterns = _dockerignore_patterns()
    assert ".env" in patterns
    assert "eval/*" in patterns
    # src/retrieval/tutor_retrieval.py reads the gate thresholds from eval/thresholds at run time.
    assert "!eval/thresholds" in patterns
    assert (REPO_ROOT / "eval" / "thresholds" / "retrieval_gate_v2.json").is_file()
    for needed in ("src", "public", "data", "data_md", "main.py", "requirements.txt"):
        assert needed not in patterns, f"{needed} must be in the image"


def test_caddyfile_streams_sse_unbuffered():
    text = _read(ORACLE_DIR / "Caddyfile")
    assert "{$COMPASS_DOMAIN}" in text
    assert "reverse_proxy app:8000" in text
    assert re.search(r"flush_interval\s+-1", text)


def test_caddy_upload_limit_is_above_app_limit():
    from src.courses import materials

    text = _read(ORACLE_DIR / "Caddyfile")
    match = re.search(r"max_size\s+(\d+)MB", text)
    assert match is not None
    assert int(match.group(1)) * 1024 * 1024 > materials.MAX_BYTES


def test_compose_mounts_media_and_pins_backend():
    yaml = pytest.importorskip("yaml")
    compose = yaml.safe_load(_read(ORACLE_DIR / "docker-compose.yml"))
    app = compose["services"]["app"]
    mounts = {volume.split(":", 1)[1] for volume in app["volumes"]}
    assert {"/app/public/audio", "/app/public/presentations"} <= mounts
    assert app["environment"]["GRAPHMASAL_MODEL_BACKEND"] == "onnx"
    assert app["env_file"] == ["../../.env"]
    assert "ports" not in app, "the app must be reachable only through Caddy"
    caddy = compose["services"]["caddy"]
    assert set(caddy["ports"]) == {"80:80", "443:443"}
    assert any(volume.endswith(":/data") for volume in caddy["volumes"])


def test_setup_script_opens_web_ports():
    text = _read(ORACLE_DIR / "setup.sh")
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text
    assert "for port in 80 443" in text
    assert "deploy/oracle/docker-compose.yml" in text
