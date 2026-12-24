# COMPASS app image (used by deploy/oracle/docker-compose.yml; works on arm64 and amd64).
# The app runs both models with ONNX Runtime (src/retrieval/onnx_models.py), the path checked
# against torch in run onnx_parity-20261223-052038-ebe7aa2-s42. torch stays installed because
# requirements.txt pins it for the eval code; the app never imports it on the onnx backend.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/app/.cache/huggingface \
    GRAPHMASAL_MODEL_BACKEND=onnx

WORKDIR /app

# Dependencies first, so a code-only change does not reinstall them.
# CPU-only torch first: the PyPI wheel on amd64 pulls several GB of CUDA libraries.
COPY requirements.txt .
RUN pip install torch==2.10.0 --index-url https://download.pytorch.org/whl/cpu \
 && pip install -r requirements.txt

COPY . .

# Bake both ONNX models into the image, so start-up needs no Hugging Face Hub call.
RUN python -m src.retrieval.onnx_models --prefetch

# Run as a non-root user. The media folders are owned by it, so the named volumes mounted
# there (deploy/oracle/docker-compose.yml) start out writable.
RUN useradd --create-home --uid 1000 compass \
 && mkdir -p public/audio public/presentations \
 && chown -R compass:compass /app
USER compass

EXPOSE 8000

# Not `python main.py`: main.py turns on auto-reload whenever RENDER is unset.
# One worker = one copy of the models in memory. Proxy headers come from Caddy.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--proxy-headers", "--forwarded-allow-ips", "*", "--timeout-keep-alive", "75"]
