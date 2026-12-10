# syntax=docker/dockerfile:1
# RootTrail backend image: roottrail-api and roottrail-worker (and `roottrail-worker job ...`).
# Build from the repo root:  docker build -f backend/Dockerfile -t roottrail-backend:local .
# The runtime venv holds roottrail-app and its runtime dependencies only (no dev group, no
# roottrail-eval, no editable installs, so the `testing` sub-packages excluded from the wheels are
# absent); checked by backend/packages/app/tests/integration/test_runtime_image.py (marker image).

ARG PYTHON_IMAGE=python:3.13.13-slim-bookworm

FROM ghcr.io/astral-sh/uv:0.11.19 AS uv

FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.13 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Workspace metadata first (all members must be present for the frozen lock), then the sources.
COPY pyproject.toml uv.lock .python-version ./
COPY eval/pyproject.toml eval/pyproject.toml
COPY backend/packages backend/packages
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package roottrail-app

FROM ${PYTHON_IMAGE} AS runtime
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY --from=builder /app/.venv /app/.venv
WORKDIR /app
# Non-root numeric UID/GID; the root filesystem is mounted read-only at runtime (Helm sets
# readOnlyRootFilesystem), nothing in /app is written after the build.
USER 10001:10001
EXPOSE 8080 9464
CMD ["roottrail-api"]
