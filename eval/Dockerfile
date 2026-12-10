# syntax=docker/dockerfile:1
# RootTrail eval image (roottrail-eval): release-gate hook Job and memory-promotion CronJob.
# Build from the repo root:  docker build -f eval/Dockerfile -t roottrail-eval:local .
# Editable workspace install, so the `testing` fixtures (FixtureConnector) the harness replays
# through are importable. This image is never deployed as roottrail-api or roottrail-worker.

ARG PYTHON_IMAGE=python:3.13.13-slim-bookworm

FROM ghcr.io/astral-sh/uv:0.11.19 AS uv

FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.13 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
COPY backend/packages backend/packages
COPY eval eval
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package roottrail-eval

FROM ${PYTHON_IMAGE} AS runtime
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
# The editable install points at the workspace sources, so they keep their build path.
COPY --from=builder /app /app
WORKDIR /app
USER 10001:10001
ENTRYPOINT ["roottrail-eval"]
