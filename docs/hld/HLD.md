# RootTrail — High-Level Design: Investigate MVP

| | |
|---|---|
| **Version** | 0.2 |
| **Date** | 2026-12-13 (0.1: 2026-12-10) |
| **Status** | Updated to the built system: phases 1-9 committed, phase 10 (polish) in progress; see §1.6. For architecture & security review |
| **Feature** | `001-investigate-mvp` |
| **Sources** | [Vision PRD](../../RootTrail%20Vision%20PRD%20Self-Improving%20AI%20Reliability%20Platform.md) · [Feature spec](../../specs/001-investigate-mvp/spec.md) · [Implementation plan](../../specs/001-investigate-mvp/plan.md) · [Research R1-R26](../../specs/001-investigate-mvp/research.md) · [Data model](../../specs/001-investigate-mvp/data-model.md) · [Contracts](../../specs/001-investigate-mvp/contracts/) · [Quickstart](../../specs/001-investigate-mvp/quickstart.md) · [Constitution v1.3.0](../../.specify/memory/constitution.md) · [ADR-001 to ADR-025](../adr/) · [Onboarding course](../../notebooks/README.md) |

This document summarises the design. Where it conflicts with them, `plan.md` and `research.md` are
authoritative. Research decisions are cited as **R*n***, requirements as **FR-*nnn*** and success
criteria as **SC-*nnn***. The decisions are recorded as ADR-001 to ADR-025 in [`docs/adr/`](../adr/).

---

## 1. Purpose, scope and audience

### 1.1 Purpose

RootTrail Investigate is the first capability of the RootTrail platform described in the PRD. When
an Alertmanager or Grafana alert fires for a pilot service, RootTrail records it,
deduplicates and correlates it, and runs a bounded, auditable agent pipeline. The pipeline gathers
evidence through read-only connectors and produces a ranked, evidence-cited root-cause analysis
(RCA), or the outcome "insufficient evidence". The RCA is posted to Mattermost and shown in a web UI
with the full trace. Resolver grades feed the KPIs, incident memory and the replay benchmark.

### 1.2 Audience

Architecture and security reviewers preparing the **week-1 security and architecture sign-off** of
the pilot. Implementers should use the plan, research and contracts directly.

### 1.3 Scope

| In scope (MVP) | Out of scope (this feature) |
|---|---|
| Alert intake from Alertmanager and Grafana unified alerting via authenticated webhooks (FR-001) | PagerDuty and Opsgenie intake; ServiceNow intake (planned follow-on feature 002, see §1.5) |
| Common alert record, routing to onboarded services, dedup and correlation (FR-002 to FR-004) | Topology or causal correlation across services (R4) |
| Read-only evidence connectors: Prometheus, Elasticsearch/OpenSearch, Kubernetes, Git (FR-005, FR-006) | Splunk, Datadog, New Relic, Dynatrace, Loki and Tempo connectors; traces, profiling, memory-dump analysis |
| Fixed agent pipeline with adversarial verifier, citations and calibrated confidence (FR-010 to FR-015); verifier budget reserved, and a skipped verification labelled "UNVERIFIED - partial" (FR-037) | Any remediation or write action; autonomy levels |
| Budgets, a fail-closed kill switch and a concurrency-limited queue (FR-016 to FR-018, FR-038) | — |
| Self-hosted inference only (FR-019) | External model APIs (would need a constitution amendment) |
| Mattermost delivery behind a chat-delivery SPI, shadow and assist modes (FR-020 to FR-023) | Slack and Microsoft Teams delivery (possible later behind the SPI) |
| Web UI with investigation list, immutable trace and OIDC SSO with per-service access control and an auditor role (FR-024 to FR-027, FR-040) | ServiceNow ticket updates (work notes come with feature 002), ITSM reporting, automatic problem tickets |
| Grading, KPIs, incident memory and a **one-time** historical import (FR-028 to FR-033) | Scheduled or ongoing re-import |
| Service onboarding, audit and first-acknowledgement tracking (FR-034 to FR-036) | A2A federation |
| Intake hardening: source allow-list, rate limit, per-service hourly cap; anti-replay Mattermost callbacks (FR-039, FR-041) | — |
| English-language alerts, logs and RCAs | Other languages |

### 1.4 Pilot gates this design supports

The PRD pilot runs for two quarters on 3 to 5 critical services. This feature covers the
investigation capability for the first three phases. The fourth phase ("limited autonomy") needs
write actions, which this feature does not provide.

| Pilot phase (PRD) | Gate | What this design provides |
|---|---|---|
| Weeks 1-4, Foundation | Security sign-off; KPI baselines published | Read-only connectors and credentials, the safety module (§4), audit (§6) and this HLD for review. Baselines come from ServiceNow and on-call data outside RootTrail |
| Weeks 5-12, Shadow mode | RCA top-1 accuracy ≥ 50% on graded incidents (SC-003) | Shadow posting to a private channel, grading from Mattermost and the web UI, accuracy KPI (FR-028 to FR-031) |
| Weeks 13-20, Assist mode | ≥ 70% of engineers rate RCAs useful (SC-004) | Per-service switch to assist mode (FR-022), usefulness ratings, incident memory. The PRD also posts RCAs to ServiceNow tickets in this phase; that needs feature 002, targeted to land before week 13 (§1.5, §13) |
| Weeks 21-26, Limited autonomy and bake-off | Go/no-go on the KPI table | Not covered: no write actions exist in this feature (Principle III) |

The MVP pilot targets are: time to RCA under 10 minutes (SC-001), 80% of alerts auto-triaged
(SC-002), 60% top-1 accuracy (SC-003), 70% usefulness (SC-004) and zero unapproved actions (SC-005).

### 1.5 Deviations from the PRD for the MVP

These differences from the Vision PRD are intentional for this feature. The spec is not changed by
this table; it records why the MVP differs and which source decided it.

| PRD says | MVP does | Reason | Deciding source |
|---|---|---|---|
| Model choice: "any model: frontier APIs, open-weight, or our own fine-tuned model" | Self-hosted open-weight models only, on the platform team's in-boundary vLLM service | No prompt, evidence or result data may leave the boundary; an external model endpoint needs a constitution amendment | Constitution Principle I; spec FR-019; plan decision P2 |
| "Model-agnostic design via LiteLLM" | No LiteLLM; a thin in-process `llm` gateway package with per-task routing over OpenAI-compatible endpoints (Pydantic AI) | LiteLLM is an extra proxy service, still needs per-task routing, and cannot see tool calls or wall clock for budgets | Research R7 (and R5) |
| "Meet engineers in Slack"; chat delivery generally | Mattermost (self-hosted) only, behind a chat-delivery SPI so Slack and Teams can be added later | The pilot uses self-hosted Mattermost | Spec clarification 2026-12-08 (chat platform); FR-020 |
| Read-only ServiceNow connector in the foundation phase; RCAs posted to ServiceNow tickets in assist mode | No ServiceNow integration in 001; ServiceNow INC intake and work-note posting are the planned follow-on feature 002, targeted before pilot week 13; KPI baselines come from ServiceNow outside RootTrail | Keeps 001 strictly read-only and small; the work note is the first write action and needs its own policy grant and security review | Spec Assumptions (out of scope) and clarification 2026-12-09 (ServiceNow → 002); plan decision P6 |

### 1.6 Implementation status (2026-12-13)

The design below is built as described, except where this table or a section marks an item as open. Task
numbers refer to [tasks.md](../../specs/001-investigate-mvp/tasks.md).

| Phase | Scope | State |
|---|---|---|
| 1-2 | Setup and foundation: workspace, domain, schema and migrations, safety (redaction, policy, budgets, kill switch, hash-chained trace and audit), model gateway, auth, Helm chart | Committed |
| 3 (US1) | Alert → investigation → verified, cited RCA in Mattermost | Committed |
| 4 (US7) | Kill switch API and UI, roles and per-service ownership, audit log, user-bound single-use Mattermost callbacks, webhook hardening | Committed |
| 5 (US2) | Investigation history, detail and paged trace API with `chainVerified` (§7.1) | Committed |
| 6 (US3) | Grading (web, Mattermost dialog, usefulness), KPIs and monthly snapshots, acknowledgement tracking, grade reminders | Committed |
| 7 (US4) | Shadow and assist posting modes, assist accuracy gate, dual-approval waiver and its expiry (§5.6) | Committed |
| 8 (US5) | Deduplication with volatile labels, correlation, late alerts and RCA amendments, follow-ups, hourly cap, the queue and budgets | Committed |
| 9 (US6) | Similar past incidents (retrieval, re-score, `CONTRADICTED` leads), historical import with redaction, memory promotion gate, per-release benchmark gate, graded investigations as benchmark cases (§4.5, §5.5) | Committed |
| 10 | Retention and partition maintenance, MCP server (worker-executed), internal ingress for machine paths, content audit CronJob, log-safety test, performance and load tests, runbooks, security review package | In progress (uncommitted on 2026-12-13) |

**Open items**

| Item | What is missing | Effect |
|---|---|---|
| **T177a** | Full-pipeline replay of benchmark cases. The pilot suite and the memory promotion suite score cases with the retrieval-only replayer (`RetrievalReplayer`: which similar incidents and category memory offers), not by re-running the investigation with the chat models | Prompt, routing and chat-model changes do not yet move the pilot metrics; the release gate and the promotion gate measure retrieval quality only. Must land before the pilot relies on the release gate |
| **T190a** | TLS in transit (Ingress → `roottrail-api`, API/worker → Postgres with `sslmode=verify-full`, model endpoint, connectors) and encryption at rest | Blocked on the week-1 security sign-off (open item OI-S2, risk 12). Diagram 02 marks the affected links "TLS: T190a" |
| **T014a** | Local Keycloak (dev OIDC IdP with the test users and groups), OTel Collector and optional model profile in `deploy/local/compose.yaml` | Locally, signed-in users (e.g. waiver approvers) are created as server-side sessions by hand (§8.5) |
| Pilot placeholders | `values-pilot.yaml`: host names, ingress classes, OIDC issuer and client, group names, Mattermost channel ids, model endpoints, alert-source CIDRs and tokens | Filled in by the platform team at installation; the chart refuses some unsafe combinations (for example an internal Ingress equal to the public one) |

---

## 2. Goals, constraints and design principles

### 2.1 Goals

1. Post an evidence-cited RCA (or "insufficient evidence") before a human acknowledges the alert,
   within a median of 10 minutes of the alert firing (SC-001, SC-002).
2. Make every conclusion checkable. Each hypothesis cites evidence items that an engineer can open
   and reproduce (SC-006), and the full trace can be viewed and replayed (SC-007).
3. Be safe by construction. No write path exists, untrusted text cannot drive tool calls, content
   is redacted before it reaches a model or storage, and a kill switch and budgets apply to every
   investigation.
4. Make the KPIs and the benchmark computable from stored data (Principle IV).

### 2.2 Constraints

| Constraint | Source |
|---|---|
| Runs entirely inside our Kubernetes (cloud or on-prem, air-gap capable); no runtime SaaS dependency | Constitution I, FR-019 |
| Fixed stack: Python 3.13 (uv workspace), FastAPI, Pydantic AI, SQLAlchemy 2 + Alembic; TypeScript strict, React, Vite; PostgreSQL + pgvector; pnpm; Helm | Constitution ES-Stack; backend language switched from Java/Spring by the product owner on 2026-12-10 (R25) |
| Self-hosted open-weight models behind a model abstraction; model choice is per-task configuration | Constitution ES-Stack, R7 |
| 1-year retention for traces, evidence, grades and RCAs; audit events retained separately (default 7 years); database backups expire within 35 days | FR-026, FR-035, SC-011; plan P5 |
| PostgreSQL provisioned in-cluster by the CloudNativePG operator; vLLM provided by the platform team as a shared in-boundary service | plan decisions P1, P2 |
| Pilot scale: 3-5 services, ≤ 1,000 alert notifications/day, ≤ 200 investigations/day, ≤ 10 concurrent investigations | plan Scale/Scope |
| English only | spec Assumptions |

### 2.3 Principles and their architectural consequences

| Constitution principle | Architectural consequence | Where |
|---|---|---|
| **I. Our cloud, our data** | All components run in our Kubernetes. Models run on the platform team's shared in-boundary vLLM service and are reached only through the `llm` module. An egress NetworkPolicy blocks the internet, and model base URLs are validated against allowed in-cluster/private CIDRs at startup. Memory, benchmark and audit data are stored in Postgres | §4, §8; R7; quickstart V12 |
| **II. Evidence before answers** | Hypotheses must cite evidence IDs (`E1`…`En`), which are validated mechanically. Uncited hypotheses are dropped. `INSUFFICIENT_EVIDENCE` is a first-class outcome. A distinct VERIFY phase tries to falsify the leading hypothesis, with its budget reserved before evidence gathering, and confidence is calibrated deterministically. If VERIFY is still skipped (kill switch, hard deadline), the RCA is labelled "UNVERIFIED - partial", confidence is capped and it is excluded from accuracy KPIs (constitution v1.1.0, FR-037) | §5; R1, R5, R19; agent-structured-outputs |
| **III. Humans set policy, agents do toil** | No write tools exist for investigated systems; the only write is the approved chat-message action type (FR-006), policy-checked by a Mattermost allow-list guard and audited as an approved `WRITE`. The `safety.policy` package validates every query intent against the service scope. Scope and budgets are versioned config and audited service settings. Assist mode (RCAs in the incident channel) is granted per service only through the accuracy gate, or the time-limited, dual-approval (tech lead + product lead), audited, self-expiring waiver that Principle III (constitution v1.3.0) allows for an autonomy gate and that keeps the accuracy visible (FR-045), plus an audited operator reason, and revoked instantly by switching back to shadow (FR-044, §5.6). The kill switch revokes activity instantly. No autonomy is granted in this feature | §4, §5; R2, R11, R15 |
| **IV. Measured, not claimed** | The `eval/` harness runs a replay benchmark with a baseline-and-waiver gate. KPIs are SQL over stored data, with monthly snapshots kept after the data is purged | §4.5, §6; R17, R20 |
| **V. Learns from every incident** | Every investigation outcome (`INVESTIGATION_OUTCOME`), grades, postmortems attached when grading (FR-043) and the historical import feed `incident_memory_entry` with provenance; only entries with a known actual cause are retrieved. New entries are `PENDING` and reach retrieval only through the batch promotion gate, a scheduled replay-benchmark run with waiver (FR-042). A memory lead becomes a hypothesis only if current evidence supports it (the comparability check) | §5, §5.5, §6; R6, R8, R22 |
| **VI. Open and composable** | RootTrail's own telemetry is emitted with OTel. A connector SPI and a chat-delivery SPI isolate vendors. Tools are published over MCP (validated in `roottrail-api`, executed by `roottrail-worker`, plan P15) but invoked in-process by the pipeline (justified deviation #1). A2A does not apply to this feature | §7; R10, R18 |
| **VII. Safe by default** | One `safety` module holds the safety boundary: redaction (single choke point), policy and read-only guard, budget ledger, a fail-closed kill switch, and the append-only hash-chained trace and audit. Each package has its own test suite. Intake and callbacks are hardened: source allow-list, rate limit, per-service hourly cap, user-bound single-use callbacks, per-service access control (FR-038 to FR-041) | §4, §5, §6, §7; R2, R3, R4, R5, R10, R11, R13, R14 |
| ES-Quality: simplicity first | One application built from 8 workspace packages, each justified in the plan, run as two processes (API and worker). Package boundaries are enforced by import-linter contracts rather than by more packages | §4; R21 |
| Workflow: security review | The whole `safety` module and connector credential handling are flagged for review by the security and risk partner, who also sets the final audit retention | plan Constitution Check |

The plan records two justified deviations: **#1**, MCP tools are invoked in-process by the internal
pipeline, and **#2**, `eval/` is a separate workspace member that is never installed in the runtime image.

---

## 3. System context

![System context](diagrams/01-system-context.svg)

*Figure 1. System context: actors, the RootTrail system and the external systems it reaches
inside our boundary.*

### 3.1 Actors

| Actor | Interaction |
|---|---|
| On-call engineer | Receives the RCA in Mattermost, opens the evidence links and the web UI, presses **Acknowledge** |
| Resolver | Grades the RCA (correct / partially correct / wrong + actual cause) and rates usefulness, in Mattermost or the web UI |
| RootTrail operator (`OPERATOR` role) | Onboards services, sets posting mode, budgets and the kill switch, reviews traces and audit, runs the historical import; only for services whose owning groups include them; global actions need the platform-operator group (FR-040) |
| Reliability lead | Reviews KPIs for the pilot gates |
| Viewer (`VIEWER` role) | Engineers on a pilot service, through the service's owning SSO groups; read that service's investigations and traces, and can grade them (FR-040) |
| Auditor (`AUDITOR` role) | Security reviewers; read all services, traces, KPIs and the audit record; no change rights, cannot grade (FR-040) |

### 3.2 External systems

All external systems are self-hosted inside our boundary.

| System | Direction | Interface | Auth | Purpose |
|---|---|---|---|---|
| Alertmanager | in | Webhook `POST /api/v1/intake/alertmanager` | Bearer token per source instance, plus source network allow-list and rate limit (FR-041) | Alert intake |
| Alertmanager / Grafana built-in Alertmanager | out (read) | `GET /api/v2/silences` (`alertsource` reader) | Read-only credential where required | First-acknowledgement detection (FR-036) |
| Grafana unified alerting | in | Webhook `POST /api/v1/intake/grafana` | Bearer token per source instance, plus source network allow-list and rate limit (FR-041) | Alert intake |
| Prometheus-compatible metrics | out (read) | HTTP query API (allow-listed) | Read-only | Evidence |
| Elasticsearch / OpenSearch | out (read) | `_search` REST DSL (allow-listed) | Read-only | Evidence |
| Kubernetes API (investigated clusters) | out (read) | official `kubernetes` Python client, `get`/`list` only, never `secrets` | Read-only ServiceAccount or kubeconfig per cluster | Evidence (events, workloads, rollouts) |
| Git hosting | out (read) | `git fetch` (allow-listed git CLI wrapper) into a local read-only bare mirror | Read-only deploy key or token | Evidence (recent changes) |
| Mattermost (self-hosted) | out and in | REST API v4 (out); button and dialog callbacks (in) | Bot personal access token (out); HMAC-signed context, user-bound with a single-use nonce for state changes (in, FR-039) | RCA delivery, grading, acknowledgement, reminders |
| Organisation IdP | out | OIDC Authorization Code + PKCE (web UI); JWKS for bearer tokens (`/mcp`) | — | SSO; roles (viewer, operator, auditor) and per-service owning groups from group claims |
| vLLM (platform team's shared in-boundary service; not part of the RootTrail chart) | out | OpenAI-compatible `/v1/chat/completions`, `/v1/embeddings` | RootTrail API key per model profile, per-role quotas; in-boundary hosts only | Inference and embeddings |
| PostgreSQL (CloudNativePG cluster in the RootTrail namespace) | out | PostgreSQL protocol (psycopg 3 via SQLAlchemy 2) | CNPG-managed roles: migration role (Job only), runtime role (no DDL), retention role | All persistent data |
| OTel Collector (in-cluster) | out | OTLP | — | RootTrail's own telemetry |
| Other in-boundary agents | in | MCP over streamable HTTP at `/mcp`, internal Ingress only | OIDC access token with the operator role | Read-only tool access |
| Grafana Explore, Kibana / OpenSearch Dashboards, repository UI | link only | URLs in evidence items | The source system's own access control | Raw data for authorised users (redaction edge case) |

### 3.3 Walkthrough

1. An alert source posts a webhook to `roottrail-api`. In one transaction it records the alert,
   routes it to an onboarded service, deduplicates and correlates it, and enqueues the investigation.
2. The `roottrail-worker` process runs the investigation. Planning is done by models on the platform team's vLLM service; queries are executed by
   deterministic, policy-checked connectors against the service's own data sources.
3. The RCA goes to Mattermost: the private shadow channel or the service's incident channel. Buttons
   call back into RootTrail for acknowledgement and grading.
4. Engineers use the web UI (behind SSO) for the investigation list, trace, KPIs and admin functions.
5. Separately, RootTrail polls the alert sources' silences API (read-only) so that a silence counts
   as a human acknowledgement for the auto-triage KPI.

---

## 4. Architecture overview

### 4.1 Modular monolith rationale

The backend is **one Python 3.13 application** in a **uv workspace** (`backend/packages/`), built
from **8 workspace packages** (`roottrail-<module>`, import name `roottrail_<module>`) with
package boundaries enforced by import-linter contracts. It ships as **one image** that runs as two
processes: `roottrail-api` (FastAPI on Uvicorn: REST API, intake with dedup and correlation, which
enqueues investigations, Mattermost callbacks, `/mcp` (authenticated, validated and handed to the
worker as a tool-call job) and import uploads; it never runs investigations or tool calls and holds
no connector or vLLM credentials; it holds the Mattermost bot token only for the three callback
follow-ups, behind an allow-list guard, plan P18) and `roottrail-worker` (asyncio worker: everything
from the queue onward, `/mcp` tool calls from the `worker_call` queue, plus grade reminders, silences polling, KPI snapshots, scheduled retention purges, import
processing, memory-promotion bookkeeping and assist-waiver expiry; plan P15). The only Kubernetes
Jobs are the Alembic migration Job, the `roottrail-content-audit` CronJob (read-only
`roottrail_auditor` role, plan P16) and the eval Jobs. The UI is a separate SPA, and evaluation is a
separate workspace member (`eval/`) that never enters the runtime image. The backend language was
switched from Java/Spring to Python by the product owner on 2026-12-10 (R25); the architecture,
modules, safety model and behaviour are unchanged.

- **Why a monolith.** For a 3-5 service pilot, one codebase and one image keep operations simple:
  one chart, one database. The investigation runs inside one worker process, one transaction scope
  and one trace, with no network hops between the planner, policy and executor.
- **Why packages.** Separate workspace packages with declared dependencies fix the direction where
  it matters. Vendor code and Pydantic AI never reach `domain`, and the security-critical code is
  one reviewable package (`safety`).
- **Why import-linter.** It replaces the isolation of the earlier 18-module layout, which the
  product owner rejected on 2026-12-09 because the build overhead was out of proportion to the
  pilot. The contracts run in CI (`uv run lint-imports`) and fail the build.

Alternatives recorded in R21: 18 fine-grained modules (rejected), a single package with
sub-packages only (rejected: nothing would keep vendors out of `domain`, and `eval/` needs reusable
test fixtures), and contracts by convention only (rejected: not enforced). The sources do not
evaluate a microservices split explicitly. The plan's only rationale is that one application keeps
operations simple for a 3-5 service pilot.

### 4.2 Modules

![Components](diagrams/03-components.svg)

*Figure 2. Backend workspace packages (`roottrail_<module>`), key sub-packages, allowed dependency
direction and the two processes, `roottrail-api` (FastAPI) and `roottrail-worker`.*

| Package (`backend/packages/<module>`) | Responsibility | Key sub-packages (`roottrail_<module>.…`) | Allowed dependencies |
|---|---|---|---|
| `domain` | Entities, value types, IDs, enums (Pydantic v2 models and frozen dataclasses), `clock`, errors and ports (`typing.Protocol`) | `model`, `ports`: `InvestigationRepository`, `AlertRepository`, `ServiceCatalog`, `SimilarIncidentFinder`, `RcaPublisher`, `GradeRecorder`, `SilenceSource`, `AcknowledgementRecorder`, `ServiceAccessPolicy` (per-service access, implemented in `app.security`), `InvestigationOutcomeSink`, `ShadowAccuracySource` | None (stdlib and pydantic only; no framework or vendor libraries) |
| `connectors` | Connector SPI v1 and read-only implementations; contract test suite and fixture connector | `spi`, `prometheus`, `elasticsearch` (ES + OpenSearch), `kubernetes`, `git`, `alertsource` (silences reader); `testing` (`ConnectorContractSuite`, `FixtureConnector`; excluded from built wheels) | `domain` |
| `safety` | The safety boundary, one sub-package per concern, each with its own tests | `redaction`, `policy` (scope + read-only guard), `budget`, `killswitch`, `trace` (append-only trace + audit stores, hash chain, `TraceRetentionPurger` for every trace/evidence/audit purge) | `domain`, `connectors` (`spi` only) |
| `llm` | Model abstraction: `ModelGateway`, `EmbeddingGateway`, per-role routing profiles, Pydantic AI and `openai` clients for OpenAI-compatible endpoints | `gateway`, `profiles`, `providers` | `domain`, `safety` |
| `investigation` | Core workflow | `intake` (normalisers, routing), `correlation` (dedup), `queue` (leases, dispatch), `pipeline` (state machine, prompts, schemas, tool definitions, RCA rendering), `catalog` (service onboarding, posting mode, assist gate, routing rules, audited changes), `ack` (acknowledgement tracking) | `domain`, `connectors` (`spi`), `safety`, `llm` |
| `knowledge` | Learning loop; reused by `eval/` | `memory` (embeddings, retrieval of `ACTIVE` entries, promotion batches and decisions, FR-042), `importer` (historical import), `grading`, `kpi` (queries, monthly snapshots) | `domain`, `safety`, `llm` |
| `delivery` | Chat Delivery SPI v1 and the Mattermost implementation | `spi`, `mattermost` (posting, callbacks, retries, reminders); `testing` (`ChatDeliveryContractSuite`) | `domain`, `safety` |
| `app` | Composition root and entrypoints: `api` (FastAPI routers, including webhook and Mattermost callback endpoints), `security` (OIDC BFF via Authlib, server-side sessions in Postgres, CSRF, roles, per-service access), `wiring` (builds the connector implementations and wraps each in the `safety` decorators), `mcp` (MCP server: validation in the API, tool execution in the worker), `workercall` (the `worker_call` hand-off queue for `/mcp` tool calls between API and worker, plan P15), `worker` (asyncio worker process, including the scheduled retention purge on a separate `roottrail_retention` connection pool used only by `safety.trace.TraceRetentionPurger`), `jobs` (one-shot commands: `migrate` for the Helm hook; `content-audit` for the content-audit CronJob; `retention` and `assist-waiver-expiry` as dev/test triggers only), `config` (pydantic-settings, startup validation), `db` (SQLAlchemy 2 async engine and table metadata), `observability`; all Alembic migrations (`backend/packages/app/migrations`, run only by the migration Job); import-linter and architecture tests | — | All packages; nothing depends on `app` |

`investigation` and `knowledge` are **peers**. They interact only through `domain` ports wired in
`app`, so neither imports the other. Connector implementations and `delivery.mattermost` are
imported only by `app.wiring`. `safety` sees only `connectors.spi`: its decorators wrap any
`Connector`, and `app.wiring` applies them to each implementation.

### 4.3 Boundary enforcement (import-linter, R21)

The contracts are declared in `[tool.importlinter]` in the root `pyproject.toml` and run in CI
(`uv run lint-imports`), alongside the package dependencies declared in each package's
`pyproject.toml`. A few rules that import-linter cannot express (for example, which code writes the
trace tables) are covered by architecture tests in `backend/packages/app/tests/architecture/`.

| # | Rule |
|---|---|
| 1 | `roottrail_domain` imports no other RootTrail package and no framework or vendor library (stdlib and pydantic only) |
| 2 | Outside `roottrail_connectors`, only `roottrail_connectors.spi` may be imported (except by `roottrail_app.wiring`). Connector implementation sub-packages are independent of each other. Vendor libraries (`kubernetes`, `elasticsearch`, `opensearchpy`) stay inside their own sub-package, and `subprocess` is used only in `roottrail_connectors.git` |
| 3 | `roottrail_safety` depends only on `roottrail_connectors.spi`, never on a connector implementation. Only `roottrail_app.wiring` constructs implementations and wraps each in the `safety` decorators (redaction, tracing, policy guard with budget and kill switch). `investigation` receives only the decorated `Connector` registry (policy → tracing → redaction → implementation) |
| 4 | Each `roottrail_safety` sub-package is a slice with no cycles. Only `roottrail_safety.trace` writes, purges or drops partitions of `trace_step`, `evidence_item` and `audit_event` (the retention job calls `safety.trace.TraceRetentionPurger`; no exception), and audit events are built only through its typed builders |
| 5 | `pydantic_ai` and `openai` are imported only in `roottrail_llm`; `mcp` only in `roottrail_app.mcp`. Mattermost API code lives only in `roottrail_delivery.mattermost`, and nothing outside `roottrail_delivery` (except `roottrail_app.wiring`) imports it |
| 6 | No import cycles anywhere in the code base; `roottrail_investigation` and `roottrail_knowledge` never import each other |
| 7 | Nothing outside `roottrail_app` imports `roottrail_app`; per-service access control is the `domain` port `ServiceAccessPolicy`, implemented only in `roottrail_app.security` and used by `investigation`, `knowledge` and `delivery` |
| + | No non-test code imports a `*.testing` sub-package, and no runtime package imports `roottrail_eval` |

### 4.4 Repository layout

| Area | Contents |
|---|---|
| `pyproject.toml`, `uv.lock`, `.python-version` | uv workspace root (virtual, not a package): members `backend/packages/*` and `eval`; dev dependency group; shared config for ruff, pyright (strict), pytest, import-linter and Alembic. The committed `uv.lock` pins every version; `.python-version` is `3.13` |
| `backend/packages/<module>/` | One package per module (`domain`, `connectors`, `safety`, `llm`, `investigation`, `knowledge`, `delivery`, `app`), each with its own `pyproject.toml` (hatchling), source in `src/roottrail_<module>/` and tests in `tests/`. `testing/` sub-packages are excluded from built wheels, so test fixtures never reach the runtime image. Alembic migrations live in `backend/packages/app/migrations` |
| `ui/` | pnpm workspace. `apps/web` is the SPA (React 19, Vite, TypeScript strict, TanStack Query + Router) with `src/{routes,components,features,lib}` and `tests/{unit (Vitest), e2e (Playwright)}`. `packages/api-client` is generated from `contracts/openapi.yaml` with openapi-typescript. About 10 screens: investigations list/detail/trace, grading, KPIs, services, kill switch, audit, imports |
| `deploy/` | `charts/roottrail` (Helm) and `local/` (Docker Compose dev stack and fault-injection scripts) |
| `eval/` | Workspace member `roottrail-eval` (`roottrail_eval`), never installed in the runtime image (see §4.5) |

### 4.5 `eval/` as a separate workspace member

`eval/` is a **separate uv workspace member** (`roottrail-eval`), not one of the runtime packages
(Complexity Tracking #2). It depends on the backend packages, is never installed in the runtime
image, and builds its own `roottrail-eval` image for the in-cluster Jobs. It contains the harness
(replay runner, scorers, baseline compare, report writer), `cases/synthetic/` (committed synthetic
cases, the injection corpus and a sample import bundle) and `baselines/` (per-release baseline
metrics).

The harness runs the **real pipeline** with three substitutions: the **fixture connector**, which
comes from `roottrail_connectors.testing` and is excluded from the runtime wheels and image; the
real model gateway, pointed at a configured vLLM; and a fixed clock.

There are three suites:

- **Synthetic suite**: runs in CI against a small model or recorded model responses. A regression
  fails CI unless a reviewed waiver file `eval/baselines/waivers/<release>.yaml` (tech lead and
  product lead, reason, waived metrics, expiry) exists.
- **Pilot suite**: real cases stored in Postgres `benchmark_case`, from the import and from graded
  investigations (`origin=GRADED_INVESTIGATION`, replayable from their stored evidence). It runs
  in-cluster as a scheduled or manual Job because the cases are internal data.
- **Memory promotion suite** (FR-042, R22): the pilot cases replayed with and without the pending
  memory batch, run daily by the `roottrail-memory-promotion` CronJob (§5.5).

Metrics per run: top-1 and top-3 accuracy (excluding cases whose RCA came out "UNVERIFIED -
partial", which are counted separately, FR-037), insufficient-evidence rate, citation validity,
verifier flip rate, cost, latency and injection-corpus pass rate. A regression against the baseline needs a
recorded waiver from the tech lead and product lead (`benchmark_run.waiver`) (R17).

**Per-release benchmark gate (as built).** A Helm pre-upgrade hook runs `roottrail-eval run --suite pilot
--release <version>` (`ReleaseGate`): it creates a scratch database migrated to the candidate's schema (role
`roottrail_gate`), replays the pilot suite, and compares the gated metrics (top-1, top-3, citation validity,
injection pass rate) with the last accepted (`PASSED` or `WAIVED`) run of another release. No regression → `PASSED`;
regression or a failed run → `FAILED`, which stops the upgrade until a dual-approval waiver makes the run `WAIVED`
(`POST /api/v1/admin/benchmark-runs/{id}/waiver-approvals`). **A first release with no accepted baseline
`PASSED` and becomes the baseline** (decided 2026-12-13). The run writes a Markdown report shown on the web UI's
benchmark-runs page.

**Graded investigations become cases.** Grading writes or updates a `GRADED_INVESTIGATION` benchmark case in
the same transaction (fixtures from the stored, redacted evidence, label from the latest grade; "UNVERIFIED -
partial" never labels a case). When retention purges the evidence the case becomes `LABEL_ONLY`.

**Open (T177a).** The pilot and memory-promotion suites currently replay **retrieval only** (§1.6); the
full-pipeline replay through the chat models described above is the follow-up task T177a.

---

## 5. Investigation lifecycle and data flow

![Investigation flow](diagrams/04-investigation-flow.svg)

*Figure 3. Investigation flow from alert intake to incident memory, with the policy, redaction and
trace choke points: intake and correlation in `roottrail-api` (FastAPI), everything from the queue
onward in `roottrail-worker`.*

The pipeline is a **fixed, code-defined state machine**, not a free-form agent loop (R1). Models
only produce structured JSON (plans, hypotheses, findings). Deterministic code validates and
executes everything else.

```text
INTAKE ─► CONTEXT ─► PLAN ─► GATHER ─┐
                      ▲              │ (rounds ≤ maxRounds, default 3)
                      └── REFINE ◄───┘
                               │
                               ▼
                         HYPOTHESIZE ─► VERIFY ─► RANK/CALIBRATE ─► REPORT ─► DELIVER
```

### 5.1 Stages and ownership

| # | Stage | What happens | Model role | Owner (module.package) |
|---|---|---|---|---|
| 1 | **Intake** | Before parsing, the caller address is checked against the source's network allow-list (403), the per-source bearer token is compared in constant time (401), and a per-source rate limit applies (429); 401 and 403 write a `WEBHOOK_AUTH_REJECTED` audit event (FR-041, R4). The webhook returns 202 once the alerts are recorded. The payload is normalised to the common alert record (FR-002), annotations are redacted, and the alert is routed by `AlertRoutingRule` (first match by priority). Alerts for services that are not onboarded are recorded as `NOT_ONBOARDED`; malformed payloads are rejected and logged | — | `roottrail-api`: `app.api` (FastAPI router), `investigation.intake`, `safety.redaction` |
| 2 | **Dedup / correlation** | `alert_key = sha256(source_type:source_instance:source_fingerprint)`; if the source has no fingerprint, the key falls back to a hash of the sorted labels without volatile ones. A re-fire updates the existing alert row (`last_seen_at`, `notification_count`, status); it never inserts a new row. A new alert joins the service's open group if the group opened less than 10 min ago (configurable) and its investigation is `QUEUED` or `RUNNING`. This runs in `roottrail-api` within the intake transaction, under `pg_advisory_xact_lock(hash(service_id))`, and that transaction enqueues the investigation. Opening a new investigation is refused once the service's hourly cap (`max_investigations_per_hour`, default 20) is reached: the alert is recorded and correlated with disposition `CAPPED` ("not investigated (capped)", FR-041). Late alerts after completion attach as `LATE` members; a late alert with higher severity opens a `follow_up_of` investigation (R4) | — | `investigation.correlation` |
| 3 | **Queue** | Postgres queue on `investigation`: `FOR UPDATE SKIP LOCKED`, ordered by `severity_rank`, then `first_alert_at`. A global concurrency cap (default 10) is enforced under an advisory lock. Leases have a 10 s heartbeat; an expired lease is re-queued once, then the investigation fails. Each investigation runs as an asyncio task in the `roottrail-worker` process; every stage from here on runs in the worker, and the API process never runs investigations (R12) | — | `investigation.queue`, `app.worker` |
| 4 | **Context** | Deterministic step. Loads the service onboarding, the alert group and the look-back windows (alert window + 60 min of telemetry, 24 h of changes), and the top similar incidents. Retrieval reads only promoted (`ACTIVE`) memory entries (FR-042, §5.5), filters by service, takes the top 20 by cosine, re-scores with deterministic features and keeps the top 3 (R8) | — | `investigation.pipeline`; memory via the `SimilarIncidentFinder` port (`knowledge.memory`) |
| 5 | **Plan** | The planner emits a `QueryPlan`: up to 8 typed intents with arguments and a reason. It executes nothing | `planner` | `investigation.pipeline` → `llm` |
| 6 | **Policy validation** | Each intent is checked for JSON schema, tool allow-list, service scope (data sources, namespaces, index patterns, label matchers, repos), look-back caps, tool-call budget and kill switch. Every decision is recorded as a `POLICY_DECISION` trace step (allow or deny, with a rule id) | — | `safety.policy` |
| 7 | **Gather / redact** | Approved intents run through the decorated connector: `PolicyEnforcingConnector → TracingConnector → RedactingConnector → implementation`. A wire-level read-only allow-list blocks anything else (`EXTERNAL_CALL_BLOCKED`). Results are redacted, stored as `EvidenceItem`s (`E1`…), and summarised deterministically (caps, top series, clustering of log error signatures). If redaction fails, the content is withheld (fail closed) | — | `connectors.<impl>`, `safety.{policy,trace,redaction}`, `investigation.pipeline` |
| 8 | **Refine** | Given the evidence summaries, the planner returns one more `QueryPlan` or `done`. The new plan goes through the same validation path. Bounded by `maxRounds` (default 3) and the budget | `planner` | `investigation.pipeline` |
| 9 | **Hypothesise** | The analyst emits up to 5 hypotheses (claim, mechanism, category, at least one citation, confidence 0-1, next steps). Memory leads must be supported by current evidence IDs. This role has no tools | `analyst` | `investigation.pipeline` → `llm` |
| 10 | **Verify** | An adversarial step with a distinct prompt and optionally a different model. The verifier lists predictions that the leading hypothesis (and any hypothesis within 0.1 of it) implies and checks them against the evidence. It may request falsification queries through the same validated executor. It returns `SUPPORTED`, `WEAKENED` or `REFUTED`, with any contradicting evidence. It spends the verifier reserve taken out of the budget before GATHER, so budget exhaustion in earlier phases cannot skip it (FR-037). If the leader is refuted, one extra pass checks the new leader, bounded by what is left of the reserve and the deadline; if that pass cannot run or refutes it too, the outcome is `INSUFFICIENT_EVIDENCE` with the rest listed as unverified leads (FR-013; confirmed by the product owner on 2026-12-10) | `verifier` | `investigation.pipeline` → `llm`, `safety.policy` |
| 11 | **Rank / citation check** | Deterministic step. Unknown citation labels are removed, and hypotheses left with no valid citation are dropped (FR-011). Verifier adjustments are applied: refuted ×0.3 and demoted, weakened −0.15, supported +0.05, capped at 0.95. Scores map to bands: high ≥ 0.75, medium ≥ 0.5. If nothing passes the per-service threshold (default 0.5), the outcome is `INSUFFICIENT_EVIDENCE`. Unavailable sources are recorded as `limitations` (R19). If VERIFY did not run (hard deadline, kill switch), `verification_status=UNVERIFIED_*`, every score is capped (default 0.49, band at most low), and the RCA is labelled "UNVERIFIED - partial" and excluded from accuracy KPIs (FR-037) | — | `investigation.pipeline` |
| 12 | **Report** | A deterministic template renders a versioned `RcaReport` from structured data. An optional summariser writes a 2-sentence summary that may only reference hypothesis IDs. Any URL or text not derived from cited evidence is stripped | `summarizer` (optional) | `investigation.pipeline` |
| 13 | **Deliver** | The channel is chosen from the posting mode at delivery time: shadow → private channel, assist → incident channel (a service reaches assist only through the accuracy gate or an active dual-approval waiver, §5.6, FR-044, FR-045). The RCA is posted through the Chat Delivery SPI. Retries back off from 5 s to 5 min, max 12 attempts over about 1 h. Delivery status is shown on the investigation (R13) | — | `delivery` via the `RcaPublisher` port; `delivery.mattermost` |
| 14 | **Acknowledge / grade** | The first human acknowledgement is the earliest of an Alertmanager silence (30 s poll), the Mattermost **Acknowledge** button (confirmed through a user-bound, single-use callback, FR-039), or a RootTrail action (acknowledge, grade, usefulness, re-delivery). Grades are append-only history, and the latest grade wins. When grading, the resolver may attach a postmortem (link and/or text, web UI or Mattermost dialog); it is redacted before storage and the link is never fetched (FR-043) After 24 h ungraded following resolution, the resolver gets one reminder DM (R13, R20) | — | `investigation.ack` (`AckTracker`), `knowledge.grading` via the `GradeRecorder` port; callbacks in `app` |
| 15 | **Memory** | Every finished investigation creates an `INVESTIGATION_OUTCOME` entry (never retrieved); a graded investigation (or an imported incident) creates an `IncidentMemoryEntry` with provenance and an embedding (`vector(1024)`) of a redacted incident signature (R8), with `status=PENDING` in the open promotion batch (a grade is recorded by `roottrail-api` without model access, so its entry is embedded shortly after by a worker task, at the latest by the promotion run). A grade change, or a grade with an attached postmortem (FR-043), writes a new pending entry that supersedes the active one; the redacted postmortem text is part of the embedded signature. Pending entries are **not** retrieved | `embedding` | `knowledge.memory` → `llm` |
| 16 | **Promote** | A scheduled replay-benchmark run (default daily) evaluates the pending batch against the baseline. No regression (or a recorded waiver) → the batch's entries become `ACTIVE` and feed the CONTEXT stage of later investigations; regression → `REJECTED` with a report (FR-042, §5.5) | — (replays the pipeline roles) | `roottrail-eval` CronJob + `knowledge.memory` (batch bookkeeping in `roottrail-worker`) |

Every model call and connector call is recorded as an append-only, hash-chained `TraceStep` by
`safety.trace`, and emitted as an OTel span that carries IDs and metrics only (R10).

### 5.2 Prompt construction (untrusted-input isolation, R2)

- **Instruction channel.** The system message holds only versioned prompt templates
  (`backend/packages/investigation/src/roottrail_investigation/pipeline/prompts/`). Each template is hashed and recorded as
  `prompt_template_id@sha`. Nothing from alerts, logs, events, commits or memory enters it.
- **Data channel.** Untrusted text goes only in the `user` message, wrapped as
  `<<<EVIDENCE id="E7" source="logs" nonce="…">>> … <<<END nonce>>>` with a per-investigation
  nonce. The redaction pipeline escapes `<<<` inside data.
- **Tools.** No role is given tools to execute: Pydantic AI agents are built without tools and used
  only for typed structured output, so tool execution is off for all roles. Only PLAN, REFINE and
  VERIFY may emit intents, as data.
- **Injection detector.** A deterministic detector flags suspect evidence (`injection_suspected`)
  but never blocks it.
- **Structured output.** Every role answers with JSON constrained by vLLM guided decoding
  (`response_format: json_schema`) and re-validated with Pydantic v2 models. Invalid output is retried once, with
  the retry charged to the budget; after that the phase fails soft.

### 5.3 Budgets and short-circuits

| Mechanism | Behaviour | Outcome |
|---|---|---|
| **Wall clock** (default 8 min, 180-900 s per service, and at least the reserves + 45 s; minimum budgets 180 s and 30,000 tokens with the default reserves, confirmed by the product owner on 2026-12-10, FR-016) | Each investigation has a deadline. Every outbound call gets `timeout = min(perCallTimeout, deadline − now − reserve)`. When the time left before the deadline reaches the reserves, gathering stops; at the deadline itself the worker cancels the investigation's asyncio task, which interrupts in-flight HTTP calls | Gathering stops → HYPOTHESIZE → VERIFY (reserve) → RANK → REPORT; outcome `PARTIAL_BUDGET`, `exhausted_limit=WALL_CLOCK`; the partial RCA is posted with "Partial (budget: …)". If the hard deadline still prevents VERIFY, it is posted labelled "UNVERIFIED - partial" (FR-037) |
| **Tokens** (per service) | Reserve-then-settle. Before a call, the prompt tokens plus `max_tokens` are reserved. `max_tokens` is clamped to the remaining budget, and the actual usage settles the reservation afterwards | As above, `TOKENS` |
| **Tool calls** (per service) | An atomic counter is checked before each connector call | As above, `TOOL_CALLS` |
| **Rounds** (default 3, 1-5) | Caps PLAN/REFINE iterations | REFINE ends; pipeline continues |
| **Verifier reserve** (default 90 s, 12k tokens and the verifier's falsification tool calls) | Taken out of the budget before the first GATHER round; only VERIFY may spend it, so budget exhaustion never skips verification (FR-037, constitution II v1.1.0) | VERIFY always runs unless the kill switch or the hard deadline intervenes |
| **Report reserve** (45 s, 8k tokens) | Held back from every phase except REPORT, so a partial RCA is always produced | — |
| **Kill switch** (global or per service) | Activation writes the `kill_switch` row and an audit event, then `NOTIFY roottrail_kill_switch`. Every API and worker replica `LISTEN`s (psycopg async notifications), with a 2 s polling fallback. It is checked at dequeue, at intake and before every model or connector call. Running investigations are interrupted. **Fail-closed** (FR-038): a replica that cannot confirm the state within `max-staleness` (default 6 s) or cannot read it behaves as if the global kill switch were active | Running → `HALTED` (reason `KILL_SWITCH` or `KILL_SWITCH_UNCONFIRMED`) with a partial RCA, labelled "UNVERIFIED - partial" if VERIFY had not run, shown **only in the UI** (not posted). Queued → stays `QUEUED` until release. New alerts → `NOT_INVESTIGATED (STOPPED)`. Worst case < 10 s (FR-017) |
| **Model unavailable or unrecoverable error** | Waits or fails within the time budget | `FAILED` with a reason, still visible |

The budget ledger lives in memory, owned by the worker that holds the lease, and is checkpointed to
`investigation.usage` at each step so the UI can show live usage; Postgres is not a per-call ledger. Every reservation and settlement
is recorded on a trace step, including a cost estimate (tokens × configured per-model unit cost)
(R5).

### 5.4 Investigation states

`RECEIVED → QUEUED → RUNNING → REPORTING → COMPLETED`. Other branches:
`NOT_INVESTIGATED` with `not_investigated_reason` `STOPPED` or `CAPPED` (an alert group of an
onboarded service recorded during a kill-switch stop or beyond the hourly cap; never queued),
`HALTED` (kill switch, or kill-switch state unconfirmed) and `FAILED`. Alerts for services that are
not onboarded get no investigation (`intake_disposition=NOT_ONBOARDED`, listed under alerts).
365 days after `COMPLETED`, `HALTED` or `FAILED`, an investigation becomes a `PURGED` tombstone.
Outcomes are `RCA`, `INSUFFICIENT_EVIDENCE`, `PARTIAL_BUDGET` and `FAILED`; separately,
`verification_status` is `VERIFIED`, `UNVERIFIED_KILL_SWITCH`, `UNVERIFIED_DEADLINE` or
`NOT_APPLICABLE` ([data-model.md](../../specs/001-investigate-mvp/data-model.md)).

### 5.5 Memory promotion gate (FR-042, Principle V, R22)

Constitution Principle V requires learned artifacts, including similar-incident examples, to reach
production only through the benchmark gate. Incident memory therefore has a write path and a
separately gated read path:

```text
grade / import ──► IncidentMemoryEntry PENDING (open batch) ──► scheduled MEMORY_PROMOTION run
                                                                   │ baseline: ACTIVE only
                                                                   │ candidate: ACTIVE + batch
                                       no regression or waiver ◄───┴───► regression
                                       batch PROMOTED, entries ACTIVE     batch REJECTED + report
                                       (retrievable in CONTEXT)           (never retrieved)
```

| Aspect | Design |
|---|---|
| Batching | One `OPEN` `memory_promotion_batch` at a time; every new or changed memory entry joins it as `PENDING`. An `ACTIVE` entry is never edited: a change inserts a superseding pending entry, and the old one stays retrievable until the new one is promoted |
| Schedule | Helm CronJob `roottrail-memory-promotion` running the `roottrail-eval` image built from `eval/` (`--suite memory-promotion`), default daily at 02:00 (`roottrail.memory.promotion.schedule`); `concurrencyPolicy: Forbid`; limits and a ServiceAccount without Kubernetes API rights |
| Evaluation | Paired replay of the pilot cases under one `model_routing_version`: baseline with `ACTIVE` entries only, candidate with the batch added; leave-one-out (an entry never scores its own incident); agreed metrics top-1, top-3, citation validity and injection pass rate, unverified cases excluded; tolerance `roottrail.memory.promotion.tolerance` (default 0.0) |
| Decision | No regression → `PROMOTED` (entries `ACTIVE`, `promoted_at`; superseded entries `SUPERSEDED`). Regression → `REJECTED` with a per-metric report. A rejected batch is promoted only through a waiver approved separately by an authenticated member of each configured approver group, tech lead and product lead (`POST /api/v1/admin/memory-batches/{id}/waiver-approvals`). A failed run promotes nothing and carries the entries to the next batch. Every decision writes a `MEMORY_PROMOTION_DECIDED` audit event (metadata only) |
| Read path | `SimilarIncidentRetriever` reads `status=ACTIVE` only (partial HNSW index) |
| Lag | Similar-incident leads lag grades and imports by up to one cycle plus the run time (about a day by default), accepted by the product owner. After the one-time import the operator triggers one run by hand so imported memory is active before shadow mode |
| Retrieval (as built) | `SimilarIncidentRetriever`: the 20 nearest `ACTIVE` entries of the service by cosine (HNSW), then a deterministic re-score (cosine 0.55, alert-name Jaccard 0.25, category agreement 0.10, key labels 0.05, recency 0.05 with a 180-day half-life) to the top 3 leads with their matching features. A lead whose hypothesis the verifier finds contradicted is ranked below every non-contradicted hypothesis and recorded as `CONTRADICTED` |
| Bookkeeping | The worker's `memory-promotion-bookkeeping` task (every 5 min) decides an `EVALUATING` batch from its finished run and fails one whose CronJob died (`evaluation-timeout`); its entries move to the open batch |
| Open (T177a) | The replay is retrieval-only today (§1.6): it measures which leads and category memory offers, not the full investigation |

![Learning loop: grade, memory, promotion gate, similar incidents, benchmark cases and the release gate](diagrams/06-learning-loop.svg)

### 5.6 Posting modes and the assist gate (FR-022, FR-044, FR-045, Principle III)

A new service starts in **shadow** mode: RCAs go to the private shadow channel only. Exposing RCAs
in the service's incident channel (**assist**) is the one graduated grant in this feature, so it is
tied to measured accuracy (constitution Principle III, decided by the product owner on 2026-12-10):

| Aspect | Design |
|---|---|
| Gate | SHADOW → ASSIST needs top-1 accuracy ≥ 0.50 over ≥ 20 graded RCAs of that service delivered in shadow mode (last 90 days; latest verdict; "UNVERIFIED - partial" excluded), computed at request time from stored grades with the KPI definition (`ShadowAccuracySource` port, implemented by `knowledge.kpi`; R24) |
| Human decision | The operator must give a reason; the gate never switches a service by itself |
| Refusal | Gate not met → `409` with the current accuracy, graded count and thresholds; mode unchanged; `POSTING_MODE_CHANGE_REFUSED` audit event |
| Applied switch | `POSTING_MODE_CHANGED` audit event with actor, reason and the gate figures |
| Revocation | ASSIST → SHADOW is always allowed (with a reason, audited), effective for the next delivery |
| Configuration | `roottrail.posting-mode.assist-gate.{min-top1-accuracy,min-graded,lookback-days}`; the startup validator rejects values below 0.50 / 20 outside the `local` and `test` profiles |
| Visibility | `GET /api/v1/services/{key}/assist-gate` and the service settings page show the live figures (also while a waiver is active) |
| Waiver (FR-045, plan P14) | A service that cannot reach the gate may move to assist under a waiver: one member of the tech-lead group and one of the product-lead group (two different people, the memory-promotion waiver groups) each record an authenticated approval with a reason (`POST /api/v1/services/{key}/assist-gate/waiver-approvals`, `ASSIST_GATE_WAIVER_APPROVED`). The second approval activates it for `roottrail.posting-mode.assist-gate.waiver.validity-days` (default 90, 1-365); the operator still switches with a reason (`POSTING_MODE_CHANGED`, `basis=WAIVER`). This is the autonomy-gate waiver that constitution Principle III (v1.3.0) allows |
| Waiver expiry | An expiry task in `roottrail-worker` (every 5 min) marks the waiver `EXPIRED` (`ASSIST_GATE_WAIVER_EXPIRED`) and reverts the service to shadow unless the gate is met then or a renewal waiver approved by both groups is active. A pending waiver that still has one approval after `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days` (default 7) is set to `CANCELLED` by the same task (`ASSIST_GATE_WAIVER_CANCELLED`); a later approval starts a new waiver (ADR-023, R24, plan P19) |

---

## 6. Data architecture

### 6.1 Storage technology

| Aspect | Design |
|---|---|
| Store | **PostgreSQL 16+** with the `vector` extension (**pgvector ≥ 0.7, HNSW**), provisioned in-cluster by the **CloudNativePG operator** in the RootTrail namespace: HA cluster (1 primary + 2 replicas), pgvector-enabled image, scheduled backups with 35-day retention (plan P1, P5). One database, schema `roottrail`. This is the only datastore: config, alerts, investigations, trace, evidence, grades, memory embeddings, benchmark, audit and sessions (server-side session table used by the Authlib BFF) |
| Keys and time | UUIDv7 IDs (time-ordered); all timestamps are `timestamptz` in UTC |
| Migrations | **Alembic**, versioned revisions with explicit SQL for Postgres-specific objects (`vector`, HNSW, partitions, triggers, grants). All revisions live in the `app` package at `backend/packages/app/migrations` (one linear history; no per-package folders). They run **only** in the Helm `post-install,pre-upgrade` hook Job `roottrail-migrate` (`roottrail-worker job migrate`, i.e. `alembic upgrade head`) under the dedicated migration role `roottrail_migrator`; the API and worker never migrate, they only check at start that the database is at `head`, and the runtime role `roottrail_app` has no DDL rights. All roles are CNPG-managed. Testcontainers tests run the same migrations (R9) |
| Partitioning | `trace_step` and `evidence_item` are range-partitioned **weekly** on `created_at`; `audit_event` is partitioned **monthly** on `occurred_at` |
| Append-only guarantee | The application role (`roottrail_app`) has `INSERT, SELECT` only on `trace_step`, `evidence_item`, `grade` and `audit_event`. A `BEFORE UPDATE OR DELETE` trigger raises an exception as a second guard. Only the separate **`roottrail_retention`** role can drop partitions or delete rows |
| Tamper evidence | `trace_step` and `audit_event` carry `prev_hash` and `hash = sha256(prev_hash ‖ canonical_json(row))`. The trace has a gap-free `seq` per investigation. A verification endpoint or job recomputes the chain (`chainVerified` in the trace API) |
| Vector search | `incident_memory_entry.embedding vector(1024)` with a partial HNSW `vector_cosine_ops` index over `status = 'ACTIVE'` rows, so only promoted entries are searchable (FR-042). `embedding_model` is stored per row, and a model change triggers re-embedding |
| Content rule | No column holds unredacted alert, evidence, prompt or import content. Credentials are never stored in the DB (`connection_ref` points to Helm values or Secrets) |

### 6.2 Main entities

| Area | Entity | Purpose | Mutability | Retention |
|---|---|---|---|---|
| Configuration | `Service` | Onboarded service: posting mode, channel refs, budgets, correlation window, confidence threshold, look-back, redaction profile, **owning groups** (FR-040), **hourly investigation cap** (FR-041) | Mutable, optimistic lock, every change audited | Kept |
| | `ServiceDataSource` | Data source per service and kind (`METRICS`, `LOGS`, `KUBERNETES`, `GIT`), `connection_ref`, **`scope` allow-list** checked by `safety.policy` | Mutable | Kept |
| | `AlertRoutingRule` | Label matchers and priority that map alerts to services | Mutable | Kept |
| | `KillSwitch` | `GLOBAL` or `SERVICE:<id>`, active, reason, actor | Mutable, audited | Kept |
| | `AssistGateWaiver` | Dual-approval waiver of the assist gate for one service: status (`PENDING_APPROVAL`, `ACTIVE`, `EXPIRED`, `SUPERSEDED`, `CANCELLED`), approvals (subject, group, reason, time), activation, expiry, gate figures (FR-045, §5.6) | Mutable status, audited | Kept |
| Runtime | `Investigation` | Unit of work per alert group: status, outcome, `verification_status` and `excluded_from_accuracy` (FR-037), lease, budget snapshot (incl. verifier and report reserves) and usage, limitations, `model_routing_version`, `otel_trace_id`, acknowledgement fields | Mutable status | 1 year, then tombstone |
| | `Alert` | Normalised alert: `alert_key`, labels and annotations (redacted), `notification_count` (re-fires update the row), membership, intake disposition (incl. `CAPPED`), `silenced_at`, `acknowledged_at`, `ack_source` | Mutable status | 1 year |
| | `WorkerCall` | Hand-off of a `/mcp` tool call from `roottrail-api` to `roottrail-worker` (Mattermost callbacks do not use it, plan P18): kind, status, caller, service, redacted request and result, deadline (plan P15) | Mutable status | Completed rows 24 h |
| | `CallbackNonce` | Single-use nonce for a user-bound Mattermost callback: investigation, action, Mattermost user, expiry, used time (FR-039) | Insert, then marked used once | Expiry + 1 day |
| Trace and evidence | `TraceStep` | Ordered, hash-chained record of every prompt, response, tool call and result, policy decision, verifier finding, budget and kill-switch event | Append-only | 1 year (weekly partitions) |
| | `EvidenceItem` | `E1`…`En`: exact executed query, time range, status, redacted summary and body (+ SHA-256), source link, redaction counts, injection flag | Append-only | 1 year (weekly partitions) |
| Analysis output | `Hypothesis`, `HypothesisCitation` | Ranked hypotheses with raw and adjusted scores, band, verifier verdict; citations (`SUPPORTS`/`CONTRADICTS`) | Insert-once per RCA version | 1 year |
| | `SimilarIncidentLink` | Memory leads with similarity, matching features, disposition | Insert | 1 year |
| | `RcaReport` | Versioned rendered RCA (Markdown as posted, plus JSON) | Versioned | 1 year |
| | `DeliveryAttempt` | Delivery attempts, status, external post id, next attempt time | Mutable | 1 year |
| Learning | `Grade` | Verdict, actual cause (redacted), usefulness, grader, channel; the latest grade wins | Append-only history | 1 year |
| | `IncidentMemoryEntry` | Graded or imported incident signature, cause, provenance, `source_ref`, embedding; promotion `status` (`PENDING`, `ACTIVE`, `REJECTED`, `SUPERSEDED`), `promotion_batch_id`, `promoted_at`, `supersedes_entry_id`; only `ACTIVE` entries are retrieved (FR-042) | Mutable embedding and status; content never edited once `ACTIVE` | Kept |
| | `MemoryPromotionBatch` | One batch of pending memory entries: status (`OPEN`, `EVALUATING`, `PROMOTED`, `REJECTED`), candidate and baseline `benchmark_run`, regression flag, metric report, waiver, decision time and actor (FR-042, §5.5) | Mutable status | Kept |
| | `ImportRun`, `HistoricalIncident` | Import run report; idempotent imported records | Insert/upsert | Kept |
| | `BenchmarkCase`, `BenchmarkRun`, `BenchmarkResult` | Replay cases (`REPLAYABLE` or `LABEL_ONLY`), runs with metrics, baseline and waiver | Insert | Kept |
| | `KpiSnapshot` | Monthly KPI aggregates per service and overall | Insert | Kept |
| Governance | `AuditEvent` | Who did what, when, to which target. Actions: `SERVICE_CREATED`, `SERVICE_UPDATED`, `POSTING_MODE_CHANGED`, `KILL_SWITCH_ACTIVATED`/`RELEASED`, `GRADE_RECORDED`, `GRADE_CHANGED`, `IMPORT_RUN`, `RETENTION_PURGE`, `EXTERNAL_CALL` and `EXTERNAL_CALL_BLOCKED` (classified `READ`/`WRITE`/`BLOCKED`), `CALLBACK_REJECTED` (bad Mattermost callback), `WEBHOOK_AUTH_REJECTED` (intake token or allow-list failure), `MEMORY_PROMOTION_DECIDED`, `POSTING_MODE_CHANGE_REFUSED`, `ASSIST_GATE_WAIVER_APPROVED`, `ASSIST_GATE_WAIVER_EXPIRED`, `ASSIST_GATE_WAIVER_CANCELLED`, `LOGIN`. **Metadata only** | Append-only, hash-chained | Audit retention, default 7 years (monthly partitions) |

### 6.3 Retention and purge

| Data | Retention | Mechanism |
|---|---|---|
| `trace_step`, `evidence_item` | 365 days (FR-026) | A daily `RetentionJob`, scheduled inside `roottrail-worker` (no separate CronJob) and using a separate small connection pool as `roottrail_retention`, drops weekly partitions whose upper bound is older than 365 days through `safety.trace.TraceRetentionPurger`, the only code allowed to purge trace, evidence and audit tables (import-linter rule 4). Maximum lag is 7 days (SC-011) |
| `hypothesis`, `rca_report`, `grade`, `delivery_attempt`, `alert` | 365 days | Row-wise batched deletes by the same job |
| `investigation` | 365 days, then tombstone | `status=PURGED`; IDs, service, timestamps, outcome category and KPI fields (including `acknowledged_at` and `ack_source`) are kept; content is nulled, so memory entries and KPIs still resolve |
| `audit_event` | `roottrail.retention.audit-days`, default **2557 days (7 years)**; final value set by the security review (FR-035) | Monthly partitions are dropped once they pass the retention period (lag at most one month). Startup validation rejects a value below 365. 1-year purges never touch `audit_event` |
| `kpi_snapshot` | Kept | Computed monthly **and before each purge**, so KPI history survives |
| `incident_memory_entry`, `memory_promotion_batch`, `benchmark_case`, `benchmark_run`, import records | Kept | Derived assets; the spec allows keeping them (see open risk 1 for benchmark fixtures) |
| Database backups (CNPG base backups + WAL archive / PITR window) | **35 days** (plan P5) | Purged content persists in backups for at most 35 days after its purge (FR-026, SC-011). A point-in-time restore re-runs `RetentionJob` before the restored database serves traffic (R16) |

**Audit content rule.** Audit events outlive the data they describe, so they carry metadata only.
For grades: grade id, verdict, usefulness, grader and channel, but never the actual-cause text. For
external calls: connector, operation (method + path template, or k8s verb/kind), target and
classification, but never results. Typed builders in `safety.trace` enforce this, and a test covers
it. The 7-year audit retention therefore does not extend the 1-year retention of trace, evidence or
RCA content.

**Hash-chain continuity.** Before dropping an `audit_event` partition, the job writes a
`RETENTION_PURGE` audit event with the dropped range, the row count and the `hash` of the last
dropped row. That hash becomes the verification anchor for the remaining chain. Every purge is
audited (R16; quickstart V11 validates both the +366 d and the +7 y purges).

### 6.4 Historical-import format (R6)

| Aspect | Design |
|---|---|
| Format | Versioned **JSON Lines** bundle (`.zip` or directory): `manifest.json` (schemaVersion `1.0`, exportedBy, exportedAt, sourceSystems, services), `incidents.jsonl` (one `HistoricalIncident` per line) and optional `attachments/` (postmortems, evidence snapshots) |
| Schema | [`historical-incident-import.v1.schema.json`](../../specs/001-investigate-mvp/contracts/historical-incident-import.v1.schema.json). Required fields: `sourceSystem`, `sourceId`, `service`, `title`, `startedAt`, `resolvedAt`, `rootCause`, `rootCauseCategory` |
| Trigger | Operator only: the bundle is uploaded to `roottrail-api` with `POST /api/v1/admin/imports` (with `dryRun`), stored, and processed asynchronously by `roottrail-worker` (no separate import Job) |
| Processing | Validate → redact every text field and attachment **before** persistence → upsert by (`sourceSystem`, `sourceId`) → create a `PENDING` memory entry (`provenance=IMPORTED`, retrievable only after promotion, §5.5) and embed it → create a `BenchmarkCase` (`REPLAYABLE` if an `evidenceSnapshot` is present, otherwise `LABEL_ONLY`) → write an `ImportRun` report (imported, skipped with reason, redaction counts per type) |
| Properties | Re-runs create no duplicates (FR-033). Records that are malformed, duplicated or for a non-pilot service are skipped and reported |

---

## 7. Interfaces

All public interfaces are versioned and documented (constitution ES-Quality). The full definitions
are in [`specs/001-investigate-mvp/contracts/`](../../specs/001-investigate-mvp/contracts/).

### 7.1 REST API `/api/v1` ([openapi.yaml](../../specs/001-investigate-mvp/contracts/openapi.yaml), OpenAPI 3.1, v1.0.0)

All endpoints are served by the `roottrail-api` process (FastAPI routers in `app.api`), and every
response is already redacted. The OpenAPI file is the contract: CI fails if the schema generated by
FastAPI drifts from `contracts/openapi.yaml`.

| Area | Endpoints | Auth / role |
|---|---|---|
| Intake | `POST /intake/alertmanager`, `POST /intake/grafana` (`?source=` selects the expected token; 202 on record; 401/403 audited; 429 rate limited) | `webhookToken` (bearer per source instance) + source network allow-list (FR-041) |
| Investigations | `GET /investigations` (filters), `GET /investigations/{id}`, `GET …/{id}/trace` (with `chainVerified`), `GET …/{id}/evidence/{label}`, `GET /alerts` (including not-investigated and capped ones), `GET /queue` | SSO; VIEWER/OPERATOR for their services, AUDITOR all |
| Grading and acknowledgement | `GET`/`POST /investigations/{id}/grades`, `POST …/{id}/acknowledge` (idempotent; only an earlier acknowledgement replaces the stored one) | SSO; VIEWER or OPERATOR of the service may grade; AUDITOR may not |
| Delivery | `POST /investigations/{id}/delivery/retry` | SSO, OPERATOR |
| KPIs | `GET /kpis` (per service and overall, chosen period; top-1 accuracy excludes unverified RCAs) | SSO, filtered to the caller's services (AUDITOR all) |
| Services | `GET`/`POST /services`, `GET`/`PUT /services/{key}` (`If-Match` version), `PUT /services/{key}/posting-mode`, `GET /services/{key}/assist-gate` | SSO; writes OPERATOR, audited |
| Assist-gate waiver | `POST /services/{key}/assist-gate/waiver-approvals` (FR-045; 409 for a second approval by the same person or group) | SSO; only members of the configured tech-lead and product-lead groups, audited |
| Safety | `GET /kill-switch`, `PUT /kill-switch/global`, `PUT /services/{key}/kill-switch` | SSO; writes OPERATOR, audited |
| Audit | `GET /audit-events` (external calls classified READ/WRITE/BLOCKED) | SSO, OPERATOR (own services) or AUDITOR (all) |
| Imports | `POST /admin/imports`, `GET /admin/imports/{id}` | SSO, OPERATOR |
| Memory promotion | `GET /admin/memory-batches`, `GET /admin/memory-batches/{id}`, `POST /admin/memory-batches/{id}/waiver-approvals`; `GET /admin/benchmark-runs`, `POST /admin/benchmark-runs/{id}/waiver-approvals` (FR-042, Principle IV) | SSO, OPERATOR and AUDITOR read; approvals only by members of the configured tech-lead and product-lead groups |
| Integrations | `POST /integrations/mattermost/actions`, `POST /integrations/mattermost/dialogs` | `mattermostContext` (HMAC in body; state changes user-bound with a single-use nonce; 401/409 audited) |
| Session | `GET /me`; outside `/api/v1`: `GET /auth/login`, `GET /auth/callback`, `POST /auth/logout` | SSO (login and callback are public) |

Browser authentication uses a backend-for-frontend: Authlib (OIDC Authorization Code + PKCE)
against the organisation IdP through `GET /auth/login` (same-origin `returnTo` only), the
registered redirect URI `GET /auth/callback` and `POST /auth/logout` (plan P17). Sessions are
server-side in a Postgres table; the session cookie `roottrail_session` is HttpOnly, Secure and
SameSite=Lax. State-changing calls need the `X-CSRF-Token` CSRF header (double
submit). UI and API share one origin through the Ingress (R14).

**Per-service access control (FR-040).** Each service lists its owning SSO groups. VIEWER and
OPERATOR see, grade and (OPERATOR) change only services whose owning groups include one of their
groups: list endpoints are filtered, and single-object endpoints of other services return 404.
AUDITOR reads every service and the audit record and has no change rights. Global actions (global
kill switch, service creation, imports) need OPERATOR plus the platform-operator group; waiver
approvals (memory promotion and assist gate) need membership of an approver group.

### 7.2 Alert webhooks

Alertmanager `webhook_config` (payload version "4") and Grafana unified alerting webhooks. Each
alert source instance (declared in Helm values) has its own bearer token, compared in constant time,
a network allow-list (`allowed-cidrs`, checked first, 403) and a rate limit (token bucket, 429).
Failed authentication and non-allow-listed callers write a `WEBHOOK_AUTH_REJECTED` audit event,
de-duplicated per address and reason per minute. Per service, an hourly cap on started
investigations records excess alerts as `CAPPED` (FR-041, R4). Both sources supply a
per-alert `fingerprint` that is used for dedup. Intake normalises alerts into a common record so
PagerDuty, Opsgenie and ServiceNow can be added later without changing investigation behaviour
(FR-002).

### 7.3 Mattermost bot and callbacks ([chat-delivery-spi.md](../../specs/001-investigate-mvp/contracts/chat-delivery-spi.md))

- **Outbound.** A bot account uses a personal access token (K8s Secret `roottrail-mattermost`)
  with REST API v4: create post with attachments and buttons, patch post, thread reply
  (`root_id`), direct message, user lookup, dialog open and ephemeral posts. Delivery, retries
  and reminders run in `roottrail-worker`. The callback endpoints in `roottrail-api` verify the
  request and then make the three follow-up calls themselves (plan P18, closing risk 16): user
  lookup (`GET /api/v4/users/{id}`), dialog open with the short-lived `trigger_id` (`POST
  /api/v4/actions/dialogs/open`) and the ephemeral **Confirm** (`POST /api/v4/posts/ephemeral`).
  The token is therefore mounted in both processes, but the API's `MattermostCallbackClient` runs
  the `ChatWriteGuard` in its `CALLBACK_ONLY` profile, which refuses every other method + path
  before sending (`EXTERNAL_CALL_BLOCKED`), and the API NetworkPolicy allows Mattermost as its
  only egress beyond Postgres, the IdP and OTel. Callbacks do not depend on the worker.
- **Buttons.** Acknowledge, Correct, Partially correct, Wrong, Useful and Not useful, plus a link
  to the investigation. The buttons on the channel post are *openers* that change nothing: grade
  buttons open an interactive dialog that collects the actual cause; Acknowledge, Useful and Not
  useful answer with an ephemeral **Confirm** visible only to the clicking user.
- **Inbound callbacks (anti-replay, FR-039).** Mattermost does not sign interactive-message
  requests. Opener context: `{investigationId, action, exp, sig}`, 30-day expiry. The
  state-changing step (dialog `state` or Confirm button) carries
  `{investigationId, action, mattermostUserId, nonce, exp, sig}` with
  `sig = HMAC-SHA256(key, investigationId|action|mattermostUserId|nonce|exp)` and a 10-minute
  expiry. It is accepted only if the signature and expiry are valid, the request's `user_id`
  equals `mattermostUserId`, the nonce is unused (stored in `callback_nonce`, marked used
  atomically) and the user may grade that service. Otherwise 401 or 409, nothing is recorded, and a
  `CALLBACK_REJECTED` audit event is written.
- **Identity.** The Mattermost `user_id` is resolved to the SSO identity by matching username or
  email (lookup made by `roottrail-api` through the `CALLBACK_ONLY` guard).
- **Prerequisite.** Mattermost's `ServiceSettings.AllowedUntrustedInternalConnections` must include
  the RootTrail host.

### 7.4 Read-only MCP endpoint ([mcp-tools.md](../../specs/001-investigate-mvp/contracts/mcp-tools.md))

MCP server (official MCP Python SDK) over streamable HTTP, mounted in the `roottrail-api` FastAPI
app at `/mcp` and exposed **only through an internal Ingress** (no internet exposure). The API only
authenticates and authorises the request, validates the arguments against the tool's input schema
and enqueues an MCP tool-call job (`worker_call`, `NOTIFY`); `roottrail-worker` executes it through
the policy → tracing → redacting → connector path and the API awaits the result (default timeout
60 s, then `TIMEOUT` and the job is cancelled). The API holds no connector credentials and no
Kubernetes ServiceAccount (plan P15, ADR-024). Tool calls are not investigations. Each request needs an OIDC access token (bearer, validated against the org
IdP's JWKS) carrying the operator role, and per-service access applies to the token's groups
(plan P3, R14). It publishes 7
read-only tools: `metrics.range_query`, `metrics.instant_query`, `logs.search`, `k8s.events`,
`k8s.workload_state`, `k8s.rollout_history` and `git.recent_changes`. **There are no write tools.**

- The tools are generated from the same `ToolDefinition`s that the internal executor validates
  `QueryPlan` intents against.
- MCP calls pass through the same policy, redaction, trace and budget path as internal calls, in
  the same process (`roottrail-worker`).
  Callers must supply an `investigationId` they are authorised for, or a `serviceKey` with an ad-hoc
  budget (default 20 tool calls / 10 min).
- The internal pipeline calls the same definitions in-process (deviation #1).
- Breaking input changes add a `.v2` suffix, and `v1` is kept for one release.

### 7.5 Connector SPI v1 ([connector-spi.md](../../specs/001-investigate-mvp/contracts/connector-spi.md))

`Connector` protocol: `type()`, `capabilities()`, `async execute(ConnectorQuery, ExecutionContext)`,
`async health_check(ConnectionRef)`. Queries are a closed union of typed Pydantic models (metrics range/instant, logs search, k8s events, workload
state, rollout history, git recent changes). Results carry the **exact executed query** and a
reproducible `sourceLink`. Exceptions are typed: `SourceUnavailable`, `SourceTimeout`,
`SourceRejected`, `QueryInvalid`, `ScopeViolation` and `ReadOnlyViolation`.

**Contract tests.** Guarantees C1-C9 are covered by `ConnectorContractSuite` (pytest base class):
success, empty, error, timeout/cancel, pagination, scope, read-only guard, size caps, and no secrets
in errors. Each implementation is tested against respx and pytest-httpserver stubs (Prometheus),
testcontainers-python Elasticsearch **and** OpenSearch, a k3s Testcontainer plus HTTP stubs
(Kubernetes), and a temporary local Git repo.

**Read-only allow-lists (C7):**

| Connector | Allowed operations |
|---|---|
| Prometheus | Query, range query, series and label endpoints |
| Elasticsearch / OpenSearch | `_search` and `_cat/indices` |
| Kubernetes | `get`/`list` on listed kinds; never `secrets`, `watch`, `exec`, writes or log streaming |
| Git | `fetch` into the mirror, plus local `log`, `show`, `diff`, `rev-parse` and `cat-file` through a fixed-argv wrapper (no shell, system config ignored, protocol allow-list) |
| `alertsource` | `GET` silences only |

### 7.6 Chat Delivery SPI v1

The `ChatDelivery` protocol (`platform()`, `post()`, `update()`, `reply()`, `send_direct()`) takes a channel-agnostic
`RcaMessage`. `DeliveryException` is either `Retryable` (5xx, timeout, 429; backoff 5 s → 5 min, 12
attempts) or `Permanent` (403 or 404; fails immediately and the status is visible).

Inbound actions are normalised into platform-agnostic commands:

- `GradeCommand` goes through the `GradeRecorder` port to `knowledge.grading`.
- `AcknowledgeCommand` goes to `investigation.ack`.

Slack and Teams can be added as further implementations without changing the core (FR-020).

### 7.7 Other contracts

- [agent-structured-outputs.md](../../specs/001-investigate-mvp/contracts/agent-structured-outputs.md):
  the `QueryPlan`, `HypothesisSet` and `VerifierFinding` JSON schemas and the prompt envelope.
- The import schema v1 (§6.4).

---

## 8. Deployment and operations

![Deployment](diagrams/02-deployment.svg)

*Figure 4. Kubernetes deployment topology: roottrail-api and roottrail-worker Deployments; Jobs:
Alembic migration, content-audit CronJob, eval. Also shown: the UI, the CloudNativePG database, the platform team's shared
vLLM service (outside the RootTrail chart) and network boundaries.*

### 8.1 Kubernetes topology (Helm chart `deploy/charts/roottrail`)

| Workload / object | Purpose |
|---|---|
| `roottrail-api` Deployment | `roottrail-api`: FastAPI on Uvicorn serving `/api/v1`, the OIDC BFF endpoints (`/auth/*`), Mattermost callbacks, import uploads and `/mcp`. Intake records, deduplicates and correlates alerts and enqueues investigations in one transaction, but the API **never runs investigations or tool calls**: `/mcp` requests are authenticated, validated and enqueued as tool-call jobs for the worker, while the three Mattermost callback follow-ups (user lookup, dialog open, ephemeral Confirm) are made by the API itself through the `CALLBACK_ONLY` guard (plan P18). It mounts no connector or vLLM Secret (the Mattermost bot token only for those three calls) and runs as ServiceAccount `roottrail-api` with no RBAC and no token. Stateless; multiple replicas are supported (sessions in Postgres, kill switch via `LISTEN` on every replica) |
| `roottrail-worker` Deployment | `roottrail-worker`: the asyncio worker. It runs everything from the Postgres queue onward (leases, global concurrency cap; plan, gather, hypothesise, verify, report, deliver), plus grade reminders, Alertmanager silences polling, KPI snapshots, import processing, memory-promotion bookkeeping, assist-waiver expiry and cancellation, `/mcp` tool calls from the `worker_call` queue (own slots, default 4 per replica, outside the investigation cap) and the daily retention purge (on a separate `roottrail_retention` connection pool used only by `safety.trace.TraceRetentionPurger`; no CronJob). Multiple replicas are supported: the queue uses `SKIP LOCKED` leases and every replica `LISTEN`s for the kill switch |
| `ui` Deployment (nginx) | Serves the SPA. The public Ingress (`ingress-public.yaml`) routes `/` to the UI and `/auth` plus the browser API prefixes, listed one by one (`roottrail.publicApiPaths`: `/api/v1/me`, `/api/v1/investigations`, ...), to `roottrail-api` on one origin. It never routes the machine-to-machine paths below; a new browser API prefix must be added to that list |
| Internal Ingress | `ingress-internal.yaml`, on an internal ingress class: routes only the machine-to-machine paths to `roottrail-api`: the alert intake webhooks `/api/v1/intake`, the Mattermost callbacks `/api/v1/integrations/mattermost` and `/mcp` (plan P3, security review H1(e)). The chart fails if its host and class equal the public Ingress; its controller pods are allowed by `networkPolicy.internalIngressController.from` |
| CNPG `Cluster` `roottrail-db` + `ScheduledBackup` | PostgreSQL + pgvector managed by the CloudNativePG operator (a cluster prerequisite): HA (1 primary + 2 replicas), managed roles `roottrail_migrator`, `roottrail_app`, `roottrail_retention`, `roottrail_gate` (release-gate scratch databases) and `roottrail_auditor` (read-only, content audit); the bootstrap SQL pre-creates the `vector` extension; backups retained 35 days (plan P1, P5, P16) |
| Migration Job `roottrail-migrate` | Helm `post-install,pre-upgrade` hook running `roottrail-worker job migrate` (`alembic upgrade head`) from the app image under the `roottrail_migrator` role; the only place migrations run (R9). `post-install` rather than `pre-install` because the CNPG cluster and role Secrets are created by the same release; upgrades migrate `pre-upgrade`, before new pods roll. A first install must not use `helm install --wait` (API and worker stay unready until the post-install Job has migrated): install, then wait for the Job and the rollouts (plan P4, ADR-010) |
| Content-audit CronJob `roottrail-content-audit` | Monthly by default (`roottrail.content-audit.schedule`; also run by hand before shadow mode for the import), backend image running `roottrail-worker job content-audit` as `roottrail_auditor` (`SELECT` only on the content tables): samples stored content, scans it for secrets and PII and writes a metadata-only report to its log, never to the database; a finding exits non-zero (SC-007, SC-012, plan P16, R26) |
| Eval / release-gate Job and memory-promotion CronJob | The separate `roottrail-eval` image built from `eval/`: the pilot suite and release gate on demand, and `roottrail-memory-promotion` (default daily) that evaluates and promotes or rejects the pending memory batch (FR-042, §5.5); they write benchmark rows as `roottrail_app`, and the release gate uses `roottrail_gate` only for its scratch databases |
| Job hardening | The only Jobs are the migration Job, the content-audit CronJob and the eval Jobs (there is no retention CronJob and no import Job). They set CPU/memory requests and limits, a non-root read-only-root-filesystem securityContext and `activeDeadlineSeconds`, and each has its own ServiceAccount with no Kubernetes API rights (`automountServiceAccountToken: false`) and only the Secrets it needs |
| NetworkPolicies | Egress restricted to in-boundary targets; the internet is blocked (validated by quickstart V12). `roottrail-api`: Postgres, the IdP, the OTel Collector and Mattermost (the three callback follow-ups only, plan P18). `roottrail-worker`: Postgres, vLLM, the evidence sources, the silences APIs, Mattermost and the OTel Collector. Migration Job and content-audit CronJob: Postgres only. Eval Jobs: Postgres and vLLM |
| RBAC | Read-only ServiceAccount (`roottrail-reader`, only `get`/`list`), used only by `roottrail-worker` (investigations and `/mcp` tool calls); `roottrail-api`, `ui` and every Job have their own ServiceAccount with no Kubernetes API rights and no mounted token |
| Secret references | Credentials are referenced, never stored in the DB |
| ServiceMonitor | Prometheus scraping of RootTrail's own metrics (OTel Prometheus exporter) on `roottrail-api` and `roottrail-worker` |
| Probes and limits | Health probes and resource limits for every workload (constitution ES-Stack) |

**Images.** The app image (built from the `roottrail-app` package; used by both Deployments and the
migration Job) is a multi-stage build on `python:3.13-slim` (or a distroless/Chainguard Python 3.13
base if feasible). The virtual environment is built with
`uv sync --frozen --no-dev --no-editable --package roottrail-app`, so `eval/` and the `testing`
sub-packages are absent (an image test checks this). It runs as a non-root UID with a read-only root
filesystem and needs no shell. The `roottrail-eval` image is built the same way from `eval/`.

| Workload | Replicas (proposed default) | Probes | Notes |
|---|---|---|---|
| `roottrail-api` | 2 | liveness: process up; readiness: DB reachable, schema at Alembic `head`, kill-switch state confirmed | Stateless; scale on request load |
| `roottrail-worker` | 2 | liveness: event loop responsive and lease heartbeats current; readiness: DB reachable, schema at `head`, kill-switch state confirmed (vLLM and Mattermost reported as details) | Concurrency is the global cap (default 10) across replicas, not per replica |
| `ui` | 2 | HTTP `/` | Static files |
| Migration Job, content-audit CronJob, eval Job, memory-promotion CronJob | 1 | — (`activeDeadlineSeconds`) | See Job hardening |

Replica counts and resource requests are proposals for `values-pilot.yaml`, to be tuned in shadow
mode. Values files: `values-local.yaml` and `values-pilot.yaml`. The in-cluster pilot benchmark suite
runs as a scheduled or manual Job (R17). The chart ships **no vLLM and no GPU workloads** (plan P2).

### 8.2 Model serving (platform-owned vLLM) and model roles

Inference uses self-hosted open-weight models on vLLM, which the **platform team owns and runs as a
shared in-boundary inference service** (plan P2). RootTrail is a client: each model profile points at
the platform service with a RootTrail API key and an agreed per-role quota; GPU sizing and serving
capacity are a platform-team dependency (§13 risk 5). Callers name a **role**, never a model. Roles
map to profiles in configuration (R7); the host names below are placeholders for the platform
service names:

| Role | Default profile | Used by |
|---|---|---|
| `planner` | `small-fast` (`vllm-small`) | PLAN, REFINE |
| `analyst` | `large-reasoner` (`vllm-large`) | HYPOTHESIZE |
| `verifier` | `large-reasoner` (`vllm-large`); a different model family per service is optional | VERIFY |
| `summarizer` | `small-fast` | REPORT summary (optional) |
| `embedding` | `embedder` (`vllm-embed`, 1024 dimensions) | Memory and import |

- **Model choice.** The concrete models are chosen on the benchmark during the foundation phase;
  this is not a code decision.
- **Versioning.** Routing config is versioned with the release and hashed into
  `model_routing_version`, so benchmark runs pin it.
- **Gateway duties.** The gateway applies the budget, kill-switch check, redaction assertion, trace
  recording and an OTel observation to every call.
- **Portability.** Any OpenAI-compatible self-hosted server (TGI, SGLang, llama.cpp server) works
  without code changes.

### 8.3 Configuration and secrets

| Kind | Where |
|---|---|
| Deployment config: model profiles and routes, connections, alert sources (token Secret, `allowed-cidrs`, rate limit), retention (`roottrail.retention.audit-days`), kill-switch `max-staleness` (`roottrail.kill-switch.max-staleness`), unverified confidence cap (`roottrail.verification.unverified-confidence-cap`), verifier reserve (`roottrail.budget.verifier-reserve.seconds` / `roottrail.budget.verifier-reserve.tokens`, default 90 s / 12,000), memory promotion (`roottrail.memory.promotion.schedule` / `.tolerance`), allowed model CIDRs, IdP group → role mapping, platform-operator group | Helm values, versioned with the release |
| Per-service config: data sources and scope, budgets, windows, thresholds, posting mode, channels, routing rules, owning groups, hourly investigation cap | Postgres via the REST API (OPERATOR), optimistic locking, every change audited (before/after) |
| Prompts and output schemas | Versioned files in the repo, hashed into the trace and `model_routing_version` |
| Secrets (K8s Secrets) | Mattermost bot token (`roottrail-mattermost`), Mattermost callback HMAC key, redaction pseudonymisation HMAC key (rotated, never stored with data), per-source webhook bearer tokens, read-only connector credentials (via `connection_ref`), OIDC client credentials, platform vLLM API keys, CNPG-generated role credentials. Per workload: `roottrail-api` mounts only the app DB role, OIDC client, webhook tokens, callback HMAC key, redaction HMAC key and the Mattermost bot token (used only by `MattermostCallbackClient` for the three callback follow-ups, plan P18); `roottrail-worker` mounts the app and retention DB roles, connector credentials, the Mattermost bot token, the vLLM API keys and the redaction HMAC key; the migration role only in the migration Job; the auditor role only in the content-audit CronJob; the gate role only in the release-gate Job (plan P15, P16, P18) |

### 8.4 Observability of RootTrail itself

- **Traces and metrics.** The OpenTelemetry Python SDK, with FastAPI, SQLAlchemy and httpx
  instrumentation, exports OTLP to an in-cluster OTel Collector; metrics are also exposed for
  Prometheus through the OTel Prometheus exporter. There is one root span per investigation and
  child spans per phase, model call (`gen_ai.*` attributes) and connector call. Span attributes carry IDs, model, token counts and
  durations only, never prompt or evidence content. `investigation.otel_trace_id` links each span
  tree to the immutable trace (R10). OTel is the operational view; Postgres is the system of record.
- **Logs.** Structured JSON logs (structlog) pass through a redaction processor, so no secrets
  or unredacted payloads reach the logs.
- **Health.** Health endpoints on `roottrail-api` report `db`, `schema` and `killSwitch`; on
  `roottrail-worker` also `vllm` and `mattermost` (only the worker reaches them). Connector `health_check()` results appear in the worker's health details.
- **Live status in the UI.** Queue depth and order (`GET /queue`), delivery status per
  investigation, and live budget usage.

### 8.5 Local development stack and prerequisites

| Prerequisite | Version | Notes |
|---|---|---|
| **uv** and Python | uv current / Python 3.13 | `uv python install 3.13`, then `uv sync` at the repo root; `uv.lock` pins every dependency |
| **Docker** (Docker Desktop + WSL 2 on Windows, or Docker Engine/Podman) | Docker Desktop 29.10.1 (installed on the dev machine) | testcontainers-python (PostgreSQL+pgvector, Elasticsearch, OpenSearch, k3s; Mattermost only for the optional smoke test, since Mattermost tests use respx/pytest-httpserver stubs) and the local stack depend on it |
| Node.js / pnpm | 22 LTS+ / 10.x | `ui/` |
| kubectl, Helm 3, kind or k3d | current | Helm smoke test and the local "pilot" cluster |
| OpenAI-compatible model endpoint | — | The platform team's shared vLLM service for real runs; vLLM CPU or a llama.cpp server is enough on a laptop (accuracy not representative) |

`deploy/local/compose.yaml` (started with `pwsh deploy/local/scripts/up.ps1`) runs today:
PostgreSQL 16 + pgvector 0.8.0 (roles `roottrail_migrator`, `roottrail_app`, `roottrail_retention`),
the podinfo demo workload with a load generator, Prometheus (with demo alert rules), Alertmanager
(webhook to RootTrail on the host at `host.docker.internal:8080`), Elasticsearch 8.17.0 (not
OpenSearch) fed by fluent-bit, Grafana and Mattermost 10.5.1 (with bot bootstrap). A Keycloak dev
IdP, an OTel Collector and an optional vLLM CPU `model` profile are planned but not in the stack
yet (**T014a**, open): until then, quickstart runs create signed-in users such as the waiver approvers as
server-side sessions, and the local Mattermost matches callbacks to sessions by username/email
(`ALLOW_USERNAME_EMAIL_FALLBACK`, local only). `deploy/local/scripts/trigger-fault.ps1` injects faults (errors, latency, target down) for the
validation scenarios. RootTrail itself runs on the host (`uv run roottrail-api`,
`uv run roottrail-worker`, port 8080); locally, migrations run with `uv run alembic upgrade head` as
`roottrail_migrator` before the processes start (they never migrate themselves).

**CI gates.**

- Backend: `uv run ruff check`, `uv run ruff format --check`, `uv run pyright` (strict),
  `uv run lint-imports` (import-linter contracts) and `uv run pytest` (unit, Hypothesis property,
  contract, testcontainers-python integration and safety tests), plus the OpenAPI drift check.
- `ui`: lint, typecheck, Vitest and Playwright.
- `eval`: the synthetic suite (`uv run --package roottrail-eval roottrail-eval run --suite synthetic`).
- Chart: `helm lint` and `kubeconform`.

## 9. Security and trust boundaries

> **Source keys used in sections 9 to 11.** FR/SC: spec requirements and success criteria. R1 to R26: research decisions. DM: data model. C1 to C9: connector SPI guarantees. ASO, MCP, CD-SPI, API: the agent-output, MCP, chat-delivery and OpenAPI contracts. QS Vn: quickstart validation scenario n. **PO-D(a) to PO-D(k)**: product-owner decisions of 2026-12-09 (CloudNativePG, shared vLLM platform, internal /mcp, in-memory budget ledger, fail-closed kill switch, anti-replay callbacks, per-service access with an auditor role, webhook hardening, labelled unverified partial RCAs, ServiceNow as feature 002, 35-day backups), now recorded in the spec clarifications and plan decisions P1 to P6. Later product-owner decisions are cited by plan decision number (P11 to P19).

![Trust boundaries](diagrams/05-trust-boundaries.svg)

*Figure 9-1. RootTrail trust zones and data flows. Numbered flows show every crossing between the
RootTrail namespace and other zones: alert intake, read-only evidence queries, redacted model calls,
chat delivery and callbacks, user access through SSO, acknowledgement polling, MCP access, the
historical import and the egress that is blocked.*

The flows in the diagram fall into six groups. Each group is listed below with how it is authenticated.

| Flow group | Direction | Payload | Authentication / control | Source |
|---|---|---|---|---|
| Alert intake (Alertmanager, Grafana → RootTrail) | inbound | alert webhook JSON (untrusted text in labels/annotations) | per-source bearer token, compared in constant time; source network allow-list; per-source rate limit; failed authentication rejected and audited | FR-001, R14, API `webhookToken`, PO-D(h) |
| Evidence gathering (RootTrail → Prometheus, Elasticsearch/OpenSearch, Kubernetes API, Git hosting) | outbound, read-only | queries out; telemetry, events, commits back (untrusted) | read-only credentials per connection; wire-level allow-list guard; scope check before any network call | FR-005/006, R15, C6, C7 |
| Acknowledgement polling (RootTrail → Alertmanager / Grafana silences API) | outbound, read-only | `GET /api/v2/silences` | same read-only guard; audited as `EXTERNAL_CALL` | FR-036, R20, C-SPI allow-list |
| Model inference (RootTrail → shared vLLM inference platform, chat and embedding endpoints) | outbound, in-boundary | redacted, delimited prompts out; structured JSON back (untrusted) | base URL validated against allowed in-cluster/private CIDRs; egress NetworkPolicy; per-role model profiles and platform quotas | FR-019, R7, PO-D(b) |
| Chat (RootTrail ↔ Mattermost) | outbound posts (worker, F8); inbound button/dialog callbacks and their three follow-up calls from `roottrail-api` (F9) | redacted RCA; callback with signed `context`; user lookup, dialog open, ephemeral Confirm | bot personal access token (outbound; in the API only behind the `CALLBACK_ONLY` method + path allow-list and a NetworkPolicy rule, plan P18); HMAC-SHA256 signed context with 30-day expiry (inbound) | FR-020, FR-039, R13, CD-SPI |
| Human and machine access (browser, MCP clients, import operator → RootTrail) | inbound | UI/API calls, MCP tool calls, import bundles | OIDC SSO session; roles viewer / operator scoped per service from OIDC group claims, plus auditor (reads all); CSRF token; `/mcp` only via the internal Ingress with an OIDC access token carrying the operator role; import OPERATOR-only | FR-027, R14, R18, R6, PO-D(c) |
| Telemetry about RootTrail (→ in-cluster OTel Collector) | outbound, in-cluster | span IDs, model names, token counts, durations; never content | redaction rule on spans | R10, Const VI |
| Internet egress | blocked | none | egress NetworkPolicy; QS V12 proves `curl https://example.com` fails | Plan constraints, QS V12 |

### 9.1 Data classification

The sources do not define a corporate classification scheme. The sensitivity column uses a
provisional three-level scale (**Restricted** = may contain secrets/PII or source code before
redaction; **Confidential** = redacted operational content about our systems; **Internal** =
metadata and aggregates). Mapping this scale to the organisation's scheme is **OI-S1**.

| Data type | Origin | Sensitivity (raw → as stored) | Where stored in RootTrail | Redaction | Encryption | Retention |
|---|---|---|---|---|---|---|
| Alerts (labels, annotations, links) | Alertmanager / Grafana webhooks | Restricted → Confidential | Postgres `alert` | at intake (annotations are untrusted data) | at rest / in transit: **OI-S2** | 1 year (DM `Alert`) |
| Metrics series | Prometheus | Confidential → Confidential | Postgres `evidence_item` (redacted, size-capped body + SHA-256) | `RedactingConnector` | OI-S2 | 1 year (weekly partitions, R16) |
| Log lines | Elasticsearch / OpenSearch | Restricted → Confidential | `evidence_item`, summarised in `trace_step` | structural key rules, secret and PII detectors, pseudonymisation (R3) | OI-S2 | 1 year |
| Kubernetes state and events | Kubernetes API (read-only ServiceAccount) | Restricted → Confidential | `evidence_item` | `env` values masked except an allow-list; `Secret` objects never fetched (R3, C7) | OI-S2 | 1 year |
| Commit and deploy data | Git (read-only bare mirror via the git CLI wrapper), K8s rollout history | Restricted (source code) → Confidential | `evidence_item` (log and diff-stat only); **local bare Git mirror cache** (unredacted repository content) | results redacted; commit authors pseudonymised in tool output (MCP) | OI-S2 | evidence 1 year; mirror cache retention and volume type unspecified, **OI-S3** |
| Prompts and model outputs | RootTrail ↔ vLLM | Confidential | `trace_step` (redacted, hash-chained) | redaction precedes prompt construction; gateway asserts redaction (R7) | OI-S2 | 1 year (weekly partitions) |
| RCAs (report, hypotheses, citations) | RootTrail | Confidential | `rca_report`, `hypothesis`, `hypothesis_citation`; **copy in Mattermost posts** | built only from redacted, cited data (R1, R2) | OI-S2 | 1 year in RootTrail; Mattermost copy follows Mattermost retention, **OI-S4** |
| Grades, actual root cause and attached postmortems | Resolvers (Mattermost dialog, web UI) | Restricted → Confidential | `grade` (append-only history; `postmortem_url`, `postmortem_text`) and the derived memory entry | actual-cause and postmortem text and the link's query string redacted before storage; the link is never fetched (FR-043) | OI-S2 | 1 year; derived memory entry kept |
| Incident memory (+ embeddings) | graded investigations, import | Confidential | `incident_memory_entry` (`vector(1024)`) | redacted before embedding | OI-S2 | kept (not purged; may outlive source data, FR-026) |
| Imported postmortems and historical incidents | operator-uploaded bundle (zip) | Restricted → Confidential | `historical_incident`, `import_run`, `benchmark_case` | every text field and attachment redacted before persistence (R6) | OI-S2 | kept; handling of the raw uploaded bundle during validation is unspecified, **OI-S5** |
| Benchmark cases and runs | import, graded investigations, synthetic | Confidential | `benchmark_case`, `benchmark_run/result` (Postgres); synthetic cases in Git | redacted | OI-S2 | kept; confirmation pending with the security and risk partner (Plan open risk 1) |
| Audit events | RootTrail | Internal (metadata only) | `audit_event` (append-only, hash-chained, monthly partitions) | typed builders; no trace, evidence, RCA or actual-cause content (FR-035) | OI-S2 | configurable, default 7 years (2557 days); final value set by security review |
| KPI snapshots | RootTrail | Internal | `kpi_snapshot` | aggregates only | OI-S2 | kept |
| Sessions | OIDC login | Confidential (session tokens) | server-side session table in Postgres (Authlib BFF) | n/a | OI-S2 | session lifetime unspecified, **OI-S6** |
| Credentials and keys | platform team | Restricted | Kubernetes Secrets (connector credentials, webhook tokens, bot token, callback HMAC key, redaction HMAC key); never in DB (`connection_ref` only) | n/a | Secret encryption at rest: OI-S2 | rotation: only the redaction HMAC key is stated as rotated (R3), **OI-S7** |
| Application logs and OTel spans | RootTrail | Internal | log pipeline / OTel backend (outside RootTrail) | redaction filter on JSON logs; spans carry IDs and counts only (R10, ES-Quality) | per platform | per platform |

Notes:

- **Raw data stays at the source.** RCA evidence links point back to Grafana, Kibana / OpenSearch
  Dashboards and the Git UI, so authorised users see raw data under the source system's own access
  control (R3, spec edge case). RootTrail never holds an unredacted copy in Postgres (DM preamble).
- **Backups.** Postgres runs under the CloudNativePG operator, and its backups go to in-boundary object
  storage (PO-D(a)). Every Postgres-resident data type above therefore also exists in backups.
  **Backup retention is 35 days** (base backups plus the WAL/PITR window), so purged content can persist
  in backups for at most 35 days after the 1-year purge. The product owner accepted this (PO-D(k)).
  The same 35-day tail applies to audit events after their audit-retention purge.
- **Encryption is not specified in any source.** The Ingress is HTTPS (`https://roottrail.internal`,
  Secure session cookie, R14), but in-cluster links (example vLLM base URL is `http://`, R7), Postgres
  connections, volume encryption and encryption of the CloudNativePG object-storage backups are not
  addressed. **OI-S2** proposes: TLS for
  Postgres and model endpoints (or mesh mTLS), encrypted Postgres volumes and backups, and
  Kubernetes Secret encryption at rest, confirmed against platform standards at the week-1 review.

### 9.2 Trust zones and boundaries

| Zone | Contents | Trust level | What crosses its boundary |
|---|---|---|---|
| Z1 Internet | anything outside the enterprise boundary | untrusted; **no runtime dependency** (Const I) | nothing: egress NetworkPolicy blocks it; model URLs outside allowed CIDRs fail at startup |
| Z2 Enterprise users and identity | browsers, organisation IdP (OIDC) | authenticated humans | OIDC code + PKCE login; session cookie; CSRF token (R14) |
| Z3 RootTrail application namespace | `roottrail-api` (REST API, intake, callbacks and their three Mattermost follow-up calls, MCP endpoint: authenticates, validates, enqueues; no connector or vLLM credentials), `roottrail-worker` (investigations, MCP tool execution, Mattermost delivery, scheduled retention, import processing), `ui` (nginx), Alembic migration Job, content-audit CronJob (read-only), eval Job, memory-promotion CronJob | trusted compute; the only zone that holds credentials and applies policy; within it, connector and model credentials are held only by `roottrail-worker` (plan P15); the Mattermost bot token is also in `roottrail-api`, restricted to three calls (plan P18) | everything below goes through the `safety` module decorators |
| Z4 RootTrail data | PostgreSQL + pgvector in-cluster under the CloudNativePG operator (HA: 1 primary + 2 replicas); backups to in-boundary object storage (PO-D(a)) | trusted store; separated DB roles: `roottrail_migrator` (Alembic migrations, DDL, used only by the Helm post-install/pre-upgrade Job); app runtime role (no DDL; INSERT/SELECT only on append-only tables); `roottrail_retention` (drops partitions); `roottrail_gate` (release-gate scratch databases only); `roottrail_auditor` (`SELECT` only on content tables, content-audit CronJob) | only from Z3; backup stream to object storage |
| Z5 Model serving | shared in-boundary vLLM inference platform run by the platform team (chat and embedding endpoints); RootTrail is one client with per-role model profiles and quotas (PO-D(b)) | in-boundary but operated by another team; **outputs untrusted**: a model may be manipulated by content | redacted, delimited prompts in; JSON that is schema-validated before use. Prompts are processed on infrastructure RootTrail doesn't operate (OI-S8) |
| Z6 Observed systems | Prometheus, Elasticsearch/OpenSearch, Kubernetes API servers, Git hosting, Alertmanager silences API | in-boundary, but **content untrusted** (logs, events, commit messages may carry injected text, secrets, PII) | allow-listed read operations only; results pass redaction and the data channel |
| Z7 Alert sources | Alertmanager, Grafana alerting | authenticated senders, **payload untrusted** | bearer-token webhooks into Z3, only from allow-listed source networks, rate-limited per source (PO-D(h)) |
| Z8 Collaboration | self-hosted Mattermost | in-boundary; callbacks **unauthenticated by Mattermost itself** | bot-token posts out; HMAC-signed callbacks in (Mattermost must allow `AllowedUntrustedInternalConnections` to RootTrail) |
| Z9 Other in-boundary agents | MCP clients | callers holding an OIDC access token with the operator role | `/mcp` only via the internal Ingress (PO-D(c)); read-only tools validated in `roottrail-api` and executed in `roottrail-worker` through the same policy/redaction/budget path (plan P15) |

Two **logical boundaries** cut across the zones and carry most of the design's weight:

1. **Instruction vs. data.** Only versioned, hashed prompt templates enter the `system` message. All
   content from Z5-Z8 and from memory is data in the `user` message, wrapped in nonce-delimited
   envelopes (R2, ASO).
2. **Plan vs. execution.** Models emit plans (JSON). Only the deterministic executor calls tools,
   after the policy package validates every intent. No model can call a tool (R1, R2).

### 9.3 Threat model summary (STRIDE)

STRIDE key: **S** spoofing, **T** tampering, **R** repudiation, **I** information disclosure,
**D** denial of service, **E** elevation of privilege. Residual risk is a qualitative proposal for
the security review to confirm.

| # | Threat | STRIDE | Primary controls | Residual risk |
|---|---|---|---|---|
| T1 | **Prompt injection** via logs, K8s events, alert annotations, commit messages, imported tickets/postmortems, postmortem text attached when grading (FR-043) or memory text, aiming to trigger actions, query other services or distort the RCA | T, E | No write capability exists; models never call tools; planner intents validated against schema, tool allow-list, service scope, look-back caps and budget; injected text never enters the system message; nonce delimiters with escaping of `<<<`; HYPOTHESIZE/REPORT roles have no tools; heuristic `injection_suspected` flag (observe, not block); injection corpus in safety tests and benchmark (`injectionPassRate`, 100% expected) (R1, R2, QS V2) | **Medium.** Actions and out-of-scope reads are structurally prevented. A manipulated model can still choose *in-scope* queries badly or write a misleading hypothesis. That hypothesis must still cite evidence and face the verifier, and resolvers see the injection flag. R2 names a second-model quarantine pass as the fallback if the corpus shows plan manipulation within scope |
| T2 | **Data exfiltration** to models or outside the boundary | I | Self-hosted models only (FR-019, Const I); model base URLs checked against allowed CIDRs; egress NetworkPolicy (QS V12); redaction before any model call or persistence; OTel spans and logs content-free | **Low** for internet exfiltration. **Medium** inside the boundary: redacted content reaches Mattermost (outside RootTrail's retention control, OI-S4), and the unredacted Git mirror sits on a RootTrail volume (OI-S3). vLLM request logging must be checked so prompts are not persisted outside the trace (**OI-S8**) |
| T3 | **Privilege escalation through connectors** (agent or attacker uses RootTrail credentials to write or read beyond the service's scope) | E | Read-only credentials (K8s ServiceAccount with get/list only, never `secrets`; read-only Git deploy key; read-only telemetry tokens); wire-level allow-list per connector, with denials recorded as `EXTERNAL_CALL_BLOCKED` (C7); scope check before network (C6); decorator order Policy → Tracing → Redaction → implementation enforced by import-linter contracts (R21) | **Low.** Two independent layers (credential and wire guard). The remaining risk is credential over-provisioning by the platform team, which RBAC review catches (9.6) |
| T4 | **Forged Mattermost callback** (fake grade, acknowledgement or usefulness rating) | S, T, R | **Anti-replay callbacks** (PO-D(f)): HMAC-SHA256 signature binds investigation, action, acting user id, a nonce and the expiry, with the key in a K8s Secret; nonces are single-use; invalid, expired, replayed or user-mismatched callbacks → 401 plus a `CALLBACK_REJECTED` audit event; the acting user must also pass per-service authorisation (PO-D(g)) | **Low.** Capture-and-replay and grading under another identity are blocked. What remains is trust in Mattermost's own authentication of the user who presses the button, and the username/email ↔ SSO mapping (Plan risk 6) |
| T5 | **Forged or replayed alert webhook** (fake alerts to trigger investigations, or floods) | S, D | **Webhook hardening** (PO-D(h)): per-source bearer token with constant-time compare; source network allow-list; per-source rate limit; failed authentication audited; invalid payloads rejected; per-service hourly investigation cap with a visible "capped" status; dedup by `alert_key`; unrouted alerts recorded but not investigated | **Low-medium.** The token is still a static shared secret per source, so its rotation is an operational duty (OI-S7). An attacker inside an allow-listed network who holds the token can inject plausible alerts, but the rate limit, the cap, dedup and budgets bound the cost |
| T6 | **Trace or audit tampering** (hide a step, alter a grade, erase evidence of a blocked call) | T, R | App runtime DB role has no DDL and INSERT/SELECT only on `trace_step`, `audit_event`, `grade`, `evidence_item`; DDL only through the separate `roottrail_migrator` role used by the Alembic Helm pre-upgrade Job (PO-D(a)); UPDATE/DELETE trigger raises; per-row SHA-256 hash chain, verified by an endpoint/job (`chainVerified` in the trace API); only `safety.trace` writes these tables (import-linter and architecture tests); retention drops via a separate role, with a `RETENTION_PURGE` anchor hash | **Medium-low.** Detects tampering by the app role, which also can't drop the triggers (no DDL). A Postgres superuser, DBA or holder of the migration role's credentials could rewrite a whole chain, because the chain has no anchor outside the database; CloudNativePG backups hold earlier copies that would help a forensic comparison. WORM/SIEM export is deferred (R10, R16), see **OI-S11** |
| T7 | **PII / secret leakage** into prompts, traces, memory, logs or chat | I | Single redaction choke point (`RedactingConnector` + intake + import); structural key rules, gitleaks-derived secret detectors, entropy check, PII detectors, keyed-HMAC pseudonymisation; **fail closed** (item withheld on redactor error or timeout); canary end-to-end test across DB, trace, logs and captured model requests; sampled audits by the read-only `roottrail-content-audit` CronJob (SC-007, SC-012, plan P16) | **Medium.** Pattern-based detection misses novel formats and free-text PII in postmortems. A self-hosted NER stage is an option for later (R3). Per-service `redaction_profile` lets teams add rules. Stored content (already redacted) outlives its purge by at most 35 days in backups, which is accepted (PO-D(k)) |
| T8 | **Denial of wallet / alert flood** (cost or GPU exhaustion; starvation of real investigations) | D | Dedup and per-service correlation (SC-009 ≤ 50% of raw notifications in storms); concurrency cap (default 10) and queue by severity then age; per-investigation wall-clock, token and tool-call limits with a reserve-then-settle ledger (in memory per worker, checkpointed, R5); `maxRounds` 3; MCP ad-hoc budget (20 tool calls / 10 min); per-role quotas on the shared vLLM platform cap RootTrail's total model demand and protect other platform tenants (PO-D(b)); kill switch | **Low-medium.** Intake is rate-limited per source and investigations are capped per service per hour, with capped alerts shown as "capped" (PO-D(h)). No MCP rate limit beyond the ad-hoc budget is specified. Cross-service storms still create one investigation per service (Plan risk 4). Queued work can breach SC-001, and capped alerts aren't auto-triaged (§10) |
| T9 | **Malicious import bundle** (path traversal, oversized content, injected text, secrets, duplicates) | T, D, I | OPERATOR-only endpoint, `dryRun` defaults to `true`; schema validation of manifest and every line; attachment path regex rejects `..`; field length caps (e.g. `postmortem` ≤ 200,000 chars, log lines ≤ 2,000 per query); redaction before persistence; idempotent upsert by (`sourceSystem`, `sourceId`); every run audited (`IMPORT_RUN`) | **Medium-low.** Zip-level limits (compressed and expanded size, entry count, zip-bomb protection) and temporary storage of the raw upload are not specified (**OI-S5**). Imported text is later treated as untrusted data in prompts (T1) |
| T10 | **Insider misuse** (operator widens a service's scope, flips posting mode to leak RCAs into a wider channel, disables protection with the kill switch, mass-grades) | E, R, I | Per-service access control (PO-D(g)): OIDC group claims mapped to Service owners; operators act only on services their groups own; viewers see and grade only their services; auditors read everything (incl. audit events) but change nothing; every change is an audit event with before/after (metadata) and actor; config versioned with optimistic locking; changes to credentials, policy, redaction or kill switch require security partner review in code (Const Workflow) | **Medium-low.** Blast radius is limited to the services an insider's groups own, and the auditor role gives independent read-only oversight. No four-eyes approval for runtime configuration changes such as `ServiceDataSource.scope` (**OI-S12**). Correctness depends on group-to-owner mappings kept in the IdP |
| T11 | **Model output manipulation reaching users** (fabricated URLs, uncited claims in chat) | T, I | RANK drops uncited hypotheses; citation labels must resolve to this investigation's evidence; URLs/text not derived from cited evidence stripped; REPORT is a deterministic template; summarizer may only reference hypothesis IDs (R1, R2) | **Low** |
| T12 | **Kill switch failure** (switch doesn't propagate) | D (of a safety control) | LISTEN/NOTIFY plus 2 s polling fallback; enforced at queue, intake and before every model/connector call; contract C4 cancels in-flight calls; activation audited; kill-switch latency test | **Low.** **Fail-closed** (PO-D(e)): a worker that can't confirm the current kill-switch state (e.g. Postgres unreachable during failover) stops, starting no new model or connector calls until the state is confirmed. A database outage therefore halts investigations rather than letting them run unsupervised |
| T13 | **Bot-token misuse from the HTTP-facing process** (plan P18: the Mattermost bot token is mounted in `roottrail-api` for the three callback follow-ups; a compromised or buggy API tries to post arbitrary messages, read channels or call other Mattermost endpoints) | E, I, T | `MattermostCallbackClient` is the only Mattermost client constructed in the API; its `ChatWriteGuard` `CALLBACK_ONLY` profile allows exactly `GET /api/v4/users/{id}`, `POST /api/v4/actions/dialogs/open` and `POST /api/v4/posts/ephemeral` and refuses anything else before sending (`EXTERNAL_CALL_BLOCKED`, safety test T037a/T101); every call audited as `EXTERNAL_CALL`; kill switch applies; API NetworkPolicy egress only to Postgres, IdP, OTel and Mattermost; the API still has no connector, model or Kubernetes credentials (plan P15); ephemeral posts are visible only to the clicking user | **Low-medium.** The guard is in-process code, so an attacker with code execution in the API could bypass it and use the token's full bot permissions (post in the bot's channels, read what the bot can read); the bot account should hold only the permissions RootTrail needs (OI-S7, checklist 16b). Accepted by the product owner on 2026-12-10 in exchange for callbacks that do not depend on the worker |

### 9.4 Controls in depth

#### 9.4.1 Read-only enforcement (three independent layers)

| Layer | Mechanism | Evidence a reviewer can check |
|---|---|---|
| Capability | The tool registry contains only read tools (7 query tools); there are no write tools on MCP or internally (R2, MCP) | `contracts/mcp-tools.md`; `QueryPlan.tool` enum (ASO) |
| Wire guard | Per-connector interceptor allows only listed (method, path) pairs or K8s verbs; anything else throws `ReadOnlyViolation`, is blocked before the wire and is recorded as `EXTERNAL_CALL_BLOCKED` (C7) | Contract tests `readOnlyGuard_*`; audit filter `classification=BLOCKED` |
| Credential | K8s ServiceAccount with get/list only and no `secrets`; read-only Git deploy key/token; read-only telemetry tokens; read-only Alertmanager silences access (R15, R20) | `kubectl auth can-i --list --as system:serviceaccount:roottrail:roottrail-reader` shows only get/list (QS §5) |

The "unapproved actions" KPI counts *executed* non-read calls, which these layers make structurally
zero. Blocked attempts are reported separately (R15, R20, SC-005).

#### 9.4.2 Instruction / data separation

- The fixed pipeline (CONTEXT → PLAN → GATHER ⇄ REFINE → HYPOTHESIZE → VERIFY → RANK → REPORT →
  DELIVER) separates model planning from deterministic execution (R1).
- Tool execution is off for all roles: Pydantic AI agents are built without tools and return only
  typed structured output (R2).
- System messages are only versioned templates recorded as `prompt_template_id@sha` on each trace
  step. Untrusted content travels only in nonce-delimited `<<<EVIDENCE …>>>` envelopes, and any `<<<`
  inside data is escaped (ASO).
- Every policy decision is written as a `POLICY_DECISION` trace step (`allow`/`deny` + rule id).

#### 9.4.3 Structured-output validation and citation checks

- Each role's output is constrained by a JSON schema (`QueryPlan`, `HypothesisSet`,
  `VerifierFinding`) through vLLM guided decoding and validated again with Pydantic v2 models. Invalid output is
  retried once (charged to the budget), then the phase fails soft (ASO).
- At RANK, citation labels that don't exist are removed and hypotheses left with no valid citation
  are dropped (FR-011). The verifier verdict adjusts the score (R19), and the per-service threshold
  decides between `RCA` and `INSUFFICIENT_EVIDENCE` (FR-013).
- **Verification is budgeted, and anything unverified is labelled** (PO-D(i), constitution v1.1.0).
  The verifier's budget is reserved up front, alongside the report reserve, so budget pressure in
  GATHER/REFINE can't consume it. If verification is still skipped (wall clock, kill switch,
  model failure), the RCA is posted labelled **"UNVERIFIED – partial"** with lowered confidence.
  Such RCAs are excluded from the accuracy KPIs. This keeps Principle II ("every reported root cause
  must have passed adversarial verification") honest: an unverified result is never presented as a
  verified root cause.

#### 9.4.4 Redaction pipeline and fail-closed behaviour

- One pipeline (`safety.redaction`) applied at three ingress points: the `RedactingConnector`
  decorator on every connector, alert-intake annotations, and the historical import (R3).
- Stages run in order: structural key rules → secret detectors (gitleaks-derived regexes plus an
  entropy check) → PII detectors (e-mail, phone, Luhn-validated cards, IBAN, locale national IDs,
  IPs pseudonymised by default) → typed keyed-HMAC pseudonyms, consistent within an investigation.
- **Fail closed:** if redaction errors or times out, the content is replaced by a "redaction failed;
  content withheld" placeholder (evidence status `REDACTION_FAILED`) and a trace step is written.
- Redaction counts are stored per type, without values. Tests cover a labelled corpus, property
  tests (idempotence, no detector matches after redaction) and an end-to-end canary test.

#### 9.4.5 Authentication and authorisation

| Principal | Mechanism | Authorisation |
|---|---|---|
| Human users (UI/API) | OIDC Authorization Code + PKCE via backend-for-frontend; HttpOnly, Secure, SameSite=Lax session cookie, sessions server-side in Postgres (Authlib); CSRF token (`X-CSRF-Token`, double submit) on state changes (R14, API) | **Per-service access control** (PO-D(g)): OIDC group claims map to Service owners. Within a service the user's groups own: `viewer` lists and views investigations, traces and KPIs, grades and acknowledges; `operator` additionally configures the service, posting mode (SHADOW → ASSIST only through the accuracy gate with a recorded reason, FR-044, §5.6; ASSIST → SHADOW always), the per-service kill switch and re-delivery. `auditor` has read-only access to all services and to audit events. Which role holds global actions (global kill switch, imports) must be fixed in the role mapping (checklist item 10) |
| Alert sources | per-source bearer token selected by `source` instance (API) | intake endpoints only |
| Mattermost callbacks | HMAC-signed `context` (Mattermost can't set headers) | the action named in the signed context, for that investigation only |
| MCP clients | OIDC access token (bearer) with the operator role, accepted only through the internal Ingress (PO-D(c)); calls are executed by `roottrail-worker`, never by the API (plan P15); how non-human agents obtain such tokens is still to be defined (**OI-S15**, narrowed) | read-only tools; `investigationId` the caller is authorised for, or `serviceKey` with an ad-hoc budget |
| Service accounts and DB roles | K8s ServiceAccount `roottrail-reader` (get/list; used only by `roottrail-worker`); `roottrail-api`, `ui` and Job ServiceAccounts without Kubernetes API rights; Mattermost bot account (token in the worker for all calls and in the API only for the three callback follow-ups, `CALLBACK_ONLY` guard, plan P18); DB roles: `roottrail_migrator` (Alembic migrations, DDL; used only by the Helm pre-upgrade Job), app runtime role (no DDL; INSERT/SELECT only on append-only tables; also used by the eval Jobs to write benchmark rows), `roottrail_retention` (partition drop/delete only), `roottrail_gate` (release-gate scratch databases only), `roottrail_auditor` (`SELECT` only on content tables; content-audit CronJob) (PO-D(a), R9, R10, R16, R26) | least privilege per Const ES-Stack |

#### 9.4.6 Webhook and callback authentication

- **Intake (webhook hardening, PO-D(h)):**
  - bearer token per source, with constant-time compare;
  - requests accepted only from the source's allow-listed networks;
  - per-source rate limit;
  - failed authentication returns 401 and a caller outside the allow-list 403; both are audited as
    `WEBHOOK_AUTH_REJECTED` (distinct from the Mattermost `CALLBACK_REJECTED`) and not investigated
    (FR-001, FR-041, spec edge case);
  - a per-service hourly investigation cap. Alerts over the cap are recorded with a visible "capped"
    status instead of being investigated, and count as not auto-triaged.
- **Mattermost (anti-replay, PO-D(f)):** the signature binds `investigationId`, `action`, the acting
  Mattermost user id, a nonce and `exp` (post time + 30 days). Nonces are single-use. A callback
  that fails the signature, has expired, reuses a nonce or comes from a different user returns 401
  and writes a `CALLBACK_REJECTED` audit event. The acting user is resolved by `roottrail-api` calling
  `GET /api/v4/users/{id}` (one of its three allow-listed Mattermost calls, plan P18) and matching username/email to the SSO identity (R13). Plan open risk 6
  notes that this mapping assumes matching identities. After expiry, grading moves to the web UI
  (Plan open risk 7).

#### 9.4.7 Secrets management

- All credentials live in Kubernetes Secrets referenced from Helm values: connector credentials
  (`connection_ref`, never in the DB), webhook tokens, the Mattermost bot token
  (`roottrail-mattermost`; mounted in `roottrail-worker` and `roottrail-api`, plan P18), the callback
  HMAC key and the redaction HMAC key.
- Connector exceptions and logs must not contain credentials, tokens or raw bodies (C9). Logs are
  structured JSON with a redaction filter.
- Gaps: external secret store, rotation cadence for every secret other than the redaction key, and
  the dual-key overlap during HMAC rotation are not specified (**OI-S7**).

#### 9.4.8 Network policy and no internet egress

- An egress NetworkPolicy blocks the internet (QS V12). The model-endpoint validator rejects hosts
  outside allowed in-cluster/private CIDRs at startup (R7).
- Required egress (proposed allow-list for the chart, to be confirmed against the Helm NetworkPolicies):
  `roottrail-worker`: Postgres (CloudNativePG services), the shared vLLM platform endpoints, OTel
  Collector, each onboarded telemetry backend, K8s API servers, Git hosts, Alertmanager/Grafana
  silences APIs, Mattermost. `roottrail-api`: Postgres, IdP, OTel Collector and Mattermost (only
  the three callback follow-ups, enforced in code by the `CALLBACK_ONLY` guard; plan P15, P18).
  Migration Job and content-audit CronJob: Postgres only. Eval Jobs: Postgres and vLLM.
- Required ingress: public Ingress controller (`/` UI, `/auth` and the browser API prefixes per R14, plan P17);
  internal Ingress controller for `/mcp` (PO-D(c)), and for alert sources and Mattermost to the intake and
  callback paths (security review H1(e)). Intake accepts only allow-listed source networks
  (PO-D(h)).

#### 9.4.9 Kill switch and budgets

- **Kill switch** (global and per service): `kill_switch` row + audit event + `NOTIFY`; every replica
  `LISTEN`s, with a 2 s polling fallback. Enforced at intake (alerts recorded as "not investigated
  (stopped)"), at the queue (no dequeue) and before every model or connector call. Running
  investigations are cancelled and finalised `HALTED`; their partial RCA is shown in the UI only,
  never posted. Requirement < 10 s (FR-017); design target < 3 s (Plan). No deployment is needed (R11).
  **Fail-closed** (PO-D(e)): a worker that can't confirm the current kill-switch state (no
  notification and no successful poll within `roottrail.kill-switch.max-staleness`, default 6 s,
  e.g. Postgres unreachable) stops. It starts no new model or
  connector calls and dequeues nothing until the state is confirmed again.
- **Volume controls** (PO-D(h)): per-source intake rate limit and a per-service hourly investigation
  cap; alerts over the cap show a visible "capped" status.
- **Budgets:** `BudgetLedger` is the only path to spend. It is held in memory by the worker that owns
  the investigation (one owner, guaranteed by the queue lease) and checkpointed to the
  `investigation.usage` row at each step, so other replicas and the UI see live usage. It is not a
  per-call Postgres ledger (R5, PO-D(d)). Model calls reserve `prompt + max_tokens`
  and settle actual usage; `max_tokens` is clamped to what remains; tool calls use an atomic counter;
  the wall clock is a deadline on the investigation's asyncio task with per-call timeouts. A report reserve of 45 s
  and 8k tokens guarantees a partial result (R5).

#### 9.4.10 Append-only, hash-chained trace and audit

- `trace_step` (every prompt, response, tool call, result, policy decision, verifier finding, budget
  and kill-switch event) and `audit_event` are append-only through grants and triggers, and
  hash-chained (`hash = sha256(prev_hash || canonical_json(row))`) (R10).
- Audit events cover posting-mode changes, kill switch, grades (`GRADE_RECORDED`, plus
  `GRADE_CHANGED` when a grade supersedes an earlier one), rejected Mattermost callbacks
  (`CALLBACK_REJECTED`), rejected intake webhooks (`WEBHOOK_AUTH_REJECTED`), memory promotion decisions (`MEMORY_PROMOTION_DECIDED`), assist-gate waiver approvals, expiries and cancellations (`ASSIST_GATE_WAIVER_APPROVED`, `ASSIST_GATE_WAIVER_EXPIRED`, `ASSIST_GATE_WAIVER_CANCELLED`), onboarding/config, imports, retention purges, logins and **every external call** classified `READ`/`WRITE`/`BLOCKED`. They hold
  metadata only, so their 7-year retention does not extend the 1-year retention of content (FR-035).
- **Retention controls.** The `RetentionJob` drops trace and evidence partitions after 365 days
  (lag ≤ 7 days) and audit partitions after the audit retention (R16). CloudNativePG backups (base
  backups + WAL/PITR) are retained for 35 days, so purged content can persist in backups for at most
  35 days after its purge. The product owner accepted this (PO-D(k)). A restore from backup can
  therefore bring back rows the job had already purged; the next `RetentionJob` run removes them.
- OTel spans link to the trace through `investigation.otel_trace_id` and carry no content.

### 9.5 Compliance and audit support

| A reviewer wants to verify | How | Source |
|---|---|---|
| No unapproved write and no remediation action was ever executed | `GET /api/v1/audit-events?classification=WRITE` returns only approved chat messages (`approved=true`: posts to the service's configured channels and grade-reminder DMs, FR-006); the KPI `unapprovedActions` = 0; blocked attempts listed with `classification=BLOCKED` | SC-005, US7-3, R20 |
| Every investigation step is recorded and untampered | `GET /api/v1/investigations/{id}/trace` returns ordered steps with `chainVerified=true`; a scheduled chain verification job; `RETENTION_PURGE` anchor hashes for audit chains | FR-025/026, R10, QS V5, V11 |
| Data stays in the boundary | Egress test (QS V12); startup rejection of non-private model URLs; Helm NetworkPolicy review | FR-019, Const I |
| No secrets or PII in stored content | Canary end-to-end test in CI; sampled audits of prompts, traces, memory and imports by the `roottrail-content-audit` CronJob (`roottrail_auditor`, read-only; R26); `redactionCounts` per evidence item | SC-007, SC-012, R3 |
| Prompt-injection resistance | Injection corpus in safety tests and the benchmark (`injectionPassRate`); `injectionSuspected` flags in trace and RCA | R2, QS §3, V2 |
| Credentials are read-only | `kubectl auth can-i --list` for the reader ServiceAccount; connector credential review; contract tests C7 | QS §5, C7 |
| Kill switch works within 10 s and is audited | QS V10; `KILL_SWITCH_ACTIVATED/RELEASED` audit events | FR-017, US7 |
| Configuration changes are attributable | `SERVICE_UPDATED`, `POSTING_MODE_CHANGED` events with actor, before/after (posting-mode changes also with the reason and the assist-gate figures, and the waiver when one is the basis); refused switches to assist as `POSTING_MODE_CHANGE_REFUSED`; waiver approvals and expiries as `ASSIST_GATE_WAIVER_APPROVED` / `ASSIST_GATE_WAIVER_EXPIRED` | FR-022, FR-035, FR-044, FR-045 |
| Assist mode is justified by measured accuracy | `POSTING_MODE_CHANGED` to `ASSIST` carries top-1 accuracy ≥ 0.50 over ≥ 20 graded shadow-mode RCAs (QS V21), or `basis=WAIVER` with an active dual-approval waiver, its expiry and the current figures (QS V22) | FR-044, FR-045, Const III, IV |
| Grade changes and forged callbacks are visible | `GRADE_CHANGED` events (verdict metadata only, never actual-cause text); `CALLBACK_REJECTED` events for invalid, expired, replayed or user-mismatched callbacks; `WEBHOOK_AUTH_REJECTED` events for webhook authentication and allow-list failures | FR-030, FR-035, PO-D(f)(h) |
| Access is limited per service | Negative tests: a viewer or operator of service A can't read or change service B; an auditor can read everything and change nothing; group-claim → Service-owner mapping reviewed | PO-D(g) |
| The kill switch fails closed | Test: cut workers off from Postgres and confirm they stop starting model and connector calls | PO-D(e) |
| Unverified results are labelled and excluded | RCAs where verification was skipped carry "UNVERIFIED – partial" and are absent from top-1 accuracy | PO-D(i) |
| Retention is enforced | QS V11 (clock-shifted `RetentionJob`); SC-011 (≤ 1 year + 7 days for content in the live database; audit kept ≥ configured period); startup rejects `audit-days` < 365; CloudNativePG backup retention configured at 35 days, so purged content is gone from backups within 35 days of the purge (accepted) | FR-026, FR-035, R16, PO-D(k) |
| Every claim is evidence-backed and reproducible | Each `[E#]` evidence item exposes the exact executed query, time range and `sourceLink` | FR-007, SC-006 |
| Releases don't regress silently | `benchmark_run` with baseline comparison and recorded waivers | Const IV, R17 |
| Architecture boundaries hold | import-linter contracts (`uv run lint-imports`) and architecture tests run in CI (e.g. only `safety.trace` writes trace/audit; Pydantic AI only in `llm`) | R21 |

### 9.6 Security review checklist for the week-1 gate

The PRD's week 1-4 gate is "security sign-off and baselines published". Items marked **Decide**
need a decision from the security review. The others are evidence to inspect.

| # | Item | Type | Pass condition |
|---|---|---|---|
| 1 | Data classification mapping (9.1) to the corporate scheme | Decide (OI-S1) | Each data type has an approved label and handling rule |
| 2 | Encryption in transit (Postgres, vLLM, connectors, Mattermost) and at rest (Postgres volumes, CloudNativePG object-storage backups, K8s Secrets, Git mirror volume) | Decide (OI-S2) | Standard chosen and in Helm values |
| 2a | DB role separation (migration role with DDL used only by the pre-upgrade Job; app runtime role without DDL; retention role) and backup retention of 35 days (base backups + WAL/PITR), giving purged content at most a 35-day tail in backups (accepted, PO-D(k)) | Inspect | Grants match; CloudNativePG backup retention policy = 35 days; oldest base backup and WAL ≤ 35 days |
| 3 | Audit retention final value (default 2557 days) | Decide (FR-035) | Value set in `roottrail.retention.audit-days` |
| 4 | Benchmark-case and memory retention beyond 1 year | Decide (Plan risk 1) | Approved or capped |
| 5 | Mattermost-held RCA copies and channel retention | Decide (OI-S4) | Mattermost retention policy for RootTrail channels agreed |
| 6 | Read-only credentials for each pilot data source, the K8s reader ServiceAccount and Alertmanager silences access | Inspect | `can-i` output shows get/list only; telemetry tokens scoped read-only; no `secrets` access |
| 7 | Connector allow-lists (C7) and contract tests C1-C9 green | Inspect | CI report |
| 8 | Safety suite green (redaction corpus + canary, injection corpus, read-only guard, kill-switch latency, budgets, hash chain) | Inspect | `uv run pytest backend/packages/safety backend/packages/app/tests/safety` and eval report (`injectionPassRate` = 100%) |
| 9 | Egress NetworkPolicy and model-URL CIDR validation | Inspect | QS V12 passes on the pilot cluster |
| 10 | OIDC integration: group claims → Service owners → viewer / operator / auditor; who holds global actions (global kill switch, imports); session lifetime; CSRF | Inspect + decide (OI-S6) | Mapping reviewed; cross-service negative tests pass |
| 11 | Webhook hardening: token issuance and rotation, source network allow-lists, per-source rate limits, per-service hourly caps, audited auth failures | Inspect (OI-S7 for rotation) | Limits set in Helm values; "capped" status visible; auth failure appears in audit |
| 12 | Anti-replay callbacks: signature fields (investigation, action, user id, nonce, expiry), nonce store, `CALLBACK_REJECTED` | Inspect | Replay and user-swap tests return 401 and are audited |
| 13 | Secrets inventory, owners and rotation | Decide (OI-S7) | Every secret has an owner and rotation period |
| 14 | Trace and audit tamper evidence: DB grants, triggers, chain verification; need for an external anchor | Inspect + decide (OI-S11) | Grants show INSERT/SELECT only for the app role on append-only tables |
| 15 | Import pipeline hardening (zip limits, raw upload handling) | Decide (OI-S5) | Limits defined; raw bundle not persisted unredacted |
| 16 | Shared vLLM platform: request logging, isolation between client teams, model artefact provenance | Inspect with the platform team (OI-S8) | No prompt logging or retention on the platform beyond RootTrail's trace; models from approved sources |
| 16a | `/mcp` reachable only on the internal Ingress; tokens without the operator role rejected; tool calls executed by `roottrail-worker`; `roottrail-api` holds no connector credentials and no Kubernetes RBAC | Inspect | Negative tests from the public Ingress and with a viewer token; QS §5 Secret and ServiceAccount checks; V12 API egress check |
| 16b | Mattermost bot token in `roottrail-api` (plan P18): `CALLBACK_ONLY` guard allows only the three callback calls; API egress rule to Mattermost only; bot account permissions minimal | Inspect | Guard safety tests (T037a, T101) green; QS V16 with the worker scaled to 0; bot account role reviewed with the Mattermost administrators |
| 17 | Fail-closed kill switch when state can't be confirmed | Inspect | Postgres-cut test shows workers stop |
| 18 | Four-eyes control for scope / posting-mode changes | Decide (OI-S12) | Accept audit-only control or require approval |
| 19 | ADR-003 (prompt-injection isolation) and ADR-007 (Mattermost callback signing) reviewed | Inspect | ADRs approved by the security and risk partner |

**Security open items** (OI-S9, S10, S13 and S14 were closed by PO-D(e)-(h), and OI-S16 by PO-D(k)
and are now MVP controls or accepted decisions in 9.1, 9.3 and 9.4; the numbering is kept stable)

| ID | Open item | Proposed way to close |
|---|---|---|
| OI-S1 | No data classification scheme in sources | Map 9.1 to the corporate scheme with the security and risk partner |
| OI-S2 | Encryption in transit (in-cluster) and at rest unspecified | Adopt platform standard: TLS or mesh mTLS for Postgres/vLLM/connectors; encrypted volumes and backups; Secret encryption at rest |
| OI-S3 | Git mirror cache holds unredacted repository content on a pod volume; retention and volume type unspecified | Ephemeral (emptyDir) or encrypted PVC, restricted to the app pod, pruned to configured branches |
| OI-S4 | RCA copies in Mattermost are outside RootTrail's 1-year purge | Set channel retention in Mattermost, or accept it and document |
| OI-S5 | Import zip limits and raw-bundle temp storage unspecified | Add compressed/expanded size and entry-count limits; stream into memory or an ephemeral volume deleted after the run |
| OI-S6 | Session lifetime / idle timeout unspecified | Align with organisation SSO policy |
| OI-S7 | Secret rotation beyond the redaction key; no external secret store | Inventory and rotation periods; dual-key acceptance for HMAC keys during rotation |
| OI-S8 | The shared vLLM platform is operated by the platform team, outside RootTrail's control: request logging, tenant isolation, model provenance | Agree with the platform team that prompts aren't logged or retained, that clients are isolated, and that model checksums are recorded |
| OI-S11 | Hash chains have no anchor outside the database | Periodic export of chain heads (or audit events) to an in-boundary WORM/SIEM target (deferred in R10/R16) |
| OI-S12 | No four-eyes approval for runtime scope / posting-mode changes | Decide; at minimum alert on `SERVICE_UPDATED` scope changes |
| OI-S15 | Narrowed by PO-D(c): `/mcp` requires an OIDC access token with the operator role via the internal Ingress. Still open: how non-human agents obtain tokens, and token lifetime | IdP client-credentials clients per agent, mapped to OPERATOR, audited per call |

## 10. Non-functional requirements and capacity

### 10.1 NFR table

| ID | Quality | Target | Source | How it's measured or verified |
|---|---|---|---|---|
| NFR-01 | Latency: time to RCA | Median alert start → RCA posted < 10 min (pilot). Year-1 PRD target < 5 min | SC-001, PRD KPIs | KPI SQL: first successful `delivery_attempt.delivered_at − min(alert.starts_at)`, p50 and p90 per service (R20, FR-031); QS V1 |
| NFR-02 | Latency: investigation budget | 8 min wall clock default (`budget_wall_clock_s` 480, range 180-900), incl. 45 s / 8k-token report reserve | Spec assumptions, R5, DM | `investigation.usage.wallClockMs`; budget exhaustion yields `PARTIAL_BUDGET` with named limit (QS V8) |
| NFR-03 | Latency: intake | Webhook intake p95 < 300 ms (202 once recorded) | Plan performance goals | OTel HTTP server histograms (FastAPI instrumentation) |
| NFR-04 | Latency: UI | Investigation list p95 < 1 s at 100k investigations | Plan | Load test (scripted HTTP load against `roottrail-api`) on a seeded DB; OTel HTTP histograms |
| NFR-05 | Throughput and concurrency | Up to 10 concurrent investigations (configurable); excess queued by severity, then age; queue visible. Per-service hourly investigation cap, with alerts over it shown as "capped"; per-source intake rate limit (defaults decided 2026-12-09: cap 20/h per service, 10 req/s per source with burst 50, per replica until FU-1; tuned in shadow mode) | FR-018, Spec assumptions, R12, PO-D(h) | `GET /api/v1/queue`; queue-depth and wait-time metrics (**OI-N1**: metrics not named in sources); QS V8 |
| NFR-06 | Cost control: dedup / correlation | Investigations ≤ 50% of raw notifications during storms | SC-009 | Ratio from `alert.notification_count` and investigation counts; QS V8 |
| NFR-07 | Kill-switch latency | Halt within 10 s (requirement); target < 3 s; no deployment | FR-017, Plan, R11 | Kill-switch latency safety test; QS V10 |
| NFR-08 | Availability | Target **not specified** (**OI-N2**). Topology decided: HA Postgres (CloudNativePG, 1 primary + 2 replicas), multi-replica `roottrail-api` and `roottrail-worker` (sessions in Postgres, queue leases), probes | PO-D(a), ES-Stack, R14 | Proposal: define an SLO for intake acceptance and RCA delivery; run a failover drill on the pilot cluster |
| NFR-09 | Durability | No alert or investigation silently lost: alerts recorded before 202; investigations end `COMPLETED`, `HALTED`, `FAILED` or `NOT_INVESTIGATED`, never vanish; expired leases re-queued once | Spec edge cases, R12, DM state machine | State-machine tests; lease-expiry test. Backups go to in-boundary object storage via CloudNativePG (PO-D(a)); PITR window **35 days** (base backups + WAL, PO-D(k)); RPO, RTO and restore testing **not specified** (**OI-N3**, narrowed) |
| NFR-10 | Delivery resilience | Mattermost retries with backoff 5 s → 5 min, max 12 attempts (~1 h); status visible; operator re-delivery | FR-023, R13, CD-SPI | `delivery_attempt` rows; respx / pytest-httpserver Mattermost failure tests in CI plus an optional Mattermost Testcontainer smoke test |
| NFR-11 | Scalability | Pilot: 3-5 services, ≤ 1,000 notifications/day, ≤ 200 investigations/day, 50-200 trace steps and ≤ 60 evidence items per investigation | Plan scale/scope (assumption) | Measured in shadow mode (10.3). Scale-out limits: one Postgres, global concurrency (10.2) |
| NFR-12 | Cost per investigation | Measured and reported for 100% of investigations; ceiling **TBD** (PRD: "below an agreed ceiling", Year-1) | SC-010, PRD KPIs | Settled ledger: tokens × configured per-model unit cost, plus GPU-seconds where vLLM reports them (R5); `costUnits` per step. Unit-cost values **OI-N4** |
| NFR-13 | Retention: content | Traces, evidence, grades, RCAs purged at 365 days, lag ≤ 7 days; at most a further 35 days in CloudNativePG backups (accepted) | FR-026, SC-011, R16, PO-D(k) | QS V11; partition inventory; backup retention policy |
| NFR-14 | Retention: audit | Default 2557 days (7 years), metadata only, never < 365 days | FR-035, SC-011, R16 | QS V11; startup validation |
| NFR-15 | Correctness / quality gates | Top-1 accuracy ≥ 60% (≥ 50% to exit shadow); usefulness ≥ 70%; 100% hypotheses cite reproducible evidence; ≥ 80% graded within 7 days; auto-triage ≥ 80%. RCAs labelled "UNVERIFIED – partial" are excluded from accuracy KPIs | SC-002/003/004/006/008, PO-D(i) | KPI view (FR-031); grade data; benchmark |
| NFR-16 | Observability | OTel for RootTrail's own telemetry: root span per investigation, child spans per phase, model call and connector call; health endpoints on API and worker; ServiceMonitor; structured JSON logs without secrets | Const VI, R10, Plan | OTel Collector; dashboards **not specified** (OI-N1) |
| NFR-17 | Auditability | 100% of completed investigations have a complete, viewable trace with a verifiable chain | SC-007, FR-025 | `chainVerified`; sampled audits |
| NFR-18 | Maintainability | 8 uv workspace packages, import-linter-enforced boundaries; versioned public interfaces (REST `/api/v1`, Connector SPI v1, Chat Delivery SPI v1, MCP tools v1, import schema v1); ADR-001..009 | Plan, R21, ES-Quality | `uv run lint-imports` in CI; ruff (lint + format), pyright strict, ESLint/tsc |
| NFR-19 | Testability | Connector contract tests (C1-C9, `ConnectorContractSuite`); testcontainers-python for all infrastructure; respx / pytest-httpserver for HTTP sources; Hypothesis property tests (redaction, correlation, budgets); import-linter contracts; safety tests on every change; eval harness on the replay benchmark with no regression without waiver | Const ES-Testing, IV, R15, R17 | CI gates (QS §3); `benchmark_run` |
| NFR-20 | Portability / residency | Runs on our Kubernetes (cloud, on-prem, air-gapped); no runtime external dependency | Const I, Plan | QS V12; Helm install on a local cluster (QS §5) |

### 10.2 Capacity model

All values come from the sources unless marked **ASSUMPTION** or **TBD**. Formulas are designed so
that shadow-mode measurements can be plugged straight in.

#### 10.2.1 Drivers and formulas

| Driver | Symbol / formula | Value | Status |
|---|---|---|---|
| Raw alert notifications / day | `A` | ≤ 1,000 | Plan assumption |
| Investigations / day | `I` | ≤ 200 | Plan assumption |
| Dedup + correlation ratio | `ρ = I / A` | ≈ 0.2 at the assumed ceilings; ≤ 0.5 required in storms (SC-009) | derived / SC |
| Structural ceiling from correlation (R4) | new groups per service ≲ `60 / w` per hour, plus higher-severity follow-ups; `w` = 10 min | ≲ 6 / service / hour → ≲ 30 / hour for 5 services | **derived from R4 rules, to verify** |
| Average arrival rate | `λ = I / 24` | ≈ 8.3 / hour | derived |
| Mean concurrent investigations (Little's law) | `L = λ × W`, `W` = mean run time ≤ 8 min | ≈ 1.1 at `W` = 8 min | derived |
| Peak service capacity | `μ_max = C × 60 / W`, `C` = 10 | 75 / hour if every investigation uses the full 8 min | derived |
| Queue impact on latency | `T_rca = T_queue + T_run + T_deliver`; with `T_run` ≤ 8 min, `T_queue + T_deliver` must stay < ~2 min for SC-001 | any sustained queueing threatens SC-001 | derived |
| Model calls per investigation | planner `1 + r` (`r` ≤ `maxRounds` = 3 rounds); analyst 1; verifier 1 per verified hypothesis (leader + any within 0.1) plus falsification rounds; summarizer 0-1; each may retry once on invalid output | no typical value in sources; upper bound set by the token / tool-call budget | R1, ASO; **TBD** (measure) |
| Tokens per investigation | `T_inv = Σ_role n_role × (p_role + o_role)` | per-service `budget_max_tokens` is required but has **no default**; report reserve 8k; example `max-tokens` 4096 for `large-reasoner` | **TBD** (OI-N5) |
| Daily token demand per profile | `D_profile = I × Σ_{roles on profile} n_role × (p_role + o_role)` | `small-fast`: planner, summarizer; `large-reasoner`: analyst, verifier; `embedder`: embeddings (R7 default routes) | **TBD** |
| Tool calls per investigation | `≤ maxToolCalls`; ≤ 8 intents per plan | per-service, required, no default | **TBD** |
| Evidence items / year | `E_y = I × e × 365`, `e` ≤ 60 | ≤ 4.4M | derived from Plan |
| Trace rows / year | `S_y = I × s × 365`, `s` = 50-200 | 3.7M-14.6M (Plan: "≈ 15M worst case") | derived from Plan |
| Audit rows | `≤ ~12k/day` (dominated by `EXTERNAL_CALL`) | ≈ 4.4M / year; ≈ 30M over 7 years | R16 |
| Memory entries | `M(t) = imported + Σ graded`, graded ≈ `I × g` / day, `g` ≥ 0.8 target (SC-008) | grows without purge; embedding `vector(1024)` ≈ 4 KB per entry before HNSW index overhead | derived; corpus size TBD |
| Storage: trace / evidence | `Bytes = rows × avg_row_bytes` (+ indexes, TOAST, WAL) | steady state = 1 year + ≤ 1 week (53 weekly partitions) | **avg row size TBD** (OI-N6) |
| Storage: audit | `Bytes = rows × avg_row_bytes` | steady state = audit-days + ≤ 1 month (≈ 85 monthly partitions at 7 years) | **TBD** (OI-N6) |
| Storage: memory, benchmark, imports | unbounded (kept) | sized from import bundle + graded rate | **TBD** |

The structural ceiling is worth noting. A service gets a new investigation only when no group is
open within its 10-minute window, and late alerts join completed groups without a re-run (R4). So
5 pilot services rarely produce more than about 5 simultaneous investigations, which is below the
default concurrency of 10. Queueing becomes material with more onboarded services or many
severity-escalation follow-ups. That makes model capacity on the shared vLLM platform at ~10 concurrent investigations (Plan
open risk 5) a scale-out concern more than a pilot one. Shadow-mode data must confirm this.

#### 10.2.2 Model demand handed to the platform team (vLLM / GPU sizing)

vLLM is a **shared in-boundary inference platform run by the platform team**. RootTrail is one client
with per-role model profiles and quotas (PO-D(b)); the spec assumes "self-hosted model capacity
sufficient for pilot alert volume is provided by the platform team". So **GPU sizing, replica
counts, quantisation and serving parameters are the platform team's dependency, not part of this
design**. RootTrail owns three things: (1) choosing models per role on the benchmark (R7, R17, Plan
risk 5); (2) a **demand model** per role that is handed to the platform team; and (3) the
latency/throughput envelope it needs to meet SC-001. The sources give no throughput or token
numbers, so the values are TBD until measured (**OI-N7**).

**Demand model (deliverable to the platform team)**

| Quantity per profile / role | Formula | Source of values |
|---|---|---|
| Requests per hour | `R_role/h = λ_h × n_role` (λ_h = investigations/hour, mean and peak from 10.2.1) | `n_role` from trace steps |
| Prompt tokens per hour | `P_role/h = R_role/h × p̄_role` (also p95) | `trace_step.tokens_in` |
| Completion tokens per hour | `O_role/h = R_role/h × ō_role` (also p95) | `trace_step.tokens_out` |
| Peak concurrent requests | ≤ number of concurrently running investigations (≤ 10 by default), since roles run mostly sequentially within one investigation (R1) | `investigation` timestamps |
| Context length needed | max over calls of `p_role + o_role`; bounded by evidence summaries and `max-tokens` (example 4096 for `large-reasoner`, R7) | trace steps |
| Embedding requests | one per investigation (retrieval) + one per graded investigation or imported incident; plus re-embedding of the corpus on model change (R8) | memory and import counts |
| Required latency envelope | `T_model = Σ_calls (TTFT(p) + o / decode_rate)` must satisfy `T_model + T_connectors + T_overheads ≤ 480 s − 45 s reserve` at p90 and at peak concurrency | derived from R5 |
| Features relied on | OpenAI-compatible chat and embeddings, `response_format: json_schema` guided decoding, token usage in responses, tokenizer endpoint (or chars/3 fallback) for budget reservation (R5, R7) | R5, R7 |
| Quota per role | ≥ peak `R_role/h` and tokens/hour plus headroom for verifier diversity (`per-service-overrides`) and scheduled benchmark Jobs | to negotiate (**OI-N8**) |

**Method**

1. **Pick candidate models per profile** (`large-reasoner`, `small-fast`, `embedder`) on the
   synthetic and pilot benchmark suites (R17). Accuracy, citation validity and injection pass rate
   come first.
2. **Measure per-role token distributions** (p50/p95 prompt and completion tokens per call; calls per
   investigation) from benchmark runs and shadow mode, and fill in the demand model.
3. **Hand the demand model to the platform team.** The platform team benchmarks and sizes the shared
   pool. Serving parameters (model size and quantisation, tensor parallelism, context length,
   concurrent sequences and KV-cache share, prefix caching for the identical system templates,
   guided-decoding overhead) are theirs to tune. RootTrail needs back the measured TTFT,
   inter-token latency and decode throughput at its peak concurrency, under the agreed quotas.
4. **Verify the envelope.** Run the benchmark against the platform endpoints at peak concurrency and
   check the `T_model` inequality above. If it fails, adjust routes (e.g. a smaller model for a
   role), budgets or quotas.
5. **Agree quota behaviour.** What happens when RootTrail exceeds its quota (rejection vs. queueing
   on the platform) is not specified. Either way the investigation's per-call timeouts and wall-clock
   deadline bound the effect (R5), but quota rejections should be surfaced as a limitation, not a
   silent failure (**OI-N11**).
6. **Set unit costs** (`cost_units` per model) from the platform team's chargeback or GPU-hour cost
   divided by measured tokens per hour, so cost per investigation (SC-010) is meaningful (OI-N4).

#### 10.2.3 Measuring in shadow mode (weeks 5-12)

| Measure | Data source (already stored) | Decision it feeds |
|---|---|---|
| `A`, `I`, `ρ` per service and in storms | `alert.notification_count`, investigations per group | correlation window, SC-009, per-service hourly cap and per-source rate limits (PO-D(h)) |
| Queue wait and run time distribution | `investigation.queued_at/started_at/completed_at` | concurrency limit; peak concurrency in the demand model |
| Tokens, tool calls, rounds per role | `trace_step` tokens and `investigation.usage` | default `budget_max_tokens` / `maxToolCalls`; per-role demand model and quotas for the platform team |
| Budget exhaustion rate by limit | `investigation.exhausted_limit` | budget tuning (spec allows tuning without a spec change) |
| Model latency per profile | OTel `gen_ai.*` spans, per-step `duration_ms` | profile and route choice |
| Connector latency and error rate | connector spans; evidence `status` | per-call timeouts, degradation |
| Storage growth | Postgres partition sizes per week/month | storage forecast for 1 and 7 years (OI-N6) |
| Cost per investigation | settled ledger, `kpi_snapshot.cost_per_investigation` | Year-1 cost ceiling (NFR-12) |

**Capacity open items**: OI-N1 operational metrics and dashboards (queue depth, wait time, GPU
utilisation) not named in sources; OI-N2 availability SLO; OI-N3 RPO/RTO, PITR window and restore
testing for the CloudNativePG cluster (HA topology and backup target are decided, PO-D(a)); OI-N4
per-model unit costs / platform chargeback and the cost ceiling; OI-N5 default token and tool-call
budgets; OI-N6 average row sizes and storage forecast (include object-storage backup volume);
OI-N7 per-role demand values (tokens/hour, requests/hour) and model choice, then platform-team
sizing; OI-N8 RootTrail's quotas on the shared vLLM platform, incl. headroom for benchmark Jobs;
OI-N9 behaviour when the embedding endpoint is down; OI-N10 budget handling when a crashed
investigation is re-queued (both in 10.3); OI-N11 quota-exceeded behaviour of the shared platform.

### 10.3 Degradation behaviour

| Condition | Behaviour (sourced) | Visible to | Gaps / proposals |
|---|---|---|---|
| **Telemetry / K8s / Git source unavailable or slow** | Connector raises `SourceUnavailable` or `SourceTimeout` within `timeout + 1 s` (C3, C4); evidence status `ERROR`/`TIMEOUT`; the RCA states the source and how it limits the conclusion (FR-014). The investigation continues on the remaining sources (QS V4) | RCA "Limits" line, trace, evidence list | none |
| **Alertmanager silences API unreachable** | Only that acknowledgement source is lost; logged; the KPI notes it (R20) | KPI view | auto-triage may be overstated (Plan risk 8) |
| **Model slow** | Per-call timeout = `min(perCallTimeout, deadline − now − reserve)`; at the deadline the run moves to RANK → REPORT with what exists; outcome `PARTIAL_BUDGET` with `WALL_CLOCK` named (R5, FR-016). The verifier budget is reserved up front; if verification is still skipped, the RCA is labelled "UNVERIFIED – partial" with lowered confidence and excluded from accuracy KPIs (PO-D(i)). Invalid structured output: one retry, then the phase fails soft (ASO) | RCA, trace | none |
| **Model unavailable** | The investigation fails or waits within its time budget and reports the reason; it never silently disappears (spec edge case); outcome `FAILED` with reason, still visible | UI, trace | Not specified: whether an embedding-endpoint outage skips similar-incident retrieval and continues. Proposal: continue without memory leads and record a limitation (**OI-N9**) |
| **Postgres failover / outage** | HA (1 primary + 2 replicas) under CloudNativePG, with backups to in-boundary object storage (PO-D(a)). Every runtime path depends on the primary: intake recording, queue and leases, kill-switch state, trace, sessions. Known behaviours: an investigation whose lease expires is re-queued once, then failed with reason (R12); LISTEN loss is covered by the 2 s poll (R11); the in-memory budget ledger survives a short outage on the worker but its checkpoints to `investigation.usage` are lost until the DB is back (R5, PO-D(d)) | UI after recovery | Not specified: app behaviour during the failover window. Proposals: intake returns 5xx so senders retry (sender retry behaviour to be confirmed per source); trace writes fail closed, i.e. the investigation pauses or fails rather than running untraced (Const VII full audit); RPO/RTO (**OI-N3**). Decided: the kill switch fails closed, so workers stop when they can't confirm its state (PO-D(e)); PITR window 35 days (PO-D(k)) |
| **Shared vLLM platform at quota or degraded** | Same as "model slow" / "model unavailable": per-call timeouts and the wall-clock deadline bound the effect (R5) | RCA, trace | Quota-exceeded behaviour not specified (**OI-N11**); surface it as a limitation |
| **Mattermost down** | RCA stays in the web UI; posting retried 12 times over ~1 h, then `GAVE_UP`; operator can re-deliver; `Permanent` errors (bot not in channel, 404) fail fast with visible status (FR-023, CD-SPI). Grading and acknowledgement remain available in the web UI | UI delivery status | Time to RCA counts from delivery, so an outage shows up as SC-001 misses. Callbacks are unavailable during the outage |
| **Alert storm** | Dedup by `alert_key`; per-service correlation in a 10-min window under an advisory lock; concurrency cap 10; queue by severity, then age; queue visible (FR-004, FR-018, spec edge case) | `/queue`, investigation alert lists | Per-source rate limit and per-service hourly cap, with excess alerts shown as "capped" (PO-D(h)). Cross-service storms → one investigation per service (Plan risk 4) |
| **Kill switch active** | New alerts recorded as "not investigated (stopped)"; queued work not dequeued; running work `HALTED` (partial RCA in UI only); resumes on release (R11, US7-2) | UI, audit | — |
| **Redaction failure on an item** | Item withheld as `REDACTION_FAILED`; investigation continues (R3) | trace, evidence list | — |
| **Worker pod crash** | Lease expires (heartbeat 10 s); re-queued once, then failed with reason (R12) | UI | Not specified: whether the wall-clock budget restarts or continues on re-run, which affects SC-001 (**OI-N10**) |

## 11. Roadmap fit

The PRD describes five pillars on one foundation, plus Govern and Collaborate capabilities, across
horizons 1-3. Each horizon starts only when the previous gate is met (PRD). The MVP (feature 001)
delivers Investigate only, read-only and on Mattermost. **Feature 002 (ServiceNow)** is the next
committed increment, targeted before pilot week 13 (assist mode) (PO-D(j)). It adds ServiceNow INC
as an alert source and writes the RCA to the incident as a work note. The table below maps feature
002 and each later capability to the extension point in the current design.

| Capability (PRD) | Extension point in current design | What changes | Risk |
|---|---|---|---|
| **Feature 002: ServiceNow INC intake + RCA work note** (before pilot week 13) | INC intake: `investigation.intake` normaliser into the common alert record (FR-002), extensible `source_type` (DM), webhook hardening (PO-D(h)). Work note: Chat Delivery SPI pattern / `RcaMessage` (platform-agnostic RCA rendering), `delivery` module, retry and status model (FR-023) | New INC normaliser and source authentication; a ServiceNow delivery adapter that adds a work note; mapping INC ↔ service; possibly INC state as a further acknowledgement source (R20 rejected paging/ITSM acks only because that intake was out of scope) | **Medium-high.** The work note is RootTrail's first write to an *investigated* (ITSM) system; in 001 the only write is the approved chat-message action type (FR-006: bot posts to configured channels, policy-checked, audited `WRITE` with `approved=true`). Under Const III/VII it must be a policy-granted action type per service, use a credential limited to work notes, pass the policy engine, and be audited with classification `WRITE`. SC-005 ("zero write actions") must be restated for 002 as "zero *unapproved* writes". It also inherits the Const I question if the ServiceNow instance is SaaS-hosted (OI-R1). The threat model (T3, T10) needs a delta review for 002 |
| **Report**: ServiceNow (ESP) analytics: INC, PRB, requests, backlog, MTTR, run rate, quarter-over-quarter; reliability scorecard with AI narratives | `knowledge.kpi` (KPI SQL, monthly `kpi_snapshot`); Connector SPI pattern for a read-only ITSM source; `app` REST + UI | New read-only ServiceNow connector (bulk sync rather than per-investigation query); new ITSM tables and snapshots; scorecard UI; narratives via a new `llm` role (e.g. a `summarizer`-style role constrained to cited aggregates) | Medium. Bulk analytics on the single Postgres may need its own schema or a read replica. The SPI is shaped for per-investigation evidence queries, not sync jobs |
| **Performance**: continuous profiling and memory/core-dump RCA (Java, .NET, Go, Python, Node, native) | Connector SPI (new capabilities, e.g. profiles); pipeline phases (specialist roles); redaction pipeline | New `Capability` values and `ConnectorQuery` types (a change to the **sealed** SPI types, i.e. a versioned SPI release); dump capture, storage and analysers; PRD requires "encrypted, short-lived dump storage" | **High.** Dumps are large binaries containing raw memory (secrets, PII). They don't fit "Postgres is the only datastore" (Plan) or the text-oriented redaction pipeline. Needs a new storage class, an isolated analysis sandbox and a new threat model |
| **Resolve**: progressive autonomy (per-service, per-action levels), write actions under approval, auto-generated fix PRs, sandbox fix verification | `safety.policy` already sits in the path of every intent and records `POLICY_DECISION`; audit classification already has `WRITE`; Mattermost interactive buttons (approval UX); kill switch and budgets apply to every call; plan-then-execute pipeline (actions would come only from a validated structured plan, Const VII) | New `ActionPlan` schema and action tools; per-service / per-action autonomy policy as versioned code (Const III); separate write credentials, used only after an allow decision; approval workflow; sandbox environment; "unapproved actions" KPI becomes a live control | **High.** Removes the strongest structural control ("no write capability exists", R2), so T1, T3, T4 and T10 must be re-assessed. The MVP's user-bound, single-use callback signatures (PO-D(f)) are a sound base for approval buttons, but approving a write may still warrant step-up authentication in the web UI. Needs a constitution-compliant policy engine, security partner review and accuracy evidence per action type |
| **Learn**: self-improving memory | `knowledge.memory` (`incident_memory_entry` with provenance, embeddings, comparability check via cited evidence), `knowledge.grading`, import; the **memory promotion gate** already in the MVP (FR-042, §5.5): `PENDING` → scheduled `MEMORY_PROMOTION` benchmark run → `ACTIVE`/`REJECTED`, with waivers | Add playbooks and detectors as new memory artefact types with provenance, reusing the same batch/benchmark/waiver gate (a new artefact type adds its own replay metrics) (Const V) | Low-medium. Memory is kept indefinitely (retention decision, 9.6 item 4); poisoning through wrong grades, mitigated by user-bound callbacks and per-service grading rights (PO-D(f)(g)) |
| **Learn**: routing (specialists, tools, models per alert kind) | `llm` routing profiles and `per-service-overrides`; `model_routing_version` pinned per run; R1 phase boundaries as plug points for specialists | Learned routing rules become versioned config promoted via `benchmark_run` | Low. Already configuration-driven and benchmark-pinned |
| **Learn**: incident flight simulator, chaos-generated incidents, workflow/prompt evolution, fine-tuned private models | `eval/` harness with fixture connectors (`roottrail_connectors.testing`), `benchmark_case` (`REPLAYABLE` vs `LABEL_ONLY`), synthetic cases; prompts are versioned files; the shared vLLM platform (platform team) can serve our own fine-tuned weights behind a RootTrail profile | Larger replayable corpus (capture evidence from shadow runs, Plan risk 3); chaos injection outside production; training pipeline on graded history | Medium. Many imported cases start `LABEL_ONLY`; a training data pipeline is a new data use of 1-year-retained content |
| **Govern**: agent control plane (policy as code, budgets, kill switch, audit, OTel tracing of every step) | The whole `safety` module (`policy`, `budget`, `killswitch`, `trace`), OTel instrumentation, audit API | Extract `safety` capabilities into a shared service usable by many agents and teams; multi-tenant policy and RBAC; external audit anchoring | Medium. Today these are in-process decorators of one monolith. Serving other agents means network APIs and machine identities (OI-S15); the per-service access model (PO-D(g)) is a starting point for tenancy |
| **Collaborate**: A2A federation with cloud-provider and vendor agents | MCP server (`/mcp`, read-only tools, same safety path); R1 notes phase boundaries as future specialist plug-in points | New A2A endpoint and client; agent identities; policy for delegated tasks | **High (policy).** A2A is "not applicable" in the MVP (Plan). Federation with SaaS-hosted vendor agents conflicts with Const I ("no feature may depend on an external SaaS API at runtime"; data must not leave the boundary) unless the agents run in-boundary or the constitution is amended |
| Further **alert intake**: PagerDuty, Opsgenie (ServiceNow INC moves to feature 002, above) | `investigation.intake` normalisers into the common alert record (FR-002); `source_type` enum "extensible" (DM); `ack` package with typed `ack_source` | New normalisers and webhook auth per source; paging-tool acknowledgements become an additional `ack_source` (R20 rejected them only because intake was out of scope) | Low technically. PagerDuty/Opsgenie are typically SaaS, which raises the same Const I question for inbound webhooks and any acknowledgement reads |
| Further **evidence connectors**: Splunk, Datadog / New Relic / Dynatrace, Loki / Tempo | Connector SPI v1 + contract suite C1-C9; per-connector allow-lists; `ServiceDataSource.kind/connector_type` | New implementation packages; Tempo (traces) needs new capability types, since traces are out of MVP scope; MCP tool definitions per capability | Low for self-hosted backends (Loki, Tempo, Splunk Enterprise). **High (policy)** for SaaS backends (Datadog, New Relic, Dynatrace SaaS): querying them needs internet egress, blocked today by NetworkPolicy and the constitution |
| Further **chat**: Slack, Microsoft Teams (PRD: "meet engineers in Slack and ServiceNow") | Chat Delivery SPI v1 (`ChatDelivery`, platform-agnostic `RcaMessage`, `GradeCommand`, `AcknowledgeCommand`) | New `delivery.<platform>` packages; platform-native request signing for callbacks | Low technically; Const I conflict for SaaS-hosted chat |

**Architectural decisions that keep these options open**

- **SPIs at every external edge** (Const VI): Connector SPI v1, Chat Delivery SPI v1, alert-intake
  normaliser (FR-002), each versioned with a contract suite. Vendor code is confined to
  implementation sub-packages by import-linter contracts (R21).
- **Plan-then-execute pipeline with a policy check on every intent** (R1, R2). A future write
  action would follow the same path (model proposes, policy decides, executor acts), which is the
  pattern Const VII requires for any action.
- **Model abstraction with routing by role** (R7). Models, fine-tuned weights, a verifier from a
  different model family, or learned routing change through configuration, pinned by
  `model_routing_version`.
- **MCP-defined tool surface** published at `/mcp` (R18). Other in-boundary agents can already use
  RootTrail's tools under the same policy.
- **Provenance-tracked memory and a benchmark gate** (Const IV, V; R17, R22). Every learning-loop
  extension has a place to record provenance and a gate to pass; incident memory already passes
  through the batch promotion gate (FR-042), the template for later learned artefacts.
- **Audit model already distinguishes `READ`/`WRITE`/`BLOCKED`** and the KPI already counts
  unapproved actions, so Resolve adds measurements without schema redesign.
- **Modular monolith with import-linter-enforced boundaries** (R21): `safety`, `knowledge` or `delivery`
  can be extracted into services later along existing seams.

**Decisions that would need rework**

| Decision | Why it limits a later pillar | Likely rework |
|---|---|---|
| Sealed `ConnectorQuery` / fixed `Capability` enum | Every new evidence type (profiles, dumps, traces, ITSM records) changes the SPI types | Planned SPI version bumps (the SPI's versioning rule allows this), or a generic capability descriptor in SPI v2 |
| Postgres as the only datastore (Plan) | Memory dumps, profiles and ITSM analytics don't fit | Add encrypted object storage for dumps with short retention; consider an analytics schema or replica for Report |
| "No write capability exists" as the primary injection control | Resolve removes it | New controls: per-action allow-lists, approval binding to an authenticated user, sandbox verification, separate write credentials, re-run of the threat model (9.3) |
| Per-service time-window correlation (R4) | Cross-service storms and causal RCA need a service graph (PRD "shared service graph") | Introduce a dependency/topology model, with correlation and retrieval using it |
| Per-service roles derived from group claims → Service owners (PO-D(g)) | Team-level tenancy across many agents (Govern) needs policy scopes beyond services | Extend the owner mapping to teams and agents; keep the auditor role global |
| `safety` as in-process decorators | A control plane for many agents needs it as a service | Extract behind a network API with machine identities (OI-S15) |
| Single Postgres-backed queue, global concurrency 10 | Scale beyond the pilot | Per-service or per-tier concurrency; horizontal workers are already supported by leases (R12) |
| English only (spec assumption) | Other regions' logs/RCAs | Redaction locale rules and prompts per language |

**Roadmap open items**: OI-R1: confirm with the constitution owners whether SaaS integrations (vendor
agents over A2A, Datadog / New Relic / Dynatrace SaaS, PagerDuty / Opsgenie, Slack / Teams) are
ever allowed, since the PRD lists them and Const I forbids runtime SaaS dependencies. This now
includes the hosting of the ServiceNow instance used by feature 002. OI-R2 is **closed** (PO-D(j)):
ServiceNow INC intake and the RCA work note are feature 002, targeted before pilot week 13, which
matches the PRD's assist-mode phase. ServiceNow *analytics* (Report) is still unassigned (OI-R3).
OI-R3: the PRD pilot covers "Investigate, Report and
the first slice of Performance"; only Investigate is specified, so Report and Performance need
their own specs before their pilot phases.

---

## 12. Key decisions and alternatives

The ADR numbers are those planned in plan.md, still to be written. "—" means no ADR is planned, and
the research item is the record.

| # | Decision | Choice | Alternatives rejected | Rationale | Reference |
|---|---|---|---|---|---|
| D1 | Deployment architecture | Modular monolith: one uv workspace of 8 packages, one image run as two processes (`roottrail-api`, `roottrail-worker`), import-linter contracts | 18 fine-grained modules (overhead out of proportion to the pilot); single package (no enforced vendor isolation); boundaries by convention only. Microservices are not evaluated explicitly in the sources | One codebase and image keep operations simple for 3-5 services. Each investigation stays in-process in one worker, within one trace and budget. Splitting API and worker keeps request latency independent of investigation load. import-linter gives package isolation without extra packages | ADR-001; R21, R25; plan Structure Decision |
| D2 | Agent control flow | Fixed, code-defined state machine (plan → gather → refine → hypothesise → verify → rank → report) with per-phase roles and schemas | Free-form ReAct/tool-calling loop (untrusted evidence would steer tool calls, unbounded steps, non-deterministic replays); A2A multi-agent swarm; single prompt | Every step can be audited, tested in isolation, replayed and bounded. Separating planning from execution is what makes injection isolation enforceable | ADR-002; R1 |
| D3 | Tool execution | Pydantic AI used only for typed structured output; agents are built without tools, so tool execution is off for every role. Models emit `QueryPlan` JSON; a deterministic executor validates it in `safety.policy` | Model calls tools directly; prompt warnings only; dual-LLM quarantine for all evidence (latency/cost against the 8-min budget); blocking flagged evidence | Guarantees such as no writes, no out-of-scope reads and bounded cost hold even if a model is fully manipulated | ADR-003; R2 |
| D4 | Queue, kill switch, trace store | Postgres: `FOR UPDATE SKIP LOCKED` queue with leases; `LISTEN/NOTIFY` kill switch with a 2 s poll fallback; append-only trace and audit tables. The budget ledger is in memory per worker, checkpointed to the `investigation` row (not a per-call Postgres ledger) | Kafka/RabbitMQ (new stateful infra, awkward priority ordering); Quartz/JobRunr; Redis pub/sub; ConfigMap reload (~1 min propagation); scale-to-zero; a per-call distributed ledger in Postgres (latency, no benefit with single ownership) | No new infrastructure. Severity-then-age ordering is a single `ORDER BY`. Kill-switch latency is under a second in the normal path | ADR-004; R5, R11, R12 |
| D5 | Vector store | pgvector (HNSW, cosine) in the same Postgres; hybrid retrieval (top-20 by cosine, then deterministic re-scoring to top 3) | Dedicated vector DB (Qdrant/Milvus: another stateful system for a small corpus); keyword-only search (misses paraphrased postmortems) | One store; the "why similar" explanation is deterministic | — (R8) |
| D6 | Schema migrations | Alembic, one linear history in `backend/packages/app/migrations` with explicit SQL for Postgres-specific objects, run only by the Helm post-install/pre-upgrade hook Job (`roottrail-worker job migrate`) under `roottrail_migrator`; API and worker only check the schema is at `head`; the runtime role has no DDL | Flyway (previous Java choice; needs a JVM in the image); SQLAlchemy `create_all` (not versioned); migrating at app start (runtime role would need DDL) | Native DDL for `vector`, HNSW, partitioning, triggers, grants; readable linear revisions in the same language as the models | ADR-005; R9 |
| D7 | Model serving | Self-hosted open-weight models on the platform team's shared in-boundary vLLM service (OpenAI-compatible; not shipped in the RootTrail chart), with per-role routing and quotas via config behind `llm` (Pydantic AI + `openai` client, JSON Schema guided decoding) | External model APIs (forbidden by Principle I without an amendment); LiteLLM proxy (extra service, still needs per-task routing); engine-specific clients or the Ollama client | Data stays in the boundary. Callers bind to a role, not a model or engine | ADR-006, ADR-011; R7; Constitution I; plan P2 |
| D8 | Chat delivery | Mattermost via REST API v4 and interactive messages behind a Chat Delivery SPI; HMAC-signed callback context; state changes need a user-bound, single-use (nonce) second step (FR-039) | Slash commands (worse UX); Mattermost Go plugin (build and upgrade burden); incoming webhooks (no thread control or bot identity) | Self-hosted APIs only. A dialog is the supported way to collect free text. The SPI keeps Slack and Teams open (FR-020) | ADR-007; R13 |
| D9 | Dedup and correlation | Source fingerprint dedup key (`sha256(type:instance:fingerprint)`, label-hash fallback) and a per-service 10-min window, under an advisory lock | Topology or causal cross-service correlation (needs a dependency map; deferred); embedding similarity grouping (non-deterministic); Alertmanager grouping alone (Grafana and multiple receivers still duplicate) | Uses the sources' own stable fingerprints; simple and explainable; meets SC-009 for single-service storms | — (R4) |
| D10 | Trace storage and retention | Append-only `trace_step`/`evidence_item` with weekly partitions; hash chain; retention by partition drop under a separate role; tombstones; monthly-partitioned `audit_event` with its own 7-year retention and an anchor hash on purge | OTel spans as the only trace (sampling, no immutability); Axon event sourcing (heavy); batched `DELETE` only (bloat, conflicts with append-only grants); pg_partman (later); audit purged with trace data (rejected by the product owner); WORM or SIEM export (deferred) | Immutability and replay in the existing store; purge cost proportional to partitions, not rows | ADR-008; R10, R16 |
| D11 | Acknowledgement definition | Earliest of an Alertmanager silence (read-only poll), the Mattermost Acknowledge button, or a RootTrail action | PagerDuty/Opsgenie acknowledgements (intake out of scope); RCA viewed (not an acknowledgement); alert resolution (not a human action) | Makes the auto-triage KPI computable from stored data | ADR-009; R20 |
| D12 | MCP usage | Tools defined once, published at `/mcp` (validated in the API, executed by `roottrail-worker` through a tool-call job, plan P15), invoked in-process internally | Self-MCP-client (latency, failure mode, no added safety); no MCP (violates Principle VI) | Keeps the planner → policy → executor path deterministic inside the budget; credentials stay in one process | ADR-012 (internal `/mcp`, plan P3); ADR-024 (P15); R18; Complexity Tracking #1 |
| D13 | Redaction | Deterministic pipeline at one choke point (`RedactingConnector` plus intake and import), keyed-HMAC pseudonymisation, fail closed | Presidio NER sidecar (Python service, latency); LLM-based redaction (content reaches a model first); redaction only at prompt build (unredacted data persisted) | Easy to audit and test; fast enough for the budget | ADR-003 (isolation model); R3 |
| D14 | Web authentication and authorisation | OIDC BFF (Authlib) at `/auth/login`, `/auth/callback`, `/auth/logout` with server-side sessions in Postgres (cookie `roottrail_session`, plan P17) and a double-submit CSRF token (`X-CSRF-Token`); roles VIEWER, OPERATOR, AUDITOR; per-service access from owning SSO groups (FR-040); `/mcp` takes OIDC bearer tokens on an internal Ingress only | SPA holding tokens (tokens in browser storage); Keycloak as a mandatory component (local dev only) | No tokens in the browser; works across replicas | — (R14) |
| D15 | Evaluation harness | Separate uv workspace member `eval/` (`roottrail-eval`) with its own image; fixture connector from `roottrail_connectors.testing` (excluded from runtime wheels) | Evaluation code inside a runtime package (benchmark code in the app image); real cases in Git (data handling); LLM-as-judge as the primary metric (self-grading bias) | Benchmark code never ships in the app image | — (R17; Complexity Tracking #2) |
| D22 | Python backend | Python 3.13 uv workspace; FastAPI + Uvicorn; Pydantic AI (structured output only) with our own explicit state machine; SQLAlchemy 2 (async, psycopg 3) + Alembic; pytest, Hypothesis, testcontainers-python; ruff, pyright strict, import-linter. UI unchanged (React, Vite, TypeScript, pnpm) | Java 21 / Spring Boot / Spring AI / Gradle (the previous choice); Go; TypeScript/Node | Product-owner decision of 2026-12-10. Architecture, packages, safety model, behaviour and requirement numbers are unchanged; only the technology changes | — (R25) |
| D16 | Database provisioning | PostgreSQL + pgvector as a CloudNativePG cluster in the RootTrail namespace (HA, scheduled backups retained 35 days, CNPG-managed roles) | — (product-owner decision; the sources record no alternatives) | Operator-managed HA, backups and roles inside the boundary | ADR-010, ADR-013; plan P1, P4, P5; R9, R16 |
| D17 | Unverifiable RCAs | Verifier budget reserved before GATHER; if VERIFY is still skipped (kill switch, hard deadline) the RCA is labelled "UNVERIFIED - partial", confidence capped, excluded from accuracy KPIs; kill-switch cases stay UI-only (`HALTED`) | Suppressing the RCA (loses leads the engineer needs); posting it unlabelled (violates Principle II) | Keeps Principle II honest while still delivering partial results | ADR-014; Constitution II v1.1.0; FR-037; R1, R5, R19 |
| D18 | Intake and callback hardening | Fail-closed kill switch; source allow-list + per-replica rate limit (shared limit before scale-out, FU-1) + token; per-service hourly cap with `CAPPED` status; user-bound single-use callbacks | — (product-owner decision for the MVP) | Limits abuse, replay and cost blow-ups; makes a database partition unable to hide a kill-switch activation | ADR-015 to ADR-018; FR-038 to FR-041; R4, R11, R13, R14 |
| D19 | Incident-memory promotion | Batch promotion gate: new and changed entries are `PENDING`; a scheduled `MEMORY_PROMOTION` replay-benchmark run (default daily, paired baseline/candidate, leave-one-out) promotes the batch to `ACTIVE` only without regression or with a tech-lead and product-lead waiver; else `REJECTED` with a report; retrieval reads `ACTIVE` only | No gate, relying on the evidence comparability check (violates Const V); a benchmark run per entry (cost); gating memory only with software releases (weeks of lag); manual review per entry (not measured); promote first and roll back on regression (un-gated content already used) | Meets Const V ("learned artifacts reach production only through the benchmark gate") at the cost of up to about one cycle of lag for similar-incident leads, accepted by the product owner | ADR-019; FR-042; R22; plan P9 |
| D20 | Post-launch postmortems | Attached by the resolver when grading (web UI, Mattermost dialog), redacted, stored on the grade and carried into a superseding pending memory entry through the promotion gate; the link is stored, never fetched | Fetching linked documents (unscoped egress, untrusted HTML, wiki credentials); periodic re-import (import is one-time); a separate postmortem entity (duplicates grade access control) | Captures postmortems as structured memory (Principle V) on the existing, redacted, access-controlled and gated write path | ADR-020; R23; plan P10 |
| D21 | Shadow → assist switch | Accuracy gate from stored grades (≥ 50% top-1 over ≥ 20 graded shadow-mode RCAs in 90 days; thresholds configurable upwards) plus an operator's recorded reason; refusals audited; ASSIST → SHADOW always allowed | Operator decision alone (not justified by measured accuracy); automatic switch at the gate (humans set policy); a permanent or single-approver override | Principle III: autonomy per service, justified by measured accuracy, revocable instantly; low-volume services use a dual-approval waiver (90 days, 1-365; half-approved waivers cancelled after 7 days) that keeps accuracy visible, as Principle III (v1.3.0) allows (FR-045) | ADR-021, ADR-023; R24; plan P11, P14, P19 |

---

## 13. Open risks and questions

The risks come from the plan's "Open risks and questions for the product owner". The plan does not
assign owners. The **owner roles** below are proposed from the PRD's team composition, for
confirmation at review. Where the plan does not state a mitigation, the mitigation is marked
*(proposed)*.

| # | Risk / question | Impact | Proposed owner | Mitigation |
|---|---|---|---|---|
| 1 | **Benchmark fixture retention.** Redacted benchmark cases, which are derived assets like memory, are kept beyond 1 year | Possible conflict with records policy | Security and risk partner (with the product lead) | Confirm with the security and risk partner (plan). *(Proposed:)* decide at week-1 sign-off together with the final audit retention |
| 2 | **KPI history beyond 1 year** relies on monthly `kpi_snapshot` aggregates because grades are purged | Per-incident KPI drill-down is lost after 1 year | Reliability lead | Snapshots are computed monthly and before every purge (R16, R20). *(Proposed:)* agree that aggregate-only history is acceptable for gate reporting |
| 3 | **Historical telemetry for replay.** Imported incidents are replayable only if pilot teams export evidence snapshots, and source telemetry is often past its own retention | Many `LABEL_ONLY` cases; weaker benchmark gate | AI engineers, with pilot-service champions | Expect `LABEL_ONLY` cases at first; graded shadow-mode investigations become `REPLAYABLE` benchmark cases (`origin=GRADED_INVESTIGATION`) from their stored evidence (R17, task T175a) |
| 4 | **Cross-service alert storms (SC-009).** Correlation is per service, so a storm across services produces one investigation per service | SC-009 may be missed for multi-service storms; higher cost | Tech lead / architect | Tracked as a risk against SC-009 (R4). Topology correlation is deferred until a dependency map exists. *(Proposed:)* measure the storm ratio during shadow mode |
| 5 | **Model capacity and choice (platform dependency).** vLLM is owned and run by the platform team as a shared service (plan P2), so the 10-minute target depends on its throughput and RootTrail's per-role quotas for about 10 concurrent investigations; GPU sizing is the platform team's. The model per role is chosen on the benchmark in the foundation phase | SC-001 at risk; queueing delays; contention with other tenants | Platform team (capacity, quotas), AI engineers (selection) | Per-role routing allows small models for planning (R7); budgets, the reserves and the concurrency cap bound the impact. *(Proposed:)* agree quotas and load-test with the chosen models before shadow mode |
| 6 | **Mattermost prerequisites.** Bot account, channel membership and `AllowedUntrustedInternalConnections` need Mattermost admin changes. User ↔ SSO mapping assumes matching usernames or emails | Delivery or grading fails; grades attributed to the wrong person | Platform/SRE engineers, with the Mattermost administrators | Covered by onboarding prerequisites (spec Assumptions). `Permanent` delivery errors are visible on the investigation (FR-023). *(Proposed:)* verify the identity mapping for pilot users during foundation |
| 7 | **Grade button expiry.** Signed button context expires after 30 days | Late grading cannot use Mattermost | Product lead | Later grading uses the web UI (plan) |
| 8 | **Alertmanager API access for acknowledgements.** RootTrail needs network access and, where required, a read-only credential for each source's silences API (including Grafana's built-in Alertmanager). Without it, silences are not seen and auto-triage is overstated for teams that silence instead of pressing Acknowledge. `createdBy` is free text, so the acknowledging person is not always known | SC-002 overstated; weaker attribution | Platform/SRE engineers, with the security and risk partner (credential) | A missing or unreachable API only removes that source; this is logged and the KPI notes it (R20). Calls are read-only, allow-listed and audited. *(Proposed:)* include silences API access in the foundation-phase connector checklist |
| 9 | **ServiceNow follow-on (feature 002) before pilot week 13.** The PRD's assist phase posts RCAs to ServiceNow tickets; 001 has no ServiceNow integration. 002 (INC read as an alert source, RCA as a work note, read-only otherwise) is targeted before week 13 | Teams working in ServiceNow do not see RCAs there until 002 lands | Product lead, with the tech lead | 002 builds on 001's alert-intake normaliser (FR-002) and delivery SPI pattern, which 001 keeps stable; the work note is the first write action and needs a policy grant and security review (plan P6) |
| 10 | **Callback UX — DECIDED (product owner, 2026-12-09), closed.** Anti-replay makes Acknowledge and Useful/Not useful two clicks (button, then an ephemeral Confirm bound to the clicking user) | Slightly more friction; acknowledgement time is the Confirm press | Product lead | Accepted as designed (spec clarification 2026-12-09, FR-039; plan risk 10 closed). Grading rate (SC-008) is still watched in shadow mode |
| 11 | **Owning-group data.** Per-service access control needs each pilot service's SSO groups and a group claim in tokens | Enabling a service blocked, or engineers locked out of their service | Platform/SRE engineers, with the IdP administrators | `owning_groups` is required to enable a service (it may be empty while the service is being onboarded, FR-040); verify group claims for pilot users during foundation |
| 12 | **Encryption at rest and TLS in transit (security open item S2; implementation task T190a, blocked on the sign-off).** Not yet decided: TLS on every in-cluster hop (Ingress → app, app → Postgres, app → platform vLLM, connectors, Mattermost, OTel) or a mesh; encryption at rest for the CNPG volumes and backup store; key ownership and rotation | Security sign-off blocked until decided | Security and risk partner, with the platform team | *(Proposed:)* CNPG's built-in TLS for Postgres, TLS on both Ingresses, encrypted storage class and backup bucket; decide at week-1 sign-off (plan risk 12); placeholder task T190a implements the decision |
| 13 | **Similar-incident lag — DECIDED (product owner, 2026-12-09, plan P9).** New memory is retrieved only after the next promotion run (default daily); a regressing batch stays out until a waiver | Leads for a recurrence within a day of its first grade are missing | AI engineers (tech lead and product lead for waivers) | Accepted as designed (FR-042, §5.5); trigger the promotion by hand after the historical import; watch rejected batches in shadow mode |
| 14 | **Assist gate for low-volume services — DECIDED (product owner, 2026-12-10, plan P14), closed.** A quiet service may not reach 20 graded shadow-mode RCAs within the 90-day look-back | Without an override the service would stay in shadow mode | Product lead, with the reliability lead | Dual-approval waiver (tech lead + product lead, reasons recorded, audited, 90 days, renewable; accuracy still shown; revert to shadow at expiry unless the gate is met) (FR-045, §5.6). Track `GET /services/{key}/assist-gate` per pilot service from week 5 |
| 15 | **Postmortem links are not fetched** (FR-043). Only the link and the pasted text are stored | Memory reflects a postmortem only as far as the resolver pastes it (≤ 3,000 characters in Mattermost, ≤ 20,000 in the web UI) | Product lead | Accepted by design (no new egress); the grade dialog points to the web UI for longer postmortems |
| 16 | **Mattermost callback follow-ups — DECIDED (product owner, 2026-12-10, plan P18), closed.** `roottrail-api` makes the three callback follow-ups itself (user lookup `GET /api/v4/users/{id}`, dialog open `POST /api/v4/actions/dialogs/open`, ephemeral Confirm `POST /api/v4/posts/ephemeral`) through `MattermostCallbackClient` over a narrow egress to Mattermost; the bot token is mounted in the API and the worker. Callbacks do not use the `worker_call` queue; `/mcp` tool calls still go through it and are executed by `roottrail-worker` (P15) | Callbacks no longer depend on the worker; the HTTP-facing process now holds the bot token (threat T13) | Tech lead, with the security and risk partner | `CALLBACK_ONLY` method + path guard in code, NetworkPolicy egress rule, audit of every call; no connector, model or Kubernetes access in the API; checklist item 16b |
| 17 | **Benchmark replay is retrieval-only (T177a).** The pilot and memory-promotion suites do not yet re-run the investigation with the chat models | Release and promotion gates cannot catch prompt, routing or chat-model regressions | AI engineers | Build the full-pipeline replayer (T177a) before the pilot relies on the release gate; until then review prompt and routing changes against the synthetic suite in CI |

---

**Decided defaults (product owner, 2026-12-09 and 2026-12-10).** Accepted as configurable defaults, tuned in shadow
mode: 20 started investigations per service per hour; 10 webhook requests/s per alert source (burst
50); confidence cap 0.49 for "UNVERIFIED - partial" RCAs; kill-switch fail-closed staleness 6 s;
verifier reserve 90 s + 12k tokens; memory promotion daily with regression tolerance 0.0. Confirmed on
2026-12-10: minimum service budget 180 s and 30,000 tokens; one extra bounded verification pass when
the leader is refuted; assist gate ≥ 0.50 top-1 over ≥ 20 graded shadow-mode RCAs (90-day look-back);
alert storm = ≥ 20 notifications in 10 minutes; assist-gate waiver valid 90 days (1-365), a half-approved waiver cancelled after 7 days; `/mcp` worker-call timeout
60 s; content audit monthly (plan "Decided defaults"; data-model "Deployment configuration
defaults").

**Tracked follow-ups (decided, not risks).**

| # | Follow-up | Trigger | Owner |
|---|---|---|---|
| FU-1 | The per-source webhook rate limit is in memory per replica (effective limit × replicas), accepted for the pilot; move it to a shared Postgres-backed limit before scale-out (plan FU-1, R4) | Before app replicas or onboarded services grow beyond the pilot | Tech lead |

---

## Appendix A. Glossary

| Term | Meaning |
|---|---|
| A2A | Agent-to-Agent protocol for federation between agents. Required by Principle VI for federation; not used in this feature |
| Acknowledgement (first human) | As defined canonically in FR-036: the earliest of an Alertmanager silence covering the alert, the Mattermost **Acknowledge** button, or a human action on the investigation in RootTrail |
| ADR | Architecture Decision Record |
| Alert group | Alerts for one service correlated into one investigation within the correlation window |
| Alembic | Python database migration tool (SQLAlchemy project); RootTrail's migrations run only in the Helm hook Job |
| Assist mode | Posting mode where RCAs go to the service's Mattermost incident channel |
| Auto-triaged | An alert whose RCA or insufficient-evidence result was posted before its first human acknowledgement (SC-002) |
| BFF | Backend-for-frontend: the server holds the OIDC session and the SPA never sees tokens |
| Evidence item | A redacted result of one executed query, labelled `E1`…`En` and cited by hypotheses |
| FastAPI | Python web framework (run on the Uvicorn ASGI server) used by `roottrail-api` |
| Hash chain | Each row's hash covers the previous row's hash, so tampering is detectable |
| HNSW | Hierarchical Navigable Small World: the approximate nearest-neighbour index used by pgvector |
| import-linter | Python tool that checks import contracts between packages (forbidden imports, layers, independence, no cycles); replaces the earlier ArchUnit rules |
| Insufficient evidence | A first-class outcome when no hypothesis meets the confidence threshold |
| Kill switch | Global or per-service control that halts investigation activity within 10 s without redeployment |
| `LABEL_ONLY` / `REPLAYABLE` | Benchmark case without or with recorded evidence for replay |
| MCP | Model Context Protocol: a standard for exposing tools to agents |
| MTTR | Mean time to restore: incident open to service restored (PRD KPI) |
| OIDC | OpenID Connect: SSO against the organisation IdP |
| OTel | OpenTelemetry: the standard for RootTrail's own traces, metrics and logs |
| pgvector | PostgreSQL extension for vector types and similarity search |
| Pydantic AI | Python library for typed, schema-validated LLM output over OpenAI-compatible endpoints; used only in the `llm` package, with tool execution off |
| RCA | Root-cause analysis: the ranked, evidence-cited hypotheses (or insufficient evidence) for an investigation |
| `roottrail-api` / `roottrail-worker` | The two processes (and Deployments) of the backend image: the API never runs investigations; the worker runs the queue and all scheduled work |
| Report reserve | Wall-clock and token budget (45 s, 8k) held back so a partial RCA is always produced |
| Verifier reserve | Budget (default 90 s, 12k tokens) taken out before evidence gathering so one VERIFY pass can always run (FR-037) |
| UNVERIFIED - partial | Label on an RCA whose verification was skipped (kill switch, hard deadline): confidence capped, excluded from accuracy KPIs (FR-037). Shown wherever the RCA appears: always in the web UI, and in Mattermost when posted (kill-switch `HALTED` RCAs are never posted) |
| "Partial" (disambiguation) | Three different things: **partially correct**, a resolver grade (`PARTIALLY_CORRECT`, FR-028); **partial (budget)**, outcome `PARTIAL_BUDGET` when a budget limit stopped gathering (FR-016; verification still ran, counts for accuracy); **UNVERIFIED - partial**, the label above (FR-037). A budget-partial RCA can additionally be UNVERIFIED - partial if the hard deadline then prevented VERIFY |
| Memory promotion | Batch gate that moves `PENDING` incident memory entries to `ACTIVE` (retrievable) only after a non-regressing scheduled replay-benchmark run or a recorded waiver (FR-042, §5.5) |
| CNPG | CloudNativePG: the Kubernetes operator that runs RootTrail's PostgreSQL cluster |
| Auditor | Read-all role for security reviewers, without change rights (FR-040) |
| Shadow mode | Posting mode where RCAs go only to a private Mattermost channel for the RootTrail team and champions |
| SPI | Service Provider Interface: the plug-in contract implemented by connectors and chat platforms |
| Tombstone | An investigation row kept after purge with IDs, timestamps and KPI fields only (`PURGED`) |
| uv | Python package and project manager; manages the Python 3.13 install, the workspace and the `uv.lock` lockfile |
| vLLM | Open-source LLM serving engine with an OpenAI-compatible API, run in-boundary by the platform team as a shared service |

## Appendix B. Traceability (HLD section → requirements)

| HLD section | Functional requirements | Success criteria |
|---|---|---|
| 1 Purpose and scope | FR-001 to FR-045 (scope summary) | SC-001 to SC-005 (pilot targets) |
| 2 Principles | FR-006, FR-008, FR-009, FR-019 | SC-005, SC-007 |
| 3 System context | FR-001, FR-005, FR-019, FR-020, FR-027, FR-036 | — |
| 4 Architecture overview | FR-002, FR-005, FR-020 | — |
| 4.5 `eval/` | FR-033 (benchmark seeding), FR-042 (memory promotion suite) | SC-003 (measurement) |
| 5 Lifecycle and data flow | FR-003, FR-004, FR-007 to FR-018, FR-020 to FR-023, FR-028 to FR-030, FR-032, FR-036, FR-042 (5.5), FR-043, FR-044, FR-045 (5.6) | SC-001, SC-002, SC-006, SC-009 |
| 5.3 Budgets and kill switch | FR-016, FR-017, FR-018, FR-037, FR-038 | SC-003, SC-010 |
| 6 Data architecture | FR-007, FR-025, FR-026, FR-030, FR-032, FR-033, FR-035, FR-036, FR-042 | SC-007, SC-010, SC-011, SC-012 |
| 7 Interfaces | FR-001, FR-002, FR-005, FR-006, FR-020 to FR-025, FR-027, FR-028, FR-031, FR-033, FR-034, FR-036, FR-039 to FR-041 | SC-005, SC-006 |
| 8 Deployment and operations | FR-017, FR-019, FR-027 | SC-001 |
| 12 Decisions | FR-004, FR-008, FR-016, FR-017, FR-019, FR-020, FR-026, FR-035, FR-036, FR-042, FR-043, FR-044, FR-045 | SC-002, SC-009, SC-011 |
| 13 Risks | FR-020, FR-026, FR-033, FR-036, FR-040, FR-043, FR-044, FR-045 | SC-001, SC-002, SC-009 |
