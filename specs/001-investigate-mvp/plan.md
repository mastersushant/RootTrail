# Implementation Plan: RootTrail Investigate MVP

**Branch**: `001-investigate-mvp` | **Date**: 2026-12-09 | **Spec**: [spec.md](./spec.md)

**Input**: Feature specification from `/specs/001-investigate-mvp/spec.md` (clarified in sessions
2026-12-08 and 2026-12-09)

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

Technically: a Java 21 / Spring Boot 3 modular monolith (`api/`, Gradle Kotlin DSL, 8 modules with
ArchUnit-enforced package boundaries), Spring AI talking to self-hosted open-weight models on the
platform team's shared in-boundary vLLM service through a per-task model-routing gateway, PostgreSQL +
pgvector (CloudNativePG cluster in the RootTrail namespace) with Flyway migrations run by a Helm hook Job, Postgres-native queue/kill-switch signalling,
OpenTelemetry instrumentation, OIDC SSO, Helm charts in `deploy/`, and an RCA evaluation harness in
`eval/`. Decisions and rejected alternatives are in [research.md](./research.md).

## Technical Context

**Language/Version**: Java 21 (backend, agents, MCP, eval harness); TypeScript 5.x strict (UI)

**Primary Dependencies**: Spring Boot 3.5.x (Web MVC, Security OAuth2 client, Session JDBC,
Actuator, Validation, JDBC/Data JDBC), Spring AI 1.1.x (OpenAI-compatible chat + embedding clients
pointed at vLLM, structured output, MCP server starter), Micrometer Tracing + OpenTelemetry OTLP
exporter, Flyway, pgvector JDBC types, fabric8 Kubernetes client, Eclipse JGit, Jackson +
networknt json-schema-validator; UI: React 19, Vite, TanStack Query + Router, openapi-typescript
generated client. Versions pinned in `api/gradle/libs.versions.toml` and `ui/pnpm-lock.yaml`.

**Storage**: PostgreSQL 16+ with `vector` (pgvector ≥ 0.7, HNSW) for all persistent data (config,
alerts, investigations, append-only trace, evidence, grades, memory embeddings, benchmark, audit,
sessions), provisioned in-cluster by the CloudNativePG operator in the RootTrail namespace (HA
cluster, scheduled backups, pgvector-enabled image; see Platform decisions). Weekly partitions for `trace_step`/`evidence_item` (1-year retention) and monthly partitions
for `audit_event` (separate audit retention, default 7 years) (R16). No other datastore.

**Testing**: JUnit 5, AssertJ, Testcontainers (PostgreSQL+pgvector, Elasticsearch, OpenSearch, k3s),
WireMock (Prometheus, vLLM, Alertmanager silences and **Mattermost**: fast, no Docker; plus one
optional Mattermost Testcontainer smoke test outside `check`), fabric8 mock server, ArchUnit (module and package boundaries, R21), jqwik
(redaction property tests); connector contract test suite (contracts/connector-spi.md); safety
test suite (Docker-based safety and integration tests run in `api` `check` in CI; no tag excludes
them); Vitest + Testing Library and Playwright for UI; RCA evaluation harness in `eval/` (R17).

**Target Platform**: Linux containers on our Kubernetes (cloud or on-prem, air-gap capable),
deployed by Helm; dev on Windows 11 (pwsh, Docker Desktop + WSL 2 - Docker still to be installed).

**Project Type**: Web service (modular monolith API + workers) with SPA web UI, Helm deployment and
an offline evaluation harness.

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

No `NEEDS CLARIFICATION` items remain: the spec clarifications (sessions 2026-12-08 and 2026-12-09)
are resolved in the spec, and all technical unknowns are resolved in [research.md](./research.md)
(R1-R22).

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

Evaluated against `.specify/memory/constitution.md` v1.1.0 (amended 2026-12-09: Principle II allows a
clearly labelled "UNVERIFIED - partial" RCA when verification could not run despite a reserved
verifier budget).

| # | Gate | Pre-design | Post-design | How the design satisfies it |
|---|---|---|---|---|
| I | Runs inside our boundary; no runtime SaaS; self-hosted models via abstraction; assets in our stores | PASS | PASS | All components in our K8s; models served by the platform team's shared in-boundary vLLM service (RootTrail is a client); Mattermost and Alertmanager self-hosted; `llm` module is the only model path (R7, ArchUnit R21); egress NetworkPolicy + base-URL CIDR validation; memory/benchmark/audit in Postgres |
| II | Every claim cites evidence; insufficient evidence first-class; confidence + adversarial verification | PASS | PASS | Citation IDs validated mechanically, uncited hypotheses dropped (R1, agent-structured-outputs); `INSUFFICIENT_EVIDENCE` outcome; VERIFY phase with distinct prompt/model route and a verifier budget reserved before GATHER (R1, R5); a refuted leader triggers one bounded re-verification of the new leader, and rank 1 of a VERIFIED RCA is always `supported`/`weakened`, else `INSUFFICIENT_EVIDENCE` (R1 "Refuted leader"); if VERIFY is still skipped (kill switch, hard deadline) the RCA is labelled "UNVERIFIED - partial", confidence capped, excluded from accuracy KPIs and benchmark accuracy (FR-037, II v1.1.0); calibrated confidence (R19) |
| III | Read-only unless policy grants; autonomy per action/service; instant revocation; policy as code | PASS | PASS | No write tools exist for investigated systems; the only write action type is the bot's chat messages to a service's configured channels (FR-006), granted per service by onboarding and posting mode, checked by a `safety.policy` Mattermost allow-list guard and audited as `EXTERNAL_CALL` `WRITE` with `approved=true` (any other write counts as an unapproved action); the `safety.policy` package validates every query intent against service scope; the acknowledgement poller only reads Alertmanager silences (`GET`, allow-listed, R20); scope and budgets are versioned config (Helm values + audited service config); kill switch revokes instantly (R11). No autonomy is granted in this feature |
| IV | Replay benchmark scores every release; no regression without waiver; KPIs computable from stored data | PASS | PASS | `eval/` harness + synthetic CI suite + in-cluster pilot suite; baseline/waiver recorded in `benchmark_run` (R17), waiver file `eval/baselines/waivers/` for the CI synthetic suite (CODEOWNERS: tech lead and product lead); **release gate**: every release candidate runs the pilot suite (our own past incidents) before promotion to the pilot environment, blocked on regression unless `benchmark_run.waiver` holds authenticated approvals from the configured tech-lead and product-lead groups, and the report is published per release (`/admin/benchmark-runs`, R17); KPI SQL over stored data + monthly snapshots (R20); auto-triage now computable from stored acknowledgement time and source per alert (FR-036) |
| V | Outcomes, grades, corrections, postmortems captured; provenance; learned artifacts reach production only through the benchmark gate; comparability check | PASS | PASS | Every investigation outcome → `incident_memory_entry` (`INVESTIGATION_OUTCOME`), grades and corrections → `GRADED_INVESTIGATION` entries superseding it (provenance, source_ref) (FR-032); one-time import (R6); **batch promotion gate** (FR-042, R22, P9): new entries are `PENDING` and not retrieved; a scheduled `MEMORY_PROMOTION` replay-benchmark run (default daily) promotes the batch to `ACTIVE` only without regression or with a recorded waiver, else `REJECTED` with a report; retrieval reads `ACTIVE` only; memory leads must be supported by current evidence (R8); learned artifacts limited to memory entries in MVP |
| VI | OTel for own telemetry; MCP for agent tools; A2A for federation; pluggable connectors | PASS (with justified deviation) | PASS (with justified deviation) | OTel via Micrometer bridge (R10); connector SPI (`connectors.spi`, isolated by ArchUnit) + chat-delivery SPI + alert-intake normaliser; tools published over MCP but invoked in-process internally (see Complexity Tracking #1); A2A not applicable (no federation in this feature) |
| VII | Read-only creds + policy; untrusted input isolation; redaction tested; immutable full audit; kill switch; budgets | PASS | PASS | All in the `safety` module, one tested package each: read-only RBAC/tokens + wire-level allow-list guard (connector-spi C7); plan-then-execute isolation + delimited data channel (R2); single redaction choke point with tests (R3); append-only hash-chained `trace_step` + `audit_event`, audit events retained 7 years by default (R10, R16, FR-035); kill switch via LISTEN/NOTIFY < 10 s, failing closed when its state cannot be confirmed (R11, FR-038); reserve-then-settle in-memory budget ledger checkpointed to the investigation row (R5); user-bound single-use Mattermost callbacks (R13, FR-039); per-service access control with a read-all auditor role (R14, FR-040); webhook allow-list, rate limit and per-service hourly cap (R4, FR-041) |
| ES-Stack | Java 21, Spring Boot 3, Spring AI; TS strict/React/Vite; Postgres+pgvector with versioned migrations; Gradle KTS wrapper + version catalog; pnpm workspace + lockfile; Helm with probes, limits, least-privilege RBAC; model per task via config | PASS | PASS | As fixed; Flyway (R9) in a Helm pre-install/pre-upgrade Job under a dedicated migration DB role, runtime role without DDL; `ui/` is a pnpm workspace; chart includes probes, limits, read-only ServiceAccount, NetworkPolicy; the migrate, import, eval, release-gate, memory-promotion, retention and sampled-audit Jobs also carry resource requests/limits, a non-root securityContext and their own least-privilege ServiceAccount (no Kubernetes API rights, `automountServiceAccountToken: false`, only the Secrets they need) |
| ES-Testing | Connector contract tests; Testcontainers; eval harness for RCA changes; safety tests every change; regression tests | PASS | PASS | Contract suite C1-C9 (`connectors` test fixtures), incl. the Alertmanager silences reader (C5/C6 N/A, connector-spi.md); Testcontainers for all infra (Docker-based safety tests run in CI `check`, never skipped by a tag); `eval` in CI; safety suite (per `safety` package) and ArchUnit boundary rules in the `api` `check` task (quickstart §3) |
| ES-Quality | Versioned, documented public interfaces; structured logs w/o secrets; static analysis; justified modules/deps | PASS | PASS | `/api/v1` OpenAPI, Connector SPI v1, Chat Delivery SPI v1, MCP tools v1, import schema v1; JSON logs via logstash encoder with redaction filter; Spotless + Error Prone + ESLint/tsc; 8 modules, each justified in the module table below (simplicity first; no longer a deviation) |
| Workflow | Spec Kit flow; ADRs for significant decisions; security review for credentials/policy/redaction/kill switch | PASS | PASS | ADRs for the decisions already made are written in Phase 1 (tasks T185), before implementation (see below); the whole `safety` module (redaction, policy, budget, kill switch, trace/audit incl. audit retention) and connector credential handling flagged for security & risk partner review; the security review also sets the final audit retention |

**Result**: Gates pass. One justified deviation (MCP in-process invocation) and the separate `eval/`
build are recorded in Complexity Tracking; the module count (8) is justified in the module table and
is no longer a deviation. No unjustified violations; no ERROR.

ADRs to write in Phase 1 (the decisions are already made): ADR-001 modular monolith, 8 modules and ArchUnit-enforced
package boundaries; ADR-002 fixed agent pipeline (plan-then-execute) vs. ReAct; ADR-003
prompt-injection isolation model; ADR-004 Postgres for queue, kill-switch signalling and append-only trace; ADR-005 Flyway; ADR-006
model routing by task role; ADR-007 Mattermost delivery and callback signing; ADR-008 retention by
partition drop and tombstones, with separate audit-event retention; ADR-009 acknowledgement sources
for the auto-triage KPI; plus ADR-010 to ADR-019 for FR-037 to FR-042 and platform decisions P1 to
P9 (see "ADR coverage of later decisions" below).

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
api/                                   # Gradle Kotlin-DSL multi-module build (8 modules), Java 21
├── settings.gradle.kts
├── gradle/libs.versions.toml          # version catalog (all dependency versions)
├── gradlew, gradlew.bat, gradle/wrapper/
├── build-logic/                       # included build: convention plugins (java, spring, test, spotless, errorprone)
├── domain/                            # entities, value types, ids, enums, Clock, errors, ports (repositories, ServiceCatalog,
│                                      # SimilarIncidentFinder, RcaPublisher, GradeRecorder, SilenceSource,
│                                      # AcknowledgementRecorder, ServiceAccessPolicy, InvestigationOutcomeSink); no Spring
├── connectors/                        # packages: spi (Connector SPI v1), prometheus, elasticsearch (ES + OpenSearch),
│   │                                  # kubernetes (fabric8, read-only), git (JGit mirror, read-only),
│   │                                  # alertsource (read-only Alertmanager silences reader for acknowledgements, R20)
│   └── src/testFixtures/              # ConnectorContractTest + fixture (recorded-evidence connector; eval/tests only, never in the app jar)
├── safety/                            # the safety boundary; one package each, each with its own tests:
│                                      # redaction (pipeline, detectors, pseudonymiser, RedactingConnector; R3)
│                                      # policy (scope validation, read-only guard, PolicyEnforcingConnector; R2, R15)
│                                      # budget (BudgetLedger; R5), killswitch (KillSwitchState, LISTEN/NOTIFY; R11)
│                                      # trace (append-only TraceStep + AuditEvent stores, hash chain, OTel helpers,
│                                      #   TraceRetentionPurger: the only code that purges trace/evidence/audit; R10, R16)
├── llm/                               # ModelGateway/EmbeddingGateway, per-task routing profiles, Spring AI OpenAI-compatible clients (R7)
├── investigation/                     # packages: intake (Alertmanager/Grafana normalisers, routing rules), correlation (dedup; R4),
│                                      # queue (worker, leases; R12), pipeline (state machine R1, prompts/, schemas/, tool
│                                      # definitions, RCA rendering), catalog (service onboarding, posting mode, audited changes;
│                                      # FR-022, FR-034), ack (first human acknowledgement; FR-036, R20)
├── knowledge/                         # packages: memory (embeddings, similar-incident retrieval of ACTIVE entries, promotion
│                                      # batches and decisions; R8, R22), importer (historical import; R6),
│                                      # grading (grades, history), kpi (KPI queries, monthly snapshots; R20)
├── delivery/                          # packages: spi (Chat Delivery SPI v1), mattermost (posting, callbacks, retries, reminders; R13)
└── app/                               # Spring Boot main + wiring, REST controllers (incl. webhook and Mattermost callback endpoints),
    │                                  # security (OIDC BFF, roles, ServiceAccessPolicy implementation), MCP server endpoint,
    │                                  # all Flyway migrations (src/main/resources/db/migration; run only by the migration Job, R9),
    │                                  # retention job (scheduling; trace/evidence/audit purges via safety.trace), Actuator
    └── src/test/…                     # ArchUnit boundary rules (R21), Testcontainers end-to-end + safety suites

ui/                                    # pnpm workspace (React + Vite + TypeScript strict)
├── pnpm-workspace.yaml
├── apps/web/                          # SPA: investigations list/detail/trace, grading, KPIs, services, kill switch, audit, imports
│   ├── src/{routes,components,features,lib}/
│   └── tests/{unit (Vitest), e2e (Playwright)}/
└── packages/api-client/               # TypeScript client generated from contracts/openapi.yaml (openapi-typescript)

deploy/
├── charts/roottrail/                  # roottrail-app Deployment (+ worker settings), ui Deployment (nginx),
│                                      # migration Job roottrail-migrate (Flyway, pre-install/pre-upgrade hook, migration role),
│                                      # CNPG Cluster roottrail-db (pgvector image, managed roles, ScheduledBackup),
│                                      # retention CronJob, import Job, eval Job, release-gate hook Job, memory-promotion CronJob (each with
│                                      # limits and a least-privilege ServiceAccount), NetworkPolicies, read-only RBAC, Secrets refs,
│                                      # public Ingress (UI, /api, /oauth2) + internal Ingress (/mcp only),
│                                      # ServiceMonitor, values-local.yaml / values-pilot.yaml; no vLLM (platform-owned)
└── local/                             # compose.yaml for dev stack (postgres, keycloak, mattermost, prometheus, opensearch,
                                       # alertmanager, demo app, otel-collector, optional vllm-cpu) + faults/ scripts

eval/                                  # separate Gradle build (composite: includeBuild("../api"))
├── harness/                           # replay runner, scorers, baseline compare + waiver check, report writer, pilot and
│                                      # memory-promotion suites (R17, R22)
├── cases/synthetic/                   # committed synthetic benchmark cases + injection corpus + sample import bundle
└── baselines/                         # per-release baseline metrics + waivers/<release>.yaml (pilot suite results live in Postgres)
```

**Structure Decision**: Monorepo with four top-level areas as fixed by the brief: `api/` (one
deployable Spring Boot app built from 8 Gradle modules), `ui/` (pnpm workspace), `deploy/` (Helm +
local stack) and `eval/` (benchmark harness, separate composite build). The backend is a **modular
monolith**: one deployable keeps operations simple for a 3-5 service pilot. Gradle modules give the
compile-time direction; package boundaries inside modules are enforced by ArchUnit tests in `check`
(research R21), which replaces the isolation the previous 18-module layout gave: vendor code stays
out of the core (Principle VI) and the security-critical code is one module, `safety`, whose
packages (`redaction`, `policy`, `budget`, `killswitch`, `trace`) each keep their own tests for
focused review. Dependency direction (Gradle, no cycles): `app → all`;
`investigation → {llm, safety, connectors (spi only), domain}`; `knowledge → {llm, safety, domain}`;
`delivery → {safety, domain}`; `llm → {safety, domain}`; `safety → {connectors (spi only), domain}`;
`connectors → domain`. Nothing but `app` depends on `app`: per-service access control is the `domain` port
`ServiceAccessPolicy`, implemented in `app.security` and used by `investigation`, `knowledge` and
`delivery` (ArchUnit rule 7, R21). `investigation` and `knowledge` are peers that meet only through `domain` ports; connector
implementations and `delivery.mattermost` are referenced only by `app` wiring (ArchUnit): `app`
creates the connector implementation beans and wraps each in the `safety` decorators (redaction,
tracing, policy guard incl. budget and kill switch), which themselves see only `connectors.spi`.

### Module justification (Engineering Standards: "new modules MUST be justified")

| Module | Responsibility | Why it is a separate module |
|---|---|---|
| domain | Entities, value types, ports | No framework or vendor deps at compile time; every module depends on it, so it breaks cycles |
| connectors | Connector SPI + Prometheus, ES/OpenSearch, Kubernetes, Git, Alertmanager-silences packages; fixture + contract tests in `testFixtures` | Vendor client libraries stay out of the core (VI); contract suite targets the clean `spi` package; `testFixtures` keeps the fixture connector off the production classpath while `eval/` reuses it |
| safety | Redaction, policy/read-only guard, budgets, kill switch, append-only trace and audit | The safety boundary (VII): one module for security-and-risk review (Workflow), with a test suite per package |
| llm | Model gateway and per-task routing | The model abstraction the constitution requires (I); confines Spring AI model clients |
| investigation | Intake, dedup/correlation, queue, pipeline state machine, service catalog, acknowledgement tracking | Core workflow; compiles without vendor or chat code |
| knowledge | Incident memory, historical import, grading, KPIs | Learning loop (IV, V); reused by `eval/`; independent of the pipeline |
| delivery | Chat Delivery SPI + Mattermost | Chat-delivery interface required by FR-020 so Slack/Teams can be added later |
| app | Spring Boot wiring, REST, security/OIDC, MCP endpoint, all Flyway migration scripts (run by the Helm migration Job, not at app start), retention job | Composition root; the only place connector implementations are referenced, created and wrapped in the `safety` decorators |

## Phase 0: Research (complete)

See [research.md](./research.md). Resolved: agent loop (R1), prompt-injection isolation (R2),
redaction (R3), alert fingerprint and correlation (R4), budget enforcement (R5), historical import
format (R6), model routing (R7), embeddings and retrieval (R8), migration tool = Flyway (R9),
immutable trace + OTel (R10), kill switch (R11), queue (R12), Mattermost delivery (R13), auth (R14),
connectors + contract tests (R15), retention incl. separate audit retention (R16), evaluation harness
(R17), MCP usage (R18), confidence calibration (R19), KPI computation incl. acknowledgement sources
(R20), backend module layout and ArchUnit boundaries (R21), incident-memory promotion gate (R22).

## Phase 1: Design (complete)

- **Data model**: [data-model.md](./data-model.md). Entities: Service, ServiceDataSource,
  AlertRoutingRule, KillSwitch, Investigation (state machine), Alert (with first human
  acknowledgement time and source), TraceStep, EvidenceItem, Hypothesis, HypothesisCitation,
  SimilarIncidentLink, RcaReport, DeliveryAttempt, Grade, IncidentMemoryEntry (promotion status),
  MemoryPromotionBatch, ImportRun, HistoricalIncident, BenchmarkCase, BenchmarkRun/Result,
  AuditEvent (own retention), CallbackNonce, KpiSnapshot.
- **Contracts**: [contracts/](./contracts/) - REST `/api/v1` OpenAPI (intake webhooks,
  investigations/trace/evidence, grades/acknowledge, alerts, queue, KPIs, services/posting mode,
  kill switch, audit events, admin imports, memory promotion batches and waivers, Mattermost
  action/dialog callbacks, me); Connector SPI v1 (incl. the read-only Alertmanager silences
  allow-list and its contract-test coverage); Chat Delivery SPI v1; agent structured
  outputs; MCP tools; historical import schema v1.
- **Quickstart**: [quickstart.md](./quickstart.md) - prerequisites (incl. Docker, not yet installed),
  local stack, CI gates and validation scenarios V1-V19 mapped to stories/FRs.
- **Agent context update**: this Spec Kit version's `/speckit-plan` skill defines no agent-context
  update step and the repo has no `update-agent-context` script, so none was run.

### Post-design Constitution Check

Re-evaluated after Phase 1 (column "Post-design" above) and again after the product owner's
2026-12-09 decisions (8 backend modules with ArchUnit boundaries, acknowledgement definition for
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
waiver, IV), so row V is PASS without a deviation. All gates PASS. Remaining deviations:
Complexity Tracking #1-#2.

## Platform, deployment and scope decisions (product owner, 2026-12-09)

P1-P5 change no functional requirement (FR-019 "inference within our environment" still holds), so
they are recorded only here; P5 adds a backup note to FR-026/SC-011. P6-P9 are also recorded as
spec clarifications (session 2026-12-09) because they change scope or add requirements
(FR-037 to FR-042).

| # | Decision | Consequences in this plan |
|---|---|---|
| P1 | **PostgreSQL + pgvector is provisioned in-cluster by the CloudNativePG (CNPG) operator** in the RootTrail namespace: HA cluster (1 primary + 2 replicas), scheduled backups, pgvector-enabled image | The chart contains a CNPG `Cluster` (`roottrail-db`) and `ScheduledBackup`; the operator itself is a cluster prerequisite. The DB roles `roottrail_migrator` (DDL, schema owner, used only by the migration Job), `roottrail_app` (runtime, DML only, no DDL) and `roottrail_retention` (partition drop/purge) are CNPG managed roles with credentials in CNPG-generated Secrets (R9, R10, R16) |
| P2 | **vLLM is owned and run by the platform team** as a shared in-boundary inference service | RootTrail is a client: per-role model profiles (R7) point at the platform service with RootTrail-specific API keys and per-role quotas. The RootTrail chart ships no vLLM and no GPU workloads. GPU sizing and serving capacity are a platform-team dependency (risk 5) |
| P3 | **`/mcp` is exposed only through an internal Ingress** (no internet exposure) | A separate internal Ingress routes only `/mcp`; the public Ingress does not route it. Clients present an OIDC access token from the org IdP carrying the operator role (R14, R18, contracts/mcp-tools.md) |
| P4 | **Migrations run only in a Helm pre-install/pre-upgrade hook Job** (`roottrail-migrate`, the app image in migrate-only mode), never at app start; all scripts in `api/app/src/main/resources/db/migration` | Replicas start with Flyway disabled and only validate the schema version; the runtime role has no DDL rights (R9) |
| P5 | **Backup retention is 35 days**: CNPG base backups plus the WAL archive (PITR window) | Purged content persists in backups for at most 35 days after the 1-year purge (spec FR-026, SC-011; R10, R16). A point-in-time restore re-runs `RetentionJob` before serving traffic |
| P6 | **ServiceNow stays out of scope for 001**; it becomes the planned follow-on feature **002** (ServiceNow INC read as an alert source, RCA posted as a work note, read-only otherwise), targeted to land before pilot week 13 | Dependency: 002 builds on this feature's alert-intake normaliser (FR-002) and the `ChatDelivery`-style delivery SPI pattern; 001 must keep both interfaces stable. The 002 work-note write is the first write to an *investigated* (ITSM) system and needs its own policy grant (Principle III) and security review; in 001 the only write is the approved chat-message action type (FR-006), policy-checked and audited. 002 is not specified here |
| P7 | **Security hardening is in the MVP** (spec FR-038 to FR-041): fail-closed kill switch, anti-replay user-bound Mattermost callbacks, per-service access control with an auditor role, webhook allow-list, rate limit and per-service hourly cap | Research R4, R11, R13, R14; data-model `service.owning_groups`, `service.max_investigations_per_hour`, `alert.intake_disposition=CAPPED`, `callback_nonce`; openapi auth notes; audit actions `CALLBACK_REJECTED` (Mattermost) and `WEBHOOK_AUTH_REJECTED` (intake) |
| P8 | **Verifier budget reserved; unverified RCAs labelled** (spec FR-037, constitution v1.1.0) | Research R1, R5, R17, R19, R20; data-model `investigation.verification_status`, `excluded_from_accuracy` |
| P9 | **Batch promotion gate for incident memory** (spec FR-042, constitution Principle V; also a spec clarification) | Research R22; data-model `incident_memory_entry.status`/`promotion_batch_id`/`promoted_at`/`supersedes_entry_id`, `memory_promotion_batch`, `benchmark_run.suite=MEMORY_PROMOTION`; Helm CronJob `roottrail-memory-promotion` running the `eval/` harness (default daily); openapi `/admin/memory-batches` incl. waiver; audit action `MEMORY_PROMOTION_DECIDED`; similar-incident leads may lag by about one cycle |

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
    and an IdP group claim in the token; missing groups block onboarding (`owning_groups` required).
12. **Encryption at rest and TLS in transit (security open item S2)**: not yet decided. Open
    questions: TLS for every in-cluster hop (Ingress → app, app → CNPG Postgres, app → platform vLLM,
    app → connectors, Mattermost, OTel Collector) or a service mesh; encryption at rest for the CNPG
    volumes (storage-class/KMS) and for the backup object store; key ownership and rotation. To be
    settled at the week-1 security sign-off; a placeholder task (tasks T190a) implements the
    outcome and is blocked until then.
13. **Similar-incident lag** - **DECIDED (product owner, 2026-12-09, P9)**: new memory entries are
    retrieved only after the next promotion run, so leads lag grades and imports by up to about one
    benchmark cycle (default daily). A regressing batch stays out of retrieval until a waiver.

### Decided defaults (product owner, 2026-12-09; configurable, tuned in shadow mode)

| Default | Value | Config key / field | Requirement | Research |
|---|---|---|---|---|
| Hourly investigation cap per service | 20 started investigations per rolling hour | `service.max_investigations_per_hour` (API `maxInvestigationsPerHour`) | FR-041 | R4 |
| Webhook rate limit per alert source | 10 requests/s (token bucket, burst 50) | `roottrail.alert-sources.<name>.rate-limit` | FR-041 | R4 |
| Confidence cap for "UNVERIFIED - partial" RCAs | 0.49 (band at most LOW) | `roottrail.verification.unverified-confidence-cap` | FR-037 | R19 |
| Kill-switch fail-closed staleness limit | 6 s (must be < 10 s, FR-017) | `roottrail.kill-switch.max-staleness` | FR-038 | R11 |
| Verifier reserve | 90 s wall clock + 12,000 tokens (+ the verifier's falsification tool calls) | `roottrail.budget.verifier-reserve.{seconds,tokens}`; copied into `investigation.budget_snapshot` | FR-037 | R5 |
| Memory promotion run | daily (cron `0 0 2 * * *`), regression tolerance 0.0 | `roottrail.memory.promotion.{schedule,tolerance}` | FR-042 | R22 |

### Tracked follow-ups (decided, not open risks)

- **FU-1 Shared webhook rate limit before scale-out** (product owner, 2026-12-09): the per-source
  rate limit (FR-041) is in memory per replica for the pilot, so the effective limit is
  `rate-limit × replicas`. Before RootTrail scales out beyond the pilot replica count, move it to a
  shared Postgres-backed limit (R4). Owner: tech lead; trigger: any increase of app replicas beyond
  the pilot values or onboarding beyond the pilot services.

### ADR coverage of later decisions (FR-037 to FR-042, P1 to P9)

In addition to ADR-001 to ADR-009 above, the following ADRs record the 2026-12-09 decisions:

| ADR | Decision | Covers |
|---|---|---|
| ADR-010 | PostgreSQL + pgvector as an in-namespace CloudNativePG cluster, CNPG-managed roles (migrator, app, retention); migrations only in the Helm hook Job | P1, P4 (extends ADR-005) |
| ADR-011 | Platform-owned shared vLLM; RootTrail is a client with per-role profiles, API keys and quotas; no vLLM in the chart | P2 (extends ADR-006) |
| ADR-012 | `/mcp` only on an internal Ingress with OIDC bearer tokens (operator role) | P3, R18 |
| ADR-013 | Backup retention 35 days (base backups + WAL/PITR) and re-running `RetentionJob` after restores | P5, FR-026, SC-011 (extends ADR-008) |
| ADR-014 | Verifier reserve before GATHER; "UNVERIFIED - partial" label, confidence cap, KPI/benchmark exclusion | P8, FR-037, constitution II v1.1.0 |
| ADR-015 | Fail-closed kill switch with a staleness limit | P7, FR-038 (extends ADR-004) |
| ADR-016 | User-bound, single-use Mattermost callbacks; two-click Acknowledge/Useful/Not useful | P7, FR-039 (extends ADR-007) |
| ADR-017 | Per-service access control from SSO owning groups; read-all auditor role | P7, FR-040, FR-027 |
| ADR-018 | Intake hardening: source allow-list, per-source rate limit (per replica, FU-1), per-service hourly cap with `CAPPED` | P7, FR-041 |
| ADR-019 | Batch promotion gate for incident memory: `PENDING` → scheduled `MEMORY_PROMOTION` benchmark → `ACTIVE`/`REJECTED`, waiver, retrieval of `ACTIVE` only | P9, FR-042, constitution IV and V |
| - | ServiceNow deferred to feature 002 | P6: scope decision recorded as a spec clarification; no ADR |

## Complexity Tracking

> **Fill ONLY if Constitution Check has violations that must be justified**

| Violation | Why Needed | Simpler Alternative Rejected Because |
|-----------|------------|-------------------------------------|
| #1 Principle VI: internal pipeline invokes the MCP-defined tools in-process instead of through an MCP client | Keeps the planner → policy → executor boundary deterministic and inside one transaction/trace; avoids a network self-loop inside the 8-min budget. Tools are still defined once and published over MCP (`/mcp`) with identical policy/redaction/budget enforcement, so other agents consume them via MCP | Self-MCP-client adds latency and a failure mode without adding safety (same policy path); no MCP at all would violate Principle VI for external consumers |
| #2 `eval/` is a separate Gradle build (composite) rather than an `api/` module | Benchmark harness and its case data have a different lifecycle (scheduled in-cluster runs, internal data) and must never ship in the app image | An `api/` module risks benchmark code on the production classpath; the fixture connector it uses comes from the `connectors` module's `testFixtures`, never the main jar |

The former deviation "~18 Gradle modules in `api/`" was removed on 2026-12-09: the backend now has 8
modules (see module justification table and research R21), with package boundaries enforced by
ArchUnit instead of extra modules.
