# ADR-022: Python backend (Python 3.13 uv workspace, FastAPI, Pydantic AI)

- **Status**: Accepted
- **Date**: 2026-12-10
- **Deciders**: Product owner; constitution amendment v1.2.0 approved by the tech lead and product
  lead (Governance)
- **Covers**: P13, R25; constitution v1.2.0 (Engineering Standards, Stack and Quality)
- **Relations**: Supersedes the technology parts of ADR-001, ADR-005 and ADR-006

## Context

The previous plan built the backend in Java 21 / Spring Boot / Spring AI / Gradle, with module
boundaries enforced by Gradle modules and ArchUnit and migrations by Flyway. The team's skills and
the ML/LLM ecosystem (model clients, vLLM tooling, evaluation and redaction libraries) are
Python-first. The spec stays technology-agnostic; no requirement changes.

## Decision

- **Language and build**: Python 3.13 (installed with `uv python install 3.13`); a uv workspace
  (root `pyproject.toml`, committed `uv.lock`) with 8 member packages under `backend/packages/`
  (`roottrail-domain`, `-connectors`, `-safety`, `-llm`, `-investigation`, `-knowledge`,
  `-delivery`, `-app`; hatchling) plus `eval/` (`roottrail-eval`).
- **Web and data**: FastAPI on Uvicorn, Pydantic v2, pydantic-settings; SQLAlchemy 2 (async) +
  psycopg 3 + pgvector-python; Alembic (ADR-005); httpx (async).
- **Models**: Pydantic AI for typed structured output (tool execution off) and the `openai` client
  for embeddings, both only in `roottrail_llm`; our own explicit state machine for the pipeline.
- **Security and observability**: Authlib OIDC BFF, official MCP Python SDK, OpenTelemetry Python
  SDK, structlog JSON with a redaction processor.
- **Processes**: two Deployments from `roottrail-app`: `roottrail-api` and `roottrail-worker`; Jobs
  for the Alembic migration hook, the content-audit CronJob and the `roottrail-eval` Jobs.
- **Quality**: ruff, pyright strict, import-linter (replaces ArchUnit), pytest, Hypothesis,
  testcontainers-python, respx, pytest-httpserver.
- **Image**: multi-stage `python:3.13-slim` (or distroless/Chainguard if feasible), venv from
  `uv sync --frozen --no-dev --no-editable --package roottrail-app`, non-root, read-only root file
  system; no `testing` sub-packages and no `roottrail-eval`.
- Architecture, the 8 packages, the safety model, behaviour, FR/SC numbers, data-model semantics,
  the API contract and the UI (React 19 + Vite + TypeScript, pnpm) are unchanged.

## Consequences

### Positive

- Typed, validated model outputs from the same Pydantic models that define the API and connector
  SPI; faster prompt and pipeline iteration; one stack with the `eval/` harness.

### Negative

- Compile-time module boundaries are replaced by import-linter contracts and pyright strict in CI.
- Virtual threads are replaced by asyncio tasks with `asyncio.timeout()` and `TaskGroup`; all I/O
  must be async to keep the deadline and 10 s halt behaviour.
- The separate worker process adds a second Deployment and scaling knob; tasks.md was rewritten.

## Alternatives considered

- *Stay on Java 21 / Spring Boot*: rejected; the team is faster in Python, Spring AI's structured
  output and model support lag the Python libraries, and the evaluation and redaction tooling is
  Python anyway.
- *Go*: rejected; weaker LLM and structured-output ecosystem, more boilerplate for typed JSON
  models, less team experience.
- *TypeScript / Node*: rejected; thinner ML/evaluation ecosystem, runtime validation needs a
  separate schema layer (zod), less mature Postgres/pgvector, Kubernetes and redaction tooling.
- *Python with LangChain/LangGraph instead of our own state machine + Pydantic AI*: rejected;
  hidden control flow and framework-driven tool execution conflict with plan-then-execute and with
  auditable, replayable steps; large dependency surface.
- *Python with Django*: rejected; synchronous ORM and request model by default, an ORM that hides
  PostgreSQL-specific DDL, admin/templates not needed.
- *Single process running API and worker*: rejected; investigations would compete with webhook
  intake for the event loop and CPU (intake target p95 < 300 ms).

## References

- [research.md R25](../../specs/001-investigate-mvp/research.md#r25-backend-language-switch-java--python-product-owner-2026-12-10)
- [plan.md, P13](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md, Clarifications session 2026-12-10](../../specs/001-investigate-mvp/spec.md#session-2026-12-10)
- [Constitution, Engineering Standards](../../.specify/memory/constitution.md#engineering-standards)
- ADR-001, ADR-005, ADR-006
