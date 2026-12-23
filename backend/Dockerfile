# syntax=docker/dockerfile:1
# Backend images: one dependency layer, three targets.
#   api     FastAPI (uvicorn). No LibreOffice.
#   worker  ingestion worker = api + LibreOffice Writer (headless) + fonts for legacy .doc
#   test    worker + tests/ and scripts/ (pytest inside the containerized environment)
# Every Python dependency is pinned with hashes in requirements.lock (uv pip compile
# --universal), and all of them ship wheels for linux/arm64 and linux/amd64, so no
# compiler is installed. No secrets are baked in: configuration comes from the environment.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ---------------------------------------------------------------- dependencies
FROM ${PYTHON_IMAGE} AS deps
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
COPY requirements.lock /tmp/requirements.lock
RUN /opt/venv/bin/pip install --require-hashes --no-deps -r /tmp/requirements.lock

# ---------------------------------------------------------------- api
FROM ${PYTHON_IMAGE} AS api
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/app \
    UPLOAD_DIR=/data/uploads \
    EMBEDDING_CACHE_DIR=/data/models
# Unprivileged runtime user. /data/* are volume mount points; a new named volume
# inherits this ownership, so the app can write uploads and the model cache.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /home/app --create-home --shell /usr/sbin/nologin app \
 && mkdir -p /data/uploads /data/models \
 && chown -R app:app /data
COPY --from=deps /opt/venv /opt/venv
WORKDIR /app
# Code is owned by root and read-only for the app user.
COPY app ./app
COPY migrations ./migrations
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)"]
# Exec form: uvicorn is PID 1's child under `init: true` and gets SIGTERM directly.
# --proxy-headers: trust X-Forwarded-* from Nginx (the only thing that can reach this port).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-server-header"]

# ---------------------------------------------------------------- worker
FROM api AS worker
USER root
# Headless LibreOffice Writer (no X11/GUI packages) + metric-compatible fonts so
# converted page numbers match what Word would lay out as closely as possible.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libreoffice-writer-nogui fonts-liberation2 fonts-dejavu-core fonts-crosextra-carlito fonts-crosextra-caladea \
 && rm -rf /var/lib/apt/lists/*
USER app
HEALTHCHECK NONE
CMD ["python", "-m", "app.worker"]

# ---------------------------------------------------------------- test
FROM worker AS test
# Calc only for a test fixture (it generates an .xls renamed to .doc); not in production images.
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-calc-nogui \
 && rm -rf /var/lib/apt/lists/*
USER app
ENV PYTEST_ADDOPTS="-p no:cacheprovider"
COPY tests ./tests
COPY scripts ./scripts
CMD ["python", "-m", "pytest", "-q"]
