# Implementation Plan: RootTrail Investigate MVP

**Branch**: `001-investigate-mvp` | **Date**: 2026-12-09 | **Spec**: [spec.md](./spec.md)

**Input**: Feature specification from `/specs/001-investigate-mvp/spec.md` (clarified in sessions
2026-12-08, 2026-12-09 and 2026-12-10)

**Note**: This template is filled in by the `/speckit-plan` command; its definition describes the execution workflow.

## Summary

When an Alertmanager or Grafana alert fires for a pilot service, RootTrail records and
deduplicates/correlates it, queues one investigation per alert group and runs a fixed, auditable
agent pipeline: **plan → gather evidence (deterministic, policy-checked, redacted, read-only
connectors) → hypothesise → adversarially verify → rank/calibrate → report**. The ranked,
evidence-cited RCA (or "insufficient evidence") is posted to Mattermost (a private channel in
shadow mode, the incident channel in assist mode) with inline buttons for grading and usefulness, and
is shown in a React web UI with the full append-only, hash-chained trace. Grades feed KPIs and
incident memory (pgvector), which a one-time redacted import of historical incidents also seeds,
together with the replay benchmark that gates releases.

Technically (backend switched from Java to Python by the product owner on 2026-12-10, research
R25, decision P13): a Python 3.13 modular monolith in a uv workspace (`backend/packages/<module>`,
8 member packages with import-linter-enforced boundaries) run as two processes, `roottrail-api`
(FastAPI on Uvicorn; holds no connector or model credentials and reaches only Postgres, the
IdP, the OTel Collector and, for the three callback follow-ups only, Mattermost, P18) and
`roottrail-worker` (asyncio worker on a Postgres queue that also
executes `/mcp` tool calls as queued worker calls, P15); our own explicit
agent state machine with Pydantic AI for typed structured outputs from self-hosted open-weight
models on the platform team's shared in-boundary vLLM service through a per-role model gateway;
PostgreSQL + pgvector (CloudNativePG cluster in the RootTrail namespace) through SQLAlchemy 2
(async) with Alembic migrations run by a Helm hook Job; Postgres-native queue/kill-switch
signalling; OpenTelemetry instrumentation; OIDC SSO (Authlib BFF at `/auth/login`, `/auth/callback`,
`/auth/logout`, session cookie `roottrail_session`, P17); Helm charts in `deploy/` (including the
sampled content-audit CronJob under its own read-only DB role, P16); and an
RCA evaluation harness in `eval/` (a separate workspace member). The UI is unchanged: React + Vite +
TypeScript with an API client generated from `contracts/openapi.yaml`. Decisions and rejected
alternatives are in [research.md](./research.md).

## Technical Context

**Language/Version**: Python 3.13 (backend, agents, MCP, eval harness; installed and pinned by uv,
`.python-version`); TypeScript 5.9 strict (UI; pinned `~5.9.3`, because `latest` now resolves
to TypeScript 7)

**Primary Dependencies**: FastAPI + Uvicorn (REST, intake webhooks, Mattermost callbacks), Pydantic
v2 + pydantic-settings (models, validation, configuration), Authlib (OIDC BFF) with server-side
sessions in Postgres, SQLAlchemy 2 (async) + psycopg 3 + pgvector-python, Alembic, Pydantic AI as
`pydantic-ai-slim[openai]` (only the OpenAI-compatible provider, no external model providers;
typed structured output from the OpenAI-compatible vLLM endpoint, tool execution off, JSON Schema
guided decoding) and the `openai` client (embeddings), both confined to `roottrail_llm`; httpx
(Prometheus, Alertmanager, Mattermost), elasticsearch-py / opensearch-py, the official `kubernetes`
client, the git CLI through an allow-listed subprocess wrapper (research R15), the official MCP
Python SDK (`mcp`), OpenTelemetry Python SDK + FastAPI/SQLAlchemy/httpx instrumentation and OTLP
exporter, structlog (JSON logs with a redaction processor), jsonschema (import bundle); UI: React
19, Vite, TanStack Query + Router, openapi-typescript generated client. Versions pinned in the
committed `uv.lock` (workspace root) and `ui/pnpm-lock.yaml`.

**Storage**: PostgreSQL 16+ with `vector` (pgvector ≥ 0.7, HNSW) for all persistent data (config,
alerts, investigations, append-only trace, evidence, grades, memory embeddings, benchmark, audit,
sessions), provisioned in-cluster by the CloudNativePG operator in the RootTrail namespace (HA
cluster, scheduled backups, pgvector-enabled image; see Platform decisions). Weekly partitions for `trace_step`/`evidence_item` (1-year retention) and monthly partitions
for `audit_event` (separate audit retention, default 7 years) (R16). No other datastore.

**Testing**: pytest + pytest-asyncio, testcontainers-python (PostgreSQL+pgvector, Elasticsearch,
OpenSearch, k3s; image tags pinned in `roottrail_app.testing.images` and, where the local stack
runs the same product, identical to `deploy/local/compose.yaml`: `pgvector/pgvector:0.8.0-pg16`,
Elasticsearch 8.17.0, Mattermost 10.5.1, checked by a test; tasks T004a), respx and
pytest-httpserver (Prometheus, vLLM, Alertmanager silences and **Mattermost**: fast, no Docker; plus
one optional Mattermost Testcontainer smoke test outside `check`), k3s Testcontainer for the
Kubernetes connector, import-linter contracts (package and sub-package boundaries, R21), Hypothesis
(redaction property tests), ruff (lint + format) and pyright strict (`include` is the explicit
list of the 8 package `src` directories plus `eval/src`, because pyright does not expand a `*` in
the middle of a path); pytest `addopts` include `--import-mode=importlib --strict-markers` and
`filterwarnings = ["error"]` (an unregistered marker or any warning fails the run); developer
shortcuts as poethepoet tasks (`uv run python -m poethepoet check`; Windows Smart App Control
blocks the uv `.exe` launchers, so every task runs `python -m <tool>`); an OpenAPI drift check
(FastAPI-generated schema vs `contracts/openapi.yaml`); connector contract test suite
(contracts/connector-spi.md); reusable Chat Delivery SPI contract suite
(contracts/chat-delivery-spi.md, D1-D8); a nightly concurrency load test (10 concurrent
investigations, fixture connector, stub model; SC-001); safety test suite (Docker-based safety and
integration tests run in the backend `check` in CI; no marker excludes them); Vitest + Testing
Library and Playwright for UI; RCA evaluation harness in `eval/` (R17).

**Target Platform**: Linux containers on our Kubernetes (cloud or on-prem, air-gap capable),
deployed by Helm; dev on Windows 11 (pwsh, Docker Desktop 29.10.1 + WSL 2, installed; the local
stack in `deploy/local/` runs).

**Project Type**: Web service (modular monolith built once, run as two processes: `roottrail-api`
and `roottrail-worker`) with SPA web UI, Helm deployment and an offline evaluation harness.

**Performance Goals**: median alert-to-RCA-posted < 10 min (default investigation budget 8 min wall
clock, 45 s report reserve); kill switch halts all activity < 10 s (target < 3 s); webhook intake p95
< 300 ms; investigation list p95 < 1 s at 100k investigations; up to 10 concurrent investigations per
deployment (configurable).

**Constraints**: no runtime dependency outside our boundary (egress NetworkPolicy; model base URLs
validated against allowed in-cluster/private CIDRs); strictly read-only connectors; redaction before
any model call or persistence; immutable trace; 1-year retention then purge for traces, evidence,
grades and RCAs; audit events kept for a configurable period (default 7 years, FR-035); English only.

**Scale/Scope**: 3-5 pilot services; assume ≤ 1,000 alert notifications/day and ≤ 200
investigations/day; ~50-200 trace steps and ≤ 60 evidence items per investigation (≈ 15M trace rows
per year worst case); ~10 UI screens; viewer population = engineers on pilot services, each scoped to their services by owning SSO groups (FR-040).

No `NEEDS CLARIFICATION` items remain: the spec clarifications (sessions 2026-12-08, 2026-12-09
and 2026-12-10) are resolved in the spec, and all technical unknowns are resolved in
[research.md](./research.md) (R1-R26).

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

Evaluated against `.specify/memory/constitution.md` v1.3.0 (v1.1.0, amended 2026-12-09: Principle II
allows a clearly labelled "UNVERIFIED - partial" RCA when verification could not run despite a
reserved verifier budget; v1.2.0, amended 2026-12-10: Engineering Standards stack is Python 3.13 /
FastAPI / Pydantic AI / uv workspace; v1.3.0, amended 2026-12-10: Principle III allows an autonomy
gate to be bypassed only by a time-limited, dual-approval, audited, automatically expiring
waiver), and re-checked after the product owner's 2026-12-10 decisions
(P10-P12: approved chat-message write type confirmed, postmortem attachment FR-043, shadow-to-assist
accuracy gate FR-044, minimum budgets and refuted-leader re-verification confirmed; P13: Python
backend; P14: dual-approval assist-gate waiver FR-045; P15: MCP tool calls executed by the worker,
API without connector credentials; P16: content-audit CronJob with the read-only `roottrail_auditor`
role; P17: renamed auth endpoints and session cookie; P18: narrow `roottrail-api` egress to
Mattermost for the three callback follow-ups; P19: Principle III waiver rule, waiver validity
bounds and auto-cancellation of half-approved waivers).

| # | Gate | Pre-design | Post-design | How the design satisfies it |
|---|---|---|---|---|
| I | Runs inside our boundary; no runtime SaaS; self-hosted models via abstraction; assets in our stores | PASS | PASS | All components in our K8s; models served by the platform team's shared in-boundary vLLM service (RootTrail is a client); Mattermost and Alertmanager self-hosted; `roottrail_llm` is the only model path (R7; Pydantic AI and `openai` imports allowed only there, import-linter R21); egress NetworkPolicy + base-URL CIDR validation; memory/benchmark/audit in Postgres |
| II | Every claim cites evidence; insufficient evidence first-class; confidence + adversarial verification | PASS | PASS | Citation IDs validated mechanically, uncited hypotheses dropped (R1, agent-structured-outputs); `INSUFFICIENT_EVIDENCE` outcome; VERIFY phase with distinct prompt/model route and a verifier budget reserved before GATHER (R1, R5); a refuted leader triggers one bounded re-verification of the new leader, and rank 1 of a VERIFIED RCA is always `supported`/`weakened`, else `INSUFFICIENT_EVIDENCE` (R1 "Refuted leader"); if VERIFY is still skipped (kill switch, hard deadline) the RCA is labelled "UNVERIFIED - partial", confidence capped, excluded from accuracy KPIs and benchmark accuracy (FR-037, II v1.1.0); calibrated confidence (R19) |
| III | Read-only unless policy grants; autonomy per action/service; instant revocation; policy as code | PASS | PASS | No write tools exist for investigated systems; the only write action type is the bot's chat messages to a service's configured channels (FR-006), granted per service by onboarding and posting mode, checked by a `safety.policy` Mattermost allow-list guard and audited as `EXTERNAL_CALL` `WRITE` with `approved=true` (any other write counts as an unapproved action; confirmed by the product owner 2026-12-10); exposure of RCAs to the incident channel (assist mode) is a per-service grant **justified by measured accuracy**: SHADOW → ASSIST only through the FR-044 accuracy gate (≥ 50% top-1 over ≥ 20 graded shadow-mode RCAs, from stored grades) plus an operator's audited reason, refused (409, `POSTING_MODE_CHANGE_REFUSED`) otherwise, and revocable instantly (ASSIST → SHADOW always allowed) (R24, P11); the only exception is the **dual-approval assist-gate waiver** (FR-045, P14, P19), which is exactly the autonomy-gate waiver that Principle III (constitution v1.3.0) explicitly allows: time-limited (default 90 days, configurable 1-365), approved by the tech-lead and product-lead groups (two distinct authenticated approvals, each with a reason), audited, expiring automatically (the service then reverts to SHADOW unless the gate is met or a renewal is active); a waiver left with one approval is `CANCELLED` automatically after 7 days (configurable, audited); the measured accuracy is still computed, shown and stored with every approval, activation and switch, and ASSIST → SHADOW stays instantly available; the `safety.policy` package validates every query intent against service scope; the acknowledgement poller only reads Alertmanager silences (`GET`, allow-listed, R20); scope and budgets are versioned config (Helm values + audited service config); kill switch revokes instantly (R11). No autonomy is granted in this feature |
| IV | Replay benchmark scores every release; no regression without waiver; KPIs computable from stored data | PASS | PASS | `eval/` harness + synthetic CI suite + in-cluster pilot suite; baseline/waiver recorded in `benchmark_run` (R17), waiver file `eval/baselines/waivers/` for the CI synthetic suite (CODEOWNERS: tech lead and product lead); **release gate**: every release candidate runs the pilot suite (our own past incidents) before promotion to the pilot environment, blocked on regression unless `benchmark_run.waiver` holds authenticated approvals from the configured tech-lead and product-lead groups, and the report is published per release (`/admin/benchmark-runs`, R17); KPI SQL over stored data + monthly snapshots (R20); auto-triage now computable from stored acknowledgement time and source per alert (FR-036) |
| V | Outcomes, grades, corrections, postmortems captured; provenance; learned artifacts reach production only through the benchmark gate; comparability check | PASS | PASS | Every investigation outcome → `incident_memory_entry` (`INVESTIGATION_OUTCOME`), grades and corrections → `GRADED_INVESTIGATION` entries superseding it (provenance, source_ref) (FR-032); **postmortems**: historical ones through the one-time import (R6), post-launch ones attached by the resolver when grading in the web UI or the Mattermost dialog, redacted, stored on `grade` and carried into a superseding `PENDING` `GRADED_INVESTIGATION` entry (`postmortem_url`/`postmortem_text`; links never fetched) that passes the same promotion gate (FR-043, R23, P10); **batch promotion gate** (FR-042, R22, P9): new entries are `PENDING` and not retrieved; a scheduled `MEMORY_PROMOTION` replay-benchmark run (default daily) promotes the batch to `ACTIVE` only without regression or with a recorded waiver, else `REJECTED` with a report; retrieval reads `ACTIVE` only; memory leads must be supported by current evidence (R8); learned artifacts limited to memory entries in MVP |
| VI | OTel for own telemetry; MCP for agent tools; A2A for federation; pluggable connectors | PASS (with justified deviation) | PASS (with justified deviation) | OTel Python SDK with FastAPI/SQLAlchemy/httpx instrumentation (R10); connector SPI (`roottrail_connectors.spi`, isolated by import-linter contracts) + chat-delivery SPI + alert-intake normaliser; tools published over MCP (`/mcp` on `roottrail-api`, which authenticates, authorises and validates each call against the tool schemas and enqueues an MCP tool-call job that `roottrail-worker` executes through the same policy → tracing → redaction → connector path, P15, R18) but invoked in-process by the internal pipeline (see Complexity Tracking #1); A2A not applicable (no federation in this feature) |
| VII | Read-only creds + policy; untrusted input isolation; redaction tested; immutable full audit; kill switch; budgets | PASS | PASS | All in the `safety` module, one tested package each: read-only RBAC/tokens + wire-level allow-list guard (connector-spi C7); credentials only where they are used: connector Secrets, the vLLM API keys and the read-only Kubernetes ServiceAccount are mounted only in `roottrail-worker`; `roottrail-api` (the HTTP-facing process) holds none of them (P15); the Mattermost bot token is mounted in the worker and in the API, where it serves only the three callback follow-ups (user lookup, dialog open, ephemeral Confirm), enforced by an allow-listed method + path guard in code (`MattermostCallbackClient`) and a NetworkPolicy egress rule; API egress is Postgres, the IdP, the OTel Collector and Mattermost (P18); sampled secret/PII audits run in a separate CronJob under the SELECT-only `roottrail_auditor` role (P16, SC-007, SC-012); plan-then-execute isolation + delimited data channel (R2); single redaction choke point with tests (R3); append-only hash-chained `trace_step` + `audit_event`, audit events retained 7 years by default (R10, R16, FR-035); kill switch via LISTEN/NOTIFY < 10 s, failing closed when its state cannot be confirmed (R11, FR-038); reserve-then-settle in-memory budget ledger checkpointed to the investigation row (R5); user-bound single-use Mattermost callbacks (R13, FR-039); per-service access control with a read-all auditor role (R14, FR-040); webhook allow-list, rate limit and per-service hourly cap (R4, FR-041) |
| ES-Stack | Python 3.13 (strict type checking), FastAPI, Pydantic v2, Pydantic AI behind the model abstraction, official MCP Python SDK; TS strict/React/Vite; Postgres+pgvector with versioned migrations; uv workspace + committed `uv.lock`; pnpm workspace + lockfile; Helm with probes, limits, least-privilege RBAC; model per task via config (constitution v1.2.0) | PASS | PASS | As fixed (P13, R25); Alembic (R9) in a Helm post-install/pre-upgrade Job under a dedicated migration DB role, runtime role without DDL; `ui/` is a pnpm workspace; chart includes probes, limits, the read-only ServiceAccount `roottrail-reader` (used only by `roottrail-worker`; `roottrail-api` has its own ServiceAccount without RBAC and `automountServiceAccountToken: false`), NetworkPolicy for both Deployments (`roottrail-api`, `roottrail-worker`); the image is a slim/distroless Python 3.13 image with a uv-built venv, non-root, read-only root file system; the Jobs (Alembic migrate hook; the sampled content-audit CronJob `roottrail-content-audit` under the SELECT-only `roottrail_auditor` role, P16; eval, release-gate and memory-promotion benchmark Jobs) also carry resource requests/limits, a non-root securityContext and their own least-privilege ServiceAccount (no Kubernetes API rights, `automountServiceAccountToken: false`, only the Secrets they need) |
| ES-Testing | Connector contract tests; Testcontainers; eval harness for RCA changes; safety tests every change; regression tests | PASS | PASS | Contract suite C1-C9 (`roottrail_connectors.testing`, excluded from the runtime wheel), incl. the Alertmanager silences reader (C5/C6 N/A, connector-spi.md); Chat Delivery SPI contract suite D1-D8 (`roottrail_delivery.testing`); injection corpus over evidence, memory leads, import and postmortem text; testcontainers-python for all infra (Docker-based safety tests run in CI `check`, never skipped by a marker); `eval` in CI; safety suite (per `roottrail_safety` sub-package) and import-linter boundary contracts in the backend `check` (quickstart §3) |
| ES-Quality | Versioned, documented public interfaces; structured logs w/o secrets; static analysis; justified modules/deps | PASS | PASS | `/api/v1` OpenAPI, Connector SPI v1, Chat Delivery SPI v1, MCP tools v1, import schema v1; JSON logs via structlog with a redaction processor; ruff (lint + format) + pyright strict + import-linter + ESLint/tsc; OpenAPI drift check keeps `/api/v1` contract-first; 8 workspace packages, each justified in the module table below (simplicity first; no longer a deviation) |
| Workflow | Spec Kit flow; ADRs for significant decisions; security review for credentials/policy/redaction/kill switch | PASS | PASS | ADRs for the decisions already made are written in Phase 1 (tasks T185), before implementation (see below); the whole `safety` module (redaction, policy, budget, kill switch, trace/audit incl. audit retention) and connector credential handling flagged for security & risk partner review; the security review also sets the final audit retention |

**Result**: Gates pass. One justified deviation (MCP in-process invocation) and the separate `eval/`
build are recorded in Complexity Tracking; the module count (8) is justified in the module table and
is no longer a deviation. No unjustified violations; no ERROR.

ADRs to write in Phase 1 (the decisions are already made): ADR-001 modular monolith, 8 workspace packages and
import-linter-enforced package boundaries, run as an API and a worker process; ADR-002 fixed agent pipeline (plan-then-execute) vs. ReAct; ADR-003
prompt-injection isolation model; ADR-004 Postgres for queue, kill-switch signalling and append-only trace; ADR-005 Alembic migrations; ADR-006
model routing by task role; ADR-007 Mattermost delivery and callback signing; ADR-008 retention by
partition drop and tombstones, with separate audit-event retention; ADR-009 acknowledgement sources
for the auto-triage KPI; plus ADR-010 to ADR-025 for FR-037 to FR-045 and decisions P1 to P19 (see
"ADR coverage of later decisions" below).

## Project Structure

### Documentation (this feature)

```text
specs/001-investigate-mvp/
├── spec.md
├── plan.md              # This file (/speckit-plan command output)
├── research.md          # Phase 0 output (/speckit-plan command)
├── data-model.md        # Phase 1 output (/speckit-plan command)
├── quickstart.md        # Phase 1 output (/speckit-plan command)
├── contracts/           # Phase 1 output (/speckit-plan command)
│   ├── openapi.yaml                              # REST /api/v1 (UI, intake webhooks, Mattermost callbacks, admin import)
│   ├── connector-spi.md                          # Connector SPI v1 + read-only allow-lists + contract-test matrix
│   ├── chat-delivery-spi.md                      # Chat Delivery SPI v1 + Mattermost mapping and message layout
│   ├── agent-structured-outputs.md               # QueryPlan, HypothesisSet, VerifierFinding schemas; prompt envelope
│   ├── mcp-tools.md                              # Read-only MCP tool surface
│   └── historical-incident-import.v1.schema.json # One-time import bundle format
├── checklists/requirements.md
└── tasks.md             # Phase 2 output (/speckit-tasks command - NOT created by /speckit-plan)
```

### Source Code (repository root)

```text
pyproject.toml                         # uv workspace root (virtual): members backend/packages/*, eval; dev dependency group;
                                       # shared config for ruff, pyright (strict), pytest (markers integration, load,
                                       # mattermost_smoke, image), import-linter contracts (R21), alembic (script_location)
uv.lock                                # committed lockfile: every Python dependency version pinned centrally
.python-version                        # 3.13 (installed by `uv python install 3.13`)

backend/packages/                      # 8 workspace member packages, Python 3.13; each: pyproject.toml (hatchling),
│                                      # src/roottrail_<module>/…, tests/; distribution roottrail-<module>
├── domain/                            # roottrail_domain: model/ (entities, value types, ids, enums; Pydantic v2 / frozen
│                                      # dataclasses), ports/ (typing.Protocol: repositories, ServiceCatalog,
│                                      # SimilarIncidentFinder, RcaPublisher, GradeRecorder, SilenceSource,
│                                      # AcknowledgementRecorder, ServiceAccessPolicy, InvestigationOutcomeSink,
│                                      # ShadowAccuracySource), clock, errors; no framework or vendor imports
├── connectors/                        # roottrail_connectors: spi (Connector SPI v1), prometheus (httpx), elasticsearch
│   │                                  # (elasticsearch-py + opensearch-py), kubernetes (official client, read-only),
│   │                                  # git (read-only mirror, allow-listed git CLI subprocess wrapper),
│   │                                  # alertsource (read-only Alertmanager silences reader for acknowledgements, R20)
│   └── src/roottrail_connectors/testing/   # ConnectorContractSuite + FixtureConnector (recorded evidence); excluded from
│                                      # the wheel, so importable in dev/test/eval only, never in the runtime image
├── safety/                            # roottrail_safety, the safety boundary; one sub-package each, each with its own tests:
│                                      # redaction (pipeline, detectors, pseudonymiser, RedactingConnector; R3)
│                                      # policy (scope validation, read-only guard, PolicyEnforcingConnector; R2, R15)
│                                      # budget (BudgetLedger; R5), killswitch (KillSwitchState, LISTEN/NOTIFY; R11)
│                                      # trace (append-only TraceStep + AuditEvent stores, hash chain, OTel helpers,
│                                      #   TraceRetentionPurger: the only code that purges trace/evidence/audit; R10, R16)
├── llm/                               # roottrail_llm: ModelGateway/EmbeddingGateway, per-role profiles (planner, analyst,
│                                      # verifier, summarizer, embedding), Pydantic AI + openai providers (only here; R7)
├── investigation/                     # roottrail_investigation: intake (Alertmanager/Grafana normalisers, routing rules),
│                                      # correlation (dedup; R4), queue (leases; R12), query (trace/investigation queries for
│                                      # the UI), pipeline (explicit state machine R1,
│                                      # prompts/, schemas/ (Pydantic models), tool definitions, RCA rendering), catalog
│                                      # (onboarding, posting mode, AssistGate; FR-022, FR-034, FR-044), ack (FR-036, R20)
├── knowledge/                         # roottrail_knowledge: memory (embeddings, retrieval of ACTIVE entries, promotion
│                                      # batches and decisions; R8, R22), importer (historical import; R6),
│                                      # grading (grades, history, postmortems; FR-043), kpi (KPI queries, snapshots; R20),
│                                      # benchmark (benchmark cases from graded investigations; R17)
├── delivery/                          # roottrail_delivery: spi (Chat Delivery SPI v1), mattermost (posting, callbacks,
│   │                                  # retries, reminders; R13), delivery_service (channel choice from posting mode)
│   └── src/roottrail_delivery/testing/     # ChatDeliveryContractSuite (D1-D8); excluded from the wheel
└── app/                               # roottrail_app, composition root; console scripts roottrail-api, roottrail-worker:
    │                                  # api (FastAPI routers incl. webhook and Mattermost callback endpoints, health),
    │                                  # security (Authlib OIDC BFF at /auth/login, /auth/callback, /auth/logout,
    │                                  # Postgres-backed sessions, cookie roottrail_session, CSRF, roles,
    │                                  # ServiceAccessPolicy implementation), wiring (builds connector implementations and
    │                                  # wraps them in the safety decorators, used only in the worker; in the API it builds
    │                                  # only MattermostCallbackClient with the CALLBACK_ONLY guard, P18), mcp (official MCP
    │                                  # Python SDK, /mcp in the API: bearer-token auth, schema validation, enqueue of an
    │                                  # MCP tool-call job and await of its result; P15), workercall (worker_call queue
    │                                  # for MCP tool calls: API-side client with LISTEN/NOTIFY + polling await,
    │                                  # worker-side executor),
    │                                  # worker (asyncio worker: everything from the queue onward - investigations,
    │                                  # delivery - plus MCP tool calls from the worker_call queue, scheduled retention purge, async import processing, memory-
    │                                  # promotion bookkeeping, grade reminders, silences polling, KPI snapshots,
    │                                  # assist-gate waiver expiry),
    │                                  # jobs (one-shot commands: migrate for the Helm Job; content-audit for the
    │                                  # content-audit CronJob (P16); retention trigger for operators and restores,
    │                                  # --clock-offset only in local/test),
    │                                  # config (pydantic-settings, SafetyConfigValidator),
    │                                  # db (SQLAlchemy 2 async engine, table metadata), observability (OTel, structlog)
    ├── migrations/                    # Alembic env.py + versions/ (all schema changes; packaged into the wheel; run only by
    │                                  # the migration Job as roottrail_migrator, R9)
    ├── src/roottrail_app/testing/     # pinned test images (images.py), Postgres/ES container support; excluded from the wheel
    └── tests/                         # architecture (import-linter run), contract (OpenAPI drift), integration, safety, perf

ui/                                    # pnpm workspace (React + Vite + TypeScript strict), unchanged
├── pnpm-workspace.yaml
├── apps/web/                          # SPA: investigations list/detail/trace, grading, KPIs, services, kill switch, audit, imports
│   ├── src/{routes,components,features,lib}/
│   └── tests/{unit (Vitest), e2e (Playwright)}/
└── packages/api-client/               # TypeScript client generated from contracts/openapi.yaml (openapi-typescript)

deploy/
│   (Dockerfiles live next to their code: backend/Dockerfile (python:3.13-slim or distroless/Chainguard Python 3.13 runtime,
│                                      # venv built by `uv sync --frozen --no-dev --no-editable --package roottrail-app`,
│                                      # non-root, read-only root FS), eval/Dockerfile (roottrail-eval image: workspace
│                                      # sources + `uv sync --frozen --no-dev --package roottrail-eval`, editable, so the
│                                      # `testing/` fixtures are available to the harness), ui/apps/web/Dockerfile
├── charts/roottrail/                  # Deployments roottrail-api (FastAPI) and roottrail-worker (asyncio worker), ui (nginx);
│                                      # migration Job roottrail-migrate (`roottrail-worker job migrate`: Alembic,
│                                      # post-install/pre-upgrade hook, migration role), CNPG Cluster roottrail-db (pgvector
│                                      # image, bootstrap SQL creating the vector extension, managed roles, ScheduledBackup),
│                                      # content-audit CronJob roottrail-content-audit (app image, roottrail_auditor role,
│                                      # P16), eval Job, release-gate hook Job and memory-promotion benchmark CronJob
│                                      # (roottrail-eval image) (each Job with limits and a least-privilege ServiceAccount);
│                                      # no retention or import Job (both run in the worker);
│                                      # NetworkPolicies, read-only RBAC (worker only), per-workload Secrets refs,
│                                      # public Ingress (UI, /api, /auth) + internal Ingress (/mcp only),
│                                      # ServiceMonitor, values-local.yaml / values-pilot.yaml; no vLLM (platform-owned)
└── local/                             # compose.yaml dev stack, running (deploy/local/README.md): postgres 16 + pgvector 0.8.0,
                                       # podinfo demo + loadgen/faultgen, prometheus, alertmanager, elasticsearch 8.17.0
                                       # (not OpenSearch) + fluent-bit, grafana, mattermost; scripts/ (up, down, bootstrap,
                                       # trigger-fault). Not yet: Keycloak dev IdP, OTel Collector, model profile (T014a)

eval/                                  # workspace member roottrail-eval (roottrail_eval); never installed in the runtime image
├── src/roottrail_eval/                # replay runner, scorers, baseline compare + waiver check, report writer, pilot and
│                                      # memory-promotion suites (R17, R22); CLI roottrail-eval
├── cases/synthetic/                   # committed synthetic benchmark cases + injection corpus + sample import bundle
└── baselines/                         # per-release baseline metrics + waivers/<release>.yaml (pilot suite results live in Postgres)
```

**Structure Decision**: Monorepo with four top-level areas: `backend/` (one modular monolith built
from 8 uv workspace packages and deployed as one image that runs as two processes), `ui/` (pnpm
workspace), `deploy/` (Helm, Dockerfiles and the local stack) and `eval/` (benchmark harness, a
separate workspace member). The backend is a **modular monolith**: one codebase and one image keep
operations simple for a 3-5 service pilot, while the API (`roottrail-api`) and the investigation
worker (`roottrail-worker`) run as separate Deployments so investigations never compete with
webhook intake latency and the API never runs investigations (research R12, R25). Process split:
`roottrail-api` serves the UI/API, the `/mcp` endpoint and Mattermost callbacks and runs intake and
deduplication/correlation (under the per-service advisory lock) in the intake transaction, which
enqueues the investigation; it holds no connector or model credentials and no Kubernetes
ServiceAccount token (P15). Its egress is limited to Postgres, the IdP, the OTel Collector and
Mattermost; the Mattermost bot token is mounted in the API only for the three follow-ups of a
callback (user lookup, dialog open, ephemeral Confirm), which the API makes directly through
`MattermostCallbackClient` behind the `CALLBACK_ONLY` allow-list guard (P18, research R13). An
`/mcp` tool call is handed to the worker as a **worker call** (`worker_call` row + `NOTIFY`) after
bearer-token authentication, per-service authorisation and validation against the tool's input
schema; the API awaits the result with a timeout (LISTEN/NOTIFY, polling fallback; research R18). `roottrail-worker` runs everything
from the queue onward (plan, gather, hypothesise, verify, report, deliver), executes MCP worker calls
through the same safety decorators (policy → tracing → redaction → connector; `ChatWriteGuard` for
Mattermost), plus the scheduled retention purge (with a separate `roottrail_retention` connection
pool used only by `TraceRetentionPurger`), asynchronous processing of uploaded import bundles,
memory-promotion bookkeeping, grade reminders, Alertmanager silences polling, KPI snapshots and the
assist-gate waiver expiry check (FR-045). Kubernetes Jobs are the Alembic migration hook Job, the
sampled content-audit CronJob (`roottrail-content-audit`, read-only `roottrail_auditor` role, P16)
and the eval Jobs. Workspace
packages give the declared dependency direction (each `pyproject.toml` lists only its allowed
RootTrail dependencies); package and sub-package boundaries are enforced by import-linter contracts
in `check` (research R21), together with pyright strict. Vendor code stays out of the core
(Principle VI) and the security-critical code is one package, `roottrail_safety`, whose
sub-packages (`redaction`, `policy`, `budget`, `killswitch`, `trace`) each keep their own tests
for focused review. Dependency direction (no cycles): `app → all`;
`investigation → {llm, safety, connectors (spi only), domain}`; `knowledge → {llm, safety, domain}`;
`delivery → {safety, domain}`; `llm → {safety, domain}`; `safety → {connectors (spi only), domain}`;
`connectors → domain`. Nothing but `app` imports `app`: per-service access control is the `domain`
port `ServiceAccessPolicy`, implemented in `roottrail_app.security` and used by `investigation`,
`knowledge` and `delivery` (import-linter contract 7, R21). `investigation` and `knowledge` are
peers that meet only through `domain` ports; connector implementations and
`roottrail_delivery.mattermost` are imported only by `roottrail_app.wiring`: `safety` depends only
on `connectors.spi`, and only `app` constructs the connector implementations and wraps each in the
`safety` decorators (redaction, tracing, policy guard incl. budget and kill switch) (contract 3).

### Module justification (Engineering Standards: "new modules MUST be justified")

| Package | Responsibility | Why it is a separate package |
|---|---|---|
| roottrail-domain | Entities, value types, ports | No framework or vendor imports; every package depends on it, so it breaks cycles |
| roottrail-connectors | Connector SPI + Prometheus, ES/OpenSearch, Kubernetes, Git, Alertmanager-silences sub-packages; fixture + contract suite in `testing/` | Vendor client libraries stay out of the core (VI); contract suite targets the clean `spi`; `testing/` is excluded from the wheel so the fixture connector never reaches the runtime image while `eval/` and tests reuse it |
| roottrail-safety | Redaction, policy/read-only guard, budgets, kill switch, append-only trace and audit | The safety boundary (VII): one package for security-and-risk review (Workflow), with a test suite per sub-package |
| roottrail-llm | Model gateway and per-role routing | The model abstraction the constitution requires (I); confines Pydantic AI and the `openai` client |
| roottrail-investigation | Intake, dedup/correlation, queue, pipeline state machine, service catalog incl. assist gate, acknowledgement tracking | Core workflow; imports no vendor or chat code |
| roottrail-knowledge | Incident memory, historical import, grading (incl. postmortems), KPIs | Learning loop (IV, V); reused by `eval/`; independent of the pipeline |
| roottrail-delivery | Chat Delivery SPI + Mattermost | Chat-delivery interface required by FR-020 so Slack/Teams can be added later |
| roottrail-app | FastAPI app, worker process, wiring, security/OIDC, MCP endpoint, worker-call queue (API await, worker execution), Alembic migrations (run by the Helm migration Job, not at start), one-shot jobs (migrate, content audit, retention trigger) | Composition root and the two entrypoints; the only place connector implementations are imported, constructed and wrapped in the `safety` decorators |

## Phase 0: Research (complete)

See [research.md](./research.md). Resolved: agent loop (R1), prompt-injection isolation (R2),
redaction (R3), alert fingerprint and correlation (R4), budget enforcement (R5), historical import
format (R6), model routing (R7), embeddings and retrieval (R8), migration tool = Alembic (R9),
immutable trace + OTel (R10), kill switch (R11), queue (R12), Mattermost delivery (R13), auth (R14),
connectors + contract tests (R15), retention incl. separate audit retention (R16), evaluation harness
(R17), MCP usage (R18), confidence calibration (R19), KPI computation incl. acknowledgement sources
(R20), backend package layout and import-linter boundaries (R21), incident-memory promotion gate (R22),
postmortem attachment when grading (R23), shadow-to-assist accuracy gate and its dual-approval
waiver (R24), backend language switch Java → Python (R25), sampled content audit as a separate
read-only CronJob (R26); MCP tool execution in the worker is part of R18, the renamed auth
endpoints of R14.

## Phase 1: Design (complete)

- **Data model**: [data-model.md](./data-model.md). Entities: Service, ServiceDataSource,
  AlertRoutingRule, KillSwitch, Investigation (state machine), Alert (with first human
  acknowledgement time and source), TraceStep, EvidenceItem, Hypothesis, HypothesisCitation,
  SimilarIncidentLink, RcaReport, DeliveryAttempt, Grade, IncidentMemoryEntry (promotion status),
  MemoryPromotionBatch, ImportRun, HistoricalIncident, BenchmarkCase, BenchmarkRun/Result,
  AuditEvent (own retention), CallbackNonce, KpiSnapshot, AssistGateWaiver (FR-045; incl.
  `CANCELLED`, P19), WorkerCall (API → worker hand-off for `/mcp` tool calls, P15).
- **Contracts**: [contracts/](./contracts/) - REST `/api/v1` OpenAPI (intake webhooks,
  investigations/trace/evidence, grades/acknowledge, alerts, queue, KPIs, services/posting mode,
  assist gate and assist-gate waiver approvals, kill switch, audit events, admin imports, memory
  promotion batches and waivers, Mattermost action/dialog callbacks, me) plus the BFF auth
  endpoints `/auth/login`, `/auth/callback`, `/auth/logout` (session cookie `roottrail_session`); Connector SPI v1 (incl. the read-only Alertmanager silences
  allow-list and its contract-test coverage); Chat Delivery SPI v1; agent structured
  outputs; MCP tools; historical import schema v1.
- **Quickstart**: [quickstart.md](./quickstart.md) - prerequisites (Docker Desktop 29.10.1 installed,
  local stack running), local stack, CI gates and validation scenarios V1-V22 mapped to stories/FRs.
- **Agent context update**: this Spec Kit version's `/speckit-plan` skill defines no agent-context
  update step and the repo has no `update-agent-context` script, so none was run.

### Post-design Constitution Check

Re-evaluated after Phase 1 (column "Post-design" above) and again after the product owner's
2026-12-09 decisions (8 backend modules with enforced package boundaries, acknowledgement definition for
SC-002, separate audit retention): all gates PASS. The module collapse removes the former module
count deviation (now justified in the module table under ES-Quality); the acknowledgement poller adds
only a read-only, allow-listed, audited call to Alertmanager (III, VII); the longer audit retention
strengthens VII and is bounded by the metadata-only content rule so it does not extend the 1-year
retention of trace, evidence or RCA content (FR-026, FR-035). Re-checked again after the later
2026-12-09 decisions (P1-P8): constitution v1.1.0 Principle II now explicitly allows the labelled
"UNVERIFIED - partial" RCA that FR-037 defines; the hardening items (FR-038 to FR-041) strengthen
VII; the platform-owned vLLM stays inside the boundary (I). Re-checked after decision P9 (memory
promotion gate, FR-042): Principle V's rule that learned artifacts reach production only through
the benchmark gate is now met for similar-incident examples (pending entries are never retrieved;
promotion needs a non-regressing `MEMORY_PROMOTION` run or a recorded tech-lead and product-lead
waiver, IV), so row V is PASS without a deviation. Re-checked after the 2026-12-10 decisions
(P10-P12): Principle V's postmortem capture now also covers postmortems written after launch
(FR-043, attached when grading and gated by FR-042), and Principle III's "autonomy justified by
measured accuracy" now governs the one exposure step this feature has, shadow → assist (FR-044
accuracy gate from stored grades, operator reason, audited, instantly revocable); rows III and V
are PASS without a deviation. Re-checked after P13 (Python backend, constitution v1.2.0): the
ES-Stack and ES-Quality rows now resolve against the Python stack (uv workspace, ruff, pyright
strict, import-linter); Principles I-VII are met by the same design, with the module boundaries
enforced by import-linter contracts instead of ArchUnit (R21, R25). Re-checked after the later
2026-12-10 decisions (P14-P17): the assist-gate waiver (FR-045) uses the recorded tech-lead and
product-lead waiver of Principle IV, keeps the measured accuracy visible and recorded, expires and
reverts automatically, so row III stays PASS; moving MCP tool execution to the worker removes every
connector credential and the Kubernetes ServiceAccount from the API (VII stronger, VI unchanged:
tools are still published over MCP); the content-audit CronJob under a SELECT-only role strengthens
VII; the auth renames change no behaviour. Re-checked after P18 and P19 (constitution v1.3.0):
Principle III now names the time-limited, dual-approval, audited, self-expiring waiver as the only
way to bypass an autonomy gate, which is exactly FR-045 (with bounded validity 1-365 days and
automatic cancellation of half-approved waivers), so row III is PASS on the principle's own text
instead of by analogy with IV; the narrow API egress to Mattermost (P18) puts the bot token into
the HTTP-facing process, but only behind a three-call method + path allow-list enforced in code,
a NetworkPolicy rule and the usual audit, and the API still holds no connector, model or
Kubernetes credentials, so VII stays PASS (threat model T-rows updated in the HLD). All gates
PASS. Remaining deviations: Complexity Tracking #1-#2.

## Platform, deployment and scope decisions (product owner, 2026-12-09 and 2026-12-10)

P1-P5 change no functional requirement (FR-019 "inference within our environment" still holds), so
they are recorded only here; P5 adds a backup note to FR-026/SC-011. P6-P9 are also recorded as
spec clarifications (session 2026-12-09) because they change scope or add requirements
(FR-037 to FR-042); P10-P12 (product owner, 2026-12-10) are recorded as spec clarifications
(session 2026-12-10) and add FR-043 and FR-044. P13 (Python backend, 2026-12-10) changes no
requirement; it is recorded here, in research R25 and constitution v1.2.0, with a one-line spec
clarification confirming that the spec stays technology-agnostic. P14 (assist-gate waiver, product
owner 2026-12-10) adds FR-045 and is recorded as a spec clarification; P15-P17 (product owner
2026-12-10) change no requirement and are recorded here, in research R14, R18 and R26, with one
spec clarification confirming that. P18 (narrow API egress to Mattermost; closes risk 16) changes
no requirement and P19 (constitution v1.3.0 Principle III, waiver validity bounds and automatic
cancellation of half-approved waivers) amends FR-045; both are recorded as spec clarifications
(session 2026-12-10).

| # | Decision | Consequences in this plan |
|---|---|---|
| P1 | **PostgreSQL + pgvector is provisioned in-cluster by the CloudNativePG (CNPG) operator** in the RootTrail namespace: HA cluster (1 primary + 2 replicas), scheduled backups, pgvector-enabled image | The chart contains a CNPG `Cluster` (`roottrail-db`) and `ScheduledBackup`; the operator itself is a cluster prerequisite. The cluster bootstrap (`postInitApplicationSQL`, and `postInitTemplateSQL` for `template1`, so release-gate scratch databases inherit it) creates the `vector` extension, because no RootTrail role is a superuser; Alembic revision 0001 only runs `CREATE EXTENSION IF NOT EXISTS vector` as a no-op check (R9). The DB roles `roottrail_migrator` (DDL, schema owner, used only by the migration Job), `roottrail_app` (runtime, DML only, no DDL; also used by the eval, release-gate and memory-promotion Jobs to read cases and write `benchmark_run`/`benchmark_result` rows and gate status, R17), `roottrail_retention` (partition drop/purge, used only by the worker's `TraceRetentionPurger` pool), `roottrail_gate` (CREATEDB for the release-gate scratch databases only, no rights on the `roottrail` database) and `roottrail_auditor` (SELECT only on the content tables sampled by the content audit, used only by the `roottrail-content-audit` CronJob, P16) are CNPG managed roles. CNPG does not generate passwords for managed roles: the chart creates one `kubernetes.io/basic-auth` Secret per role (`roottrail-db-<migrator|app|retention|gate|auditor>`, random alphanumeric password, kept across upgrades through Helm `lookup`), or uses an operator-provided Secret named in `database.roles.<role>.existingSecret`; CNPG reads the password from it (`passwordSecret`). `roottrail_gate` gets no CONNECT on `roottrail` (CONNECT is revoked from PUBLIC and granted to the NOLOGIN group `roottrail_connect`, which the other four roles join) (R9, R10, R16, R26) |
| P2 | **vLLM is owned and run by the platform team** as a shared in-boundary inference service | RootTrail is a client: per-role model profiles (R7) point at the platform service with RootTrail-specific API keys and per-role quotas. The RootTrail chart ships no vLLM and no GPU workloads. GPU sizing and serving capacity are a platform-team dependency (risk 5) |
| P3 | **`/mcp` is exposed only through an internal Ingress** (no internet exposure) | A separate internal Ingress routes only `/mcp`; the public Ingress does not route it. Clients present an OIDC access token from the org IdP carrying the operator role (R14, R18, contracts/mcp-tools.md); since P15 the tool calls themselves run in `roottrail-worker` |
| P4 | **Migrations run only in a Helm post-install/pre-upgrade hook Job** (`roottrail-migrate`, the backend image running `roottrail-worker job migrate`, i.e. Alembic `upgrade head`), never at process start; all revisions in `backend/packages/app/migrations/versions/` | `roottrail-api` and `roottrail-worker` replicas never migrate and only validate the schema version; the runtime role has no DDL rights (R9). Hook events `post-install,pre-upgrade` (decided 2026-12-10 during Phase 2): a `pre-install` hook would run before the CNPG `Cluster` and the role Secrets of the same release exist, so the first install migrates `post-install` (API and worker stay unready until the schema is at head) and every upgrade migrates `pre-upgrade`, before new pods roll. A first install therefore must not use `helm install --wait` (it would wait for readiness that needs the post-install Job): install, then `kubectl wait --for=condition=complete job/roottrail-migrate` and `kubectl rollout status` (quickstart §5) |
| P5 | **Backup retention is 35 days**: CNPG base backups plus the WAL archive (PITR window) | Purged content persists in backups for at most 35 days after the 1-year purge (spec FR-026, SC-011; R10, R16). A point-in-time restore re-runs the retention purge (`roottrail-worker job retention`) before serving traffic |
| P6 | **ServiceNow stays out of scope for 001**; it becomes the planned follow-on feature **002** (ServiceNow INC read as an alert source, RCA posted as a work note, read-only otherwise), targeted to land before pilot week 13 | Dependency: 002 builds on this feature's alert-intake normaliser (FR-002) and the `ChatDelivery`-style delivery SPI pattern; 001 must keep both interfaces stable. The 002 work-note write is the first write to an *investigated* (ITSM) system and needs its own policy grant (Principle III) and security review; in 001 the only write is the approved chat-message action type (FR-006), policy-checked and audited. 002 is not specified here |
| P7 | **Security hardening is in the MVP** (spec FR-038 to FR-041): fail-closed kill switch, anti-replay user-bound Mattermost callbacks, per-service access control with an auditor role, webhook allow-list, rate limit and per-service hourly cap | Research R4, R11, R13, R14; data-model `service.owning_groups`, `service.max_investigations_per_hour`, `alert.intake_disposition=CAPPED`, `callback_nonce`; openapi auth notes; audit actions `CALLBACK_REJECTED` (Mattermost) and `WEBHOOK_AUTH_REJECTED` (intake) |
| P8 | **Verifier budget reserved; unverified RCAs labelled** (spec FR-037, constitution v1.1.0) | Research R1, R5, R17, R19, R20; data-model `investigation.verification_status`, `excluded_from_accuracy` |
| P9 | **Batch promotion gate for incident memory** (spec FR-042, constitution Principle V; also a spec clarification) | Research R22; data-model `incident_memory_entry.status`/`promotion_batch_id`/`promoted_at`/`supersedes_entry_id`, `memory_promotion_batch`, `benchmark_run.suite=MEMORY_PROMOTION`; Helm CronJob `roottrail-memory-promotion` running the `eval/` harness (default daily); openapi `/admin/memory-batches` incl. waiver; audit action `MEMORY_PROMOTION_DECIDED`; similar-incident leads may lag by about one cycle |
| P10 | **Post-launch postmortems are attached when grading** (spec FR-043, constitution Principle V; product owner 2026-12-10) | Research R23; data-model `grade.postmortem_url`/`postmortem_text`, `incident_memory_entry.postmortem_url`/`postmortem_text`; openapi `GradeRequest`/`Grade` postmortem fields and Mattermost dialog `postmortem_url`/`postmortem_text` (≤ 3,000 characters); redaction before storage; link stored, never fetched (no new egress); a superseding `PENDING` memory entry through the FR-042 gate; `postmortemAttached` flag in grade audit events; tasks T131a, T138a, T140a, T146a, T170a; quickstart V20 |
| P11 | **Shadow → assist accuracy gate** (spec FR-044, constitution Principle III; product owner 2026-12-10) | Research R24; `domain` port `ShadowAccuracySource` implemented by `knowledge.kpi`; `investigation.catalog.AssistGate`; config `roottrail.posting-mode.assist-gate.{min-top1-accuracy,min-graded,lookback-days}` (0.50 / 20 / 90 d; pilot floor 0.50 / 20); openapi 409 with `AssistGateStatus` and `GET /services/{key}/assist-gate`; audit actions `POSTING_MODE_CHANGED` (with reason and gate figures) and `POSTING_MODE_CHANGE_REFUSED`; ASSIST → SHADOW always allowed; tasks T149a, T150a, T152a, T144a; quickstart V21 |
| P12 | **Minimum budgets and refuted-leader re-verification confirmed** (spec FR-013, FR-016; product owner 2026-12-10) | Minimum budget 180 s wall clock and 30,000 tokens with the default reserves (reserves + 45 s, reserves + 10,000 tokens) validated on every service change (T073, T119); one extra verification pass on the new leader when the leader is refuted, bounded by the remaining verifier reserve and the deadline, else `INSUFFICIENT_EVIDENCE` (R1, T064, T087, T088) |
| P13 | **Backend implemented in Python instead of Java** (product owner 2026-12-10; constitution v1.2.0) | Research R25 and the technology choices in R1-R24; Python 3.13 uv workspace with 8 packages (`backend/packages/<module>`, `roottrail_<module>`) and `eval/` as a separate member; FastAPI + Pydantic v2, own state machine + Pydantic AI (tool execution off) confined to `roottrail_llm`, SQLAlchemy 2 async + psycopg 3 + pgvector-python, Alembic, Authlib BFF, OTel Python SDK; import-linter replaces ArchUnit; two Deployments `roottrail-api` and `roottrail-worker` replace the single app Deployment; Jobs only for migration, the content audit (P16) and eval; tasks rewritten for the Python layout; UI, API contract, data model semantics and behaviour unchanged |
| P14 | **Dual-approval assist-gate waiver** (spec FR-045; product owner 2026-12-10; closes risk 14) | Research R24; data-model `AssistGateWaiver` (`assist_gate_waiver`: status `PENDING_APPROVAL`/`ACTIVE`/`EXPIRED`/`SUPERSEDED`/`CANCELLED` (P19), approvals `[{subject, group, reason, at}]`, `activated_at`, `expires_at`, gate figures at activation), one approval per approver group by two different users from `roottrail.benchmark.waiver.approver-groups` (the memory-promotion waiver pattern), validity `roottrail.posting-mode.assist-gate.waiver.validity-days` (default 90, allowed 1-365, P19); openapi `POST /services/{key}/assist-gate/waiver-approvals` and `AssistGateStatus.waiver`; the worker's `AssistWaiverExpiryTask` (every 5 minutes) expires waivers and reverts ASSIST → SHADOW unless the gate is met or a renewal is active, and cancels half-approved waivers after `pending-timeout-days` (P19); audit actions `ASSIST_GATE_WAIVER_APPROVED`, `ASSIST_GATE_WAIVER_EXPIRED`, `ASSIST_GATE_WAIVER_CANCELLED` and `POSTING_MODE_CHANGED` (actor `system`, reason `ASSIST_GATE_WAIVER_EXPIRED`); tasks T017, T149b, T150b, T150c, T152b; quickstart V22 |
| P15 | **MCP tool execution moves to `roottrail-worker`; `roottrail-api` holds no connector Secrets and no Kubernetes ServiceAccount** (product owner 2026-12-10) | Research R18, R13; `/mcp` in `roottrail-api` only authenticates (OIDC bearer, operator role), authorises per service, validates the arguments against the tool's input schema and enqueues a `worker_call` (`MCP_TOOL_CALL`); `roottrail-worker` claims it (`SKIP LOCKED`, own slots outside the investigation cap), runs it through policy → tracing → redaction → connector and stores the redacted result; the API awaits completion via `LISTEN roottrail_worker_call_done` with a polling fallback and a timeout (`roottrail.worker-call.mcp-timeout`, default 60 s). Secrets: connector credentials and the vLLM API keys only in the worker (the Mattermost bot token: see P18); RBAC: `roottrail-reader` bound only to the worker, the API's own ServiceAccount has no RBAC and no mounted token; NetworkPolicy: API egress Postgres, IdP, OTel Collector (and Mattermost, P18); data-model `WorkerCall` (`MCP_TOOL_CALL` only); tasks T051, T052a, T052b, T056, T057, T114, T140, T180, T181, T181a; HLD flow F12 and diagrams 02 and 05 |
| P16 | **Sampled content audit as a separate Kubernetes CronJob `roottrail-content-audit`** with its own read-only DB role `roottrail_auditor` (SELECT only on the content tables; CNPG managed), not a worker command (product owner 2026-12-10) | Research R26; backend image running `roottrail-worker job content-audit`, monthly schedule `roottrail.content-audit.schedule` (default `0 4 1 * *`) plus on-demand runs (`kubectl create job --from=cronjob/roottrail-content-audit`) before shadow mode (SC-012); shared Job defaults, own ServiceAccount without Kubernetes API rights, only the `roottrail_auditor` Secret, egress to Postgres only; writes a metadata-only report to its log (no DB writes) and exits non-zero on a finding; tasks T019, T054, T055, T057, T186a, T188 |
| P17 | **Auth contract names without Spring-era defaults** (product owner 2026-12-10) | Session cookie `roottrail_session` (was `SESSION`); BFF endpoints `/auth/login` (was `/oauth2/authorization/oidc`), `/auth/callback` (OIDC redirect URI) and `/auth/logout`; the public Ingress routes `/auth` (instead of `/oauth2`, `/login`) to `roottrail-api`; research R14, openapi, quickstart; tasks T049, T056 |
| P18 | **Narrow `roottrail-api` egress to Mattermost for the three callback follow-ups** (product owner 2026-12-10; closes risk 16; amends P15) | `roottrail-api` makes the user lookup (`GET /api/v4/users/{id}`, SSO mapping), the dialog open (`POST /api/v4/actions/dialogs/open`, short-lived `trigger_id`) and the ephemeral Confirm (`POST /api/v4/posts/ephemeral`) itself, through `MattermostCallbackClient`, whose `ChatWriteGuard` runs with the `CALLBACK_ONLY` allow-list of exactly these three method + path pairs (any other request is refused before it is sent and audited as `EXTERNAL_CALL_BLOCKED`); callbacks no longer use the `worker_call` queue (no callback await timeout, no "try again" path; `/mcp` still goes through the worker). Secrets: the Mattermost bot token (`roottrail-mattermost`) is mounted in `roottrail-api` and `roottrail-worker`; the API still holds no connector Secret, vLLM key or Kubernetes ServiceAccount token. NetworkPolicy: API egress Postgres, IdP, OTel Collector and Mattermost (HTTPS to the Mattermost Service/CIDR only). Research R13, R18; chat-delivery-spi "Which process calls Mattermost" and D7; data-model `WorkerCall`; tasks T037a, T052a, T056, T057, T101, T114, T140; HLD §9 (threat model T-rows), NetworkPolicies, Secrets per workload, flows F8/F9, diagrams 02 and 05 |
| P19 | **Principle III waiver rule and assist-gate waiver limits** (product owner 2026-12-10; constitution v1.3.0; amends P14) | Constitution Principle III now states that an autonomy gate may be bypassed only by a time-limited, dual-approval (tech lead + product lead) waiver, recorded with a reason, audited and expiring automatically; FR-045 is that waiver. Validity `roottrail.posting-mode.assist-gate.waiver.validity-days` default 90, allowed 1-365 (startup validation); a `PENDING_APPROVAL` waiver with one approval is set to `CANCELLED` (terminal) `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days` (default 7, allowed 1-30) after its first approval by the worker's `AssistWaiverExpiryTask`, audited as `ASSIST_GATE_WAIVER_CANCELLED`; spec FR-045 and edge case; research R24; data-model `AssistGateWaiver`; openapi `AssistGateWaiver.status`; tasks T017, T119, T149b, T150b, T150c; quickstart V22 |

## Open risks and questions for the product owner

1. **Retention of benchmark fixtures**: the plan keeps redacted benchmark cases (derived assets, like
   memory) beyond 1 year. Confirm with the security and risk partner.
2. **KPI history beyond 1 year** relies on monthly `kpi_snapshot` aggregates because grades are purged.
3. **Historical telemetry for replay**: imported incidents only become *replayable* benchmark cases
   if pilot teams export evidence snapshots; source telemetry is often past its own retention.
   Expect many `LABEL_ONLY` cases initially; graded shadow-mode investigations are turned into
   `REPLAYABLE` `GRADED_INVESTIGATION` cases from their stored evidence (R17, tasks T175a).
4. **Cross-service alert storms (SC-009)**: correlation is per service; storms spanning services
   produce one investigation per service.
5. **Model capacity and choice**: the 10-minute target depends on the throughput of the platform
   team's shared vLLM service for ~10 concurrent investigations, within RootTrail's per-role quotas.
   GPU sizing is a platform-team dependency (see Platform decisions); model selection per role is
   decided on the benchmark in the foundation phase (R7 placeholders until then; tasks T096a).
6. **Mattermost prerequisites**: bot account, channel membership, and
   `AllowedUntrustedInternalConnections` for callbacks need Mattermost admin changes; Mattermost
   user ↔ SSO identity mapping assumes matching usernames/emails.
7. **Grade button expiry**: signed button context expires after 30 days; later grading uses the web UI.
8. **Alertmanager API access for acknowledgements** (new with the SC-002 decision): RootTrail needs
   network access and, where required, a read-only credential for each alert source's silences API
   (`GET /api/v2/silences`, including Grafana's built-in Alertmanager). Without it, silences are not
   seen and auto-triage is overstated for teams that silence instead of pressing **Acknowledge**.
   Silence attribution (`createdBy`) is free text, so the acknowledging person is not always known.
9. **ServiceNow follow-on (002) before pilot week 13**: pilot teams that open incidents in ServiceNow
   will not see RCAs there until 002 lands; 002 depends on 001's stable intake normaliser and delivery
   SPI, and on a ServiceNow integration user with read plus work-note rights (security review).
10. **Callback UX** - **DECIDED (product owner, 2026-12-09)**: anti-replay (FR-039) makes
    **Acknowledge** and **Useful/Not useful** two clicks (button, then an ephemeral **Confirm** bound
    to the clicking user); this is accepted, and the acknowledgement time is the Confirm press. Closed;
    grading rate (SC-008) is still watched in shadow mode.
11. **Owning-group data**: per-service access control (FR-040) needs each pilot service's SSO groups
    and an IdP group claim in the token; a service can be saved without groups while it is being
    onboarded, but missing groups block enabling it (`owning_groups` required for `enabled`).
12. **Encryption at rest and TLS in transit (security open item S2)**: not yet decided. Open
    questions: TLS for every in-cluster hop (Ingress → app, app → CNPG Postgres, app → platform vLLM,
    app → connectors, Mattermost, OTel Collector) or a service mesh; encryption at rest for the CNPG
    volumes (storage-class/KMS) and for the backup object store; key ownership and rotation. To be
    settled at the week-1 security sign-off; a placeholder task (tasks T190a) implements the
    outcome and is blocked until then.
13. **Similar-incident lag** - **DECIDED (product owner, 2026-12-09, P9)**: new memory entries are
    retrieved only after the next promotion run, so leads lag grades and imports by up to about one
    benchmark cycle (default daily). A regressing batch stays out of retrieval until a waiver.
14. **Assist gate for low-volume services** - **DECIDED (product owner, 2026-12-10, P14)**: a
    service that cannot reach the gate may move to assist under a dual-approval waiver (tech-lead
    and product-lead groups, each an authenticated approval with a reason; audited; default 90
    days, then automatic reversion to shadow unless the gate is met or the waiver is renewed;
    FR-045). Closed; the accuracy of waived services is still shown and watched in the KPIs.
15. **Postmortem links are not fetched** (P10): only the link and any pasted text are stored, so
    memory reflects a postmortem only as far as the resolver pastes its text (≤ 3,000 characters
    from Mattermost, ≤ 20,000 from the web UI).
16. **Mattermost callback follow-ups** - **DECIDED (product owner, 2026-12-10, P18)**:
    `roottrail-api` gets a narrow egress to Mattermost for exactly the three callback follow-ups
    (`GET /api/v4/users/{id}`, `POST /api/v4/actions/dialogs/open`, `POST /api/v4/posts/ephemeral`),
    with the bot token mounted in the API and the worker, an allow-listed method + path guard in
    code (`CALLBACK_ONLY`) and a NetworkPolicy egress rule; it still has no connector, model or
    Kubernetes access. Callbacks no longer depend on the worker. Closed; the residual risk (bot
    token in the HTTP-facing process, limited to three calls) is in the HLD threat model.

### Decided defaults (product owner, 2026-12-09 and 2026-12-10; configurable, tuned in shadow mode)

| Default | Value | Config key / field | Requirement | Research |
|---|---|---|---|---|
| Hourly investigation cap per service | 20 started investigations per rolling hour | `service.max_investigations_per_hour` (API `maxInvestigationsPerHour`) | FR-041 | R4 |
| Webhook rate limit per alert source | 10 requests/s (token bucket, burst 50) | `roottrail.alert-sources.<name>.rate-limit` | FR-041 | R4 |
| Confidence cap for "UNVERIFIED - partial" RCAs | 0.49 (band at most LOW) | `roottrail.verification.unverified-confidence-cap` | FR-037 | R19 |
| Kill-switch fail-closed staleness limit | 6 s (must be < 10 s, FR-017) | `roottrail.kill-switch.max-staleness` | FR-038 | R11 |
| Verifier reserve | 90 s wall clock + 12,000 tokens (+ the verifier's falsification tool calls) | `roottrail.budget.verifier-reserve.{seconds,tokens}`; copied into `investigation.budget_snapshot` | FR-037 | R5 |
| Memory promotion run | daily (cron `0 2 * * *`), regression tolerance 0.0 | `roottrail.memory.promotion.{schedule,tolerance}` | FR-042 | R22 |
| Minimum service budget (confirmed 2026-12-10) | 180 s wall clock, 30,000 tokens (reserves + 45 s, reserves + 10,000 tokens) | `Service.budget_wall_clock_s`, `Service.budget_max_tokens` floors | FR-016 | R5 |
| Refuted-leader re-verification (confirmed 2026-12-10) | one extra pass, bounded by the remaining verifier reserve and the deadline | (behaviour, no key) | FR-012, FR-013 | R1 |
| Shadow → assist accuracy gate (2026-12-10) | top-1 ≥ 0.50 over ≥ 20 graded shadow-mode RCAs in 90 days; pilot floor 0.50 / 20 | `roottrail.posting-mode.assist-gate.{min-top1-accuracy,min-graded,lookback-days}` | FR-044 | R24 |
| Assist-gate waiver validity (2026-12-10) | 90 days from activation (allowed 1-365); renewable by a new dual approval | `roottrail.posting-mode.assist-gate.waiver.validity-days` (approver groups: `roottrail.benchmark.waiver.approver-groups`) | FR-045 | R24 |
| Half-approved assist-gate waiver (2026-12-10) | `CANCELLED` 7 days after its only approval (allowed 1-30), audited | `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days` | FR-045 | R24 |
| `/mcp` worker-call await timeout (2026-12-10) | 60 s | `roottrail.worker-call.mcp-timeout` | (P15) | R18 |
| Content-audit schedule and sample (2026-12-10) | monthly (cron `0 4 1 * *`), 200 rows per content table | `roottrail.content-audit.{schedule,sample-size}` | SC-007, SC-012 | R26 |
| Alert-storm definition for SC-009 | ≥ 20 notifications in a 10-minute window | `roottrail.kpi.storm.{window,min-notifications}` | SC-009 | R20 |

### Tracked follow-ups (decided, not open risks)

- **FU-1 Shared webhook rate limit before scale-out** (product owner, 2026-12-09): the per-source
  rate limit (FR-041) is in memory per replica for the pilot, so the effective limit is
  `rate-limit × replicas`. Before RootTrail scales out beyond the pilot replica count, move it to a
  shared Postgres-backed limit (R4). Owner: tech lead; trigger: any increase of app replicas beyond
  the pilot values or onboarding beyond the pilot services.

### ADR coverage of later decisions (FR-037 to FR-045, P1 to P19)

In addition to ADR-001 to ADR-009 above, the following ADRs record the 2026-12-09 and 2026-12-10
decisions:

| ADR | Decision | Covers |
|---|---|---|
| ADR-010 | PostgreSQL + pgvector as an in-namespace CloudNativePG cluster, CNPG-managed roles (migrator, app, retention); migrations only in the Helm hook Job | P1, P4 (extends ADR-005) |
| ADR-011 | Platform-owned shared vLLM; RootTrail is a client with per-role profiles, API keys and quotas; no vLLM in the chart | P2 (extends ADR-006) |
| ADR-012 | `/mcp` only on an internal Ingress with OIDC bearer tokens (operator role) | P3, R18 |
| ADR-013 | Backup retention 35 days (base backups + WAL/PITR) and re-running the retention purge after restores | P5, FR-026, SC-011 (extends ADR-008) |
| ADR-014 | Verifier reserve before GATHER; "UNVERIFIED - partial" label, confidence cap, KPI/benchmark exclusion | P8, FR-037, constitution II v1.1.0 |
| ADR-015 | Fail-closed kill switch with a staleness limit | P7, FR-038 (extends ADR-004) |
| ADR-016 | User-bound, single-use Mattermost callbacks; two-click Acknowledge/Useful/Not useful | P7, FR-039 (extends ADR-007) |
| ADR-017 | Per-service access control from SSO owning groups; read-all auditor role | P7, FR-040, FR-027 |
| ADR-018 | Intake hardening: source allow-list, per-source rate limit (per replica, FU-1), per-service hourly cap with `CAPPED` | P7, FR-041 |
| ADR-019 | Batch promotion gate for incident memory: `PENDING` → scheduled `MEMORY_PROMOTION` benchmark → `ACTIVE`/`REJECTED`, waiver, retrieval of `ACTIVE` only | P9, FR-042, constitution IV and V |
| ADR-020 | Post-launch postmortems attached when grading (web UI and Mattermost dialog), redacted, stored on the grade, carried into a superseding pending memory entry through the promotion gate; links stored, never fetched | P10, FR-043, constitution V (extends ADR-019) |
| ADR-021 | Shadow → assist accuracy gate from stored grades (≥ 50% top-1 over ≥ 20 graded shadow-mode RCAs, configurable upwards) plus an audited operator reason; refusals audited; ASSIST → SHADOW always allowed | P11, FR-044, FR-022, constitution III |
| ADR-022 | Python backend: Python 3.13 uv workspace (8 packages + eval), FastAPI, Pydantic AI + own state machine, SQLAlchemy/Alembic, import-linter boundaries, API and worker as two processes; alternatives Java/Spring (previous plan), Go, TypeScript/Node rejected | P13, R25, constitution v1.2.0 (supersedes the technology parts of ADR-001, ADR-005, ADR-006) |
| ADR-023 | Dual-approval assist-gate waiver: tech-lead and product-lead approvals with reasons, audited, 90-day validity (1-365), automatic reversion to shadow unless the gate is met or renewed, half-approved waivers cancelled after 7 days | P14, P19, FR-045, constitution III v1.3.0 (extends ADR-021) |
| ADR-024 | MCP tool calls executed by the worker through a Postgres `worker_call` queue; the API holds no connector or model credentials and no Kubernetes ServiceAccount; the Mattermost bot token is in the API only for the three callback follow-ups behind the `CALLBACK_ONLY` guard; API egress Postgres, IdP, OTel and Mattermost | P15, P18, R13, R18 (extends ADR-012) |
| ADR-025 | Sampled content audit as a separate CronJob with the SELECT-only `roottrail_auditor` role | P16, R26, SC-007, SC-012 |
| - | Auth endpoint and cookie renames (`/auth/*`, `roottrail_session`) | P17: contract naming recorded in R14 and the OpenAPI contract; no ADR |
| - | Minimum budgets and refuted-leader re-verification | P12: confirmed defaults recorded in ADR-014 (verifier reserve) and ADR-002 (pipeline); no new ADR |
| - | ServiceNow deferred to feature 002 | P6: scope decision recorded as a spec clarification; no ADR |

## Complexity Tracking

> **Fill ONLY if Constitution Check has violations that must be justified**

| Violation | Why Needed | Simpler Alternative Rejected Because |
|-----------|------------|-------------------------------------|
| #1 Principle VI: internal pipeline invokes the MCP-defined tools in-process instead of through an MCP client | Keeps the planner → policy → executor boundary deterministic and inside one transaction/trace; avoids a network self-loop inside the 8-min budget. Tools are still defined once and published over MCP (`/mcp`, authenticated and validated in `roottrail-api`, executed in `roottrail-worker` as queued worker calls, P15) with identical policy/redaction/budget enforcement, so other agents consume them via MCP | Self-MCP-client adds latency and a failure mode without adding safety (same policy path); no MCP at all would violate Principle VI for external consumers |
| #2 `eval/` is a separate uv workspace member (`roottrail-eval`, own `roottrail-eval` image) rather than a `backend/packages/` runtime package | Benchmark harness and its case data have a different lifecycle (scheduled in-cluster runs, internal data) and must never ship in the runtime image | A runtime package risks benchmark code in the runtime image; the fixture connector it uses comes from `roottrail_connectors.testing`, which is excluded from the wheel, so it is never in the runtime image either. `roottrail-eval` depends on `roottrail-app` only as data (the packaged Alembic revisions, read through `importlib.resources` for the release-gate scratch database) and imports no `roottrail_app` code (import-linter contract 7) |

The former deviation "~18 build modules" was removed on 2026-12-09: the backend has 8 modules, now 8
uv workspace packages (see module justification table and research R21), with package boundaries
enforced by import-linter contracts instead of extra modules. The 2026-12-10 switch of the backend
to Python (P13, R25) adds no deviation: it follows constitution v1.2.0. The split into two processes
(`roottrail-api`, `roottrail-worker`) from one image is not a new module or service in the sense of
Engineering Standards "Quality": it is one codebase with two entrypoints, justified in the
Structure Decision.
