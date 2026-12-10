# Architecture Decision Records

This directory records the significant architectural decisions of RootTrail, as the constitution's
Development Workflow requires ("Significant architectural decisions MUST be recorded as ADRs").
ADR-001 to ADR-025 record decisions already made for feature `001-investigate-mvp`; the source of
each decision is the [plan](../../specs/001-investigate-mvp/plan.md), its
[research record](../../specs/001-investigate-mvp/research.md) (R1-R26) and the
[spec](../../specs/001-investigate-mvp/spec.md) clarifications.

New ADRs start from [0000-template.md](0000-template.md), take the next free number and are named
`NNNN-kebab-title.md`. An accepted ADR is not rewritten; a later decision gets a new ADR that
extends or supersedes it, and the relation is noted in both.

## Index

| ADR | Title | Status | Date | Covers |
|---|---|---|---|---|
| [ADR-001](0001-modular-monolith-8-packages.md) | Modular monolith with 8 workspace packages, run as an API and a worker process | Accepted | 2026-12-09 | Spec clarification 2026-12-09, R21, R25, R12 (technology superseded by ADR-022) |
| [ADR-002](0002-fixed-agent-pipeline-plan-then-execute.md) | Fixed agent pipeline (plan-then-execute) instead of a ReAct loop | Accepted | 2026-12-09 | R1, P12, FR-010 to FR-014, FR-016, FR-037; Principle II |
| [ADR-003](0003-prompt-injection-isolation.md) | Prompt-injection isolation model | Accepted | 2026-12-09 | R2, FR-006, FR-008; Principle VII |
| [ADR-004](0004-postgres-queue-kill-switch-signalling-trace.md) | PostgreSQL for the work queue, kill-switch signalling and the append-only trace | Accepted | 2026-12-09 | R10, R11, R12, FR-017, FR-018, FR-026; Principle VII |
| [ADR-005](0005-alembic-migrations.md) | Alembic versioned migrations with plain SQL | Accepted | 2026-12-09 | R9; Engineering Standards (technology superseded by ADR-022) |
| [ADR-006](0006-model-routing-by-task-role.md) | Model abstraction with routing by task role | Accepted | 2026-12-09 | R7, FR-019; Principle I (technology superseded by ADR-022) |
| [ADR-007](0007-mattermost-delivery-and-callback-signing.md) | Mattermost delivery behind a chat-delivery SPI, with signed callback context | Accepted | 2026-12-09 | R13, FR-006, FR-020 to FR-023, FR-028, FR-029 |
| [ADR-008](0008-retention-partition-drop-and-tombstones.md) | Retention by partition drop and tombstones, with separate audit-event retention | Accepted | 2026-12-09 | R16, R10, FR-026, FR-035, SC-011 |
| [ADR-009](0009-acknowledgement-sources-for-auto-triage.md) | Acknowledgement sources for the auto-triage KPI | Accepted | 2026-12-09 | R20, FR-031, FR-036, SC-002 |
| [ADR-010](0010-cloudnativepg-postgres-and-migration-hook-job.md) | In-namespace CloudNativePG Postgres; migrations only in the Helm hook Job | Accepted | 2026-12-09 | P1, P4, R9 (extends ADR-005) |
| [ADR-011](0011-platform-owned-shared-vllm.md) | Platform-owned shared vLLM; RootTrail is a client | Accepted | 2026-12-09 | P2, R7, FR-019 (extends ADR-006) |
| [ADR-012](0012-mcp-internal-ingress-oidc.md) | `/mcp` only on an internal Ingress with OIDC bearer tokens (operator role) | Accepted | 2026-12-09 | P3, R18, R14; Principle VI |
| [ADR-013](0013-backup-retention-35-days.md) | Backup retention of 35 days and re-running the retention purge after restores | Accepted | 2026-12-09 | P5, FR-026, SC-011 (extends ADR-008) |
| [ADR-014](0014-verifier-reserve-and-unverified-label.md) | Verifier reserve before GATHER; "UNVERIFIED - partial" label and confidence cap | Accepted | 2026-12-09 | P8, P12, FR-013, FR-016, FR-037; Principle II v1.1.0 |
| [ADR-015](0015-fail-closed-kill-switch.md) | Fail-closed kill switch with a staleness limit | Accepted | 2026-12-09 | P7, FR-038, FR-017, R11 (extends ADR-004) |
| [ADR-016](0016-user-bound-single-use-callbacks.md) | User-bound, single-use Mattermost callbacks; two-click Acknowledge and rating | Accepted | 2026-12-09 | P7, FR-039, FR-036, R13 (extends ADR-007) |
| [ADR-017](0017-per-service-access-control.md) | Per-service access control from SSO owning groups; read-all auditor role | Accepted | 2026-12-09 | P7, FR-040, FR-027, R14 (P17 naming noted) |
| [ADR-018](0018-intake-hardening.md) | Intake hardening: source allow-list, per-source rate limit, per-service hourly cap | Accepted | 2026-12-09 | P7, FR-041, R4, FU-1 |
| [ADR-019](0019-memory-batch-promotion-gate.md) | Batch promotion gate for incident memory | Accepted | 2026-12-09 | P9, FR-042, R22; Principles IV and V |
| [ADR-020](0020-postmortems-attached-when-grading.md) | Post-launch postmortems attached when grading | Accepted | 2026-12-10 | P10, FR-043, R23; Principle V (extends ADR-019) |
| [ADR-021](0021-shadow-to-assist-accuracy-gate.md) | Shadow to assist accuracy gate from stored grades | Accepted | 2026-12-10 | P11, FR-044, FR-022, R24; Principle III |
| [ADR-022](0022-python-backend.md) | Python backend (Python 3.13 uv workspace, FastAPI, Pydantic AI) | Accepted | 2026-12-10 | P13, R25; constitution v1.2.0 (supersedes the technology parts of ADR-001, ADR-005, ADR-006) |
| [ADR-023](0023-dual-approval-assist-gate-waiver.md) | Dual-approval assist-gate waiver | Accepted | 2026-12-10 | P14, P19, FR-045, R24; Principle III v1.3.0 (extends ADR-021) |
| [ADR-024](0024-worker-executed-mcp-and-credential-free-api.md) | MCP tool calls executed by the worker; API without connector or model credentials | Accepted | 2026-12-10 | P15, P18, R13, R18 (extends ADR-012) |
| [ADR-025](0025-content-audit-cronjob.md) | Sampled content audit as a separate CronJob with a SELECT-only role | Accepted | 2026-12-10 | P16, R26, SC-007, SC-012 |

## Decisions without an ADR

| Decision | Where it is recorded |
|---|---|
| P6: ServiceNow deferred to feature 002 | Spec clarification (scope decision); no ADR |
| P12: minimum budgets and refuted-leader re-verification | Confirmed defaults recorded in ADR-002 and ADR-014 |
| P17: auth endpoint and cookie renames (`/auth/*`, `roottrail_session`) | Research R14 and the OpenAPI contract; noted in ADR-017 |

## Relations

- ADR-022 supersedes the technology parts of ADR-001, ADR-005 and ADR-006.
- ADR-010 extends ADR-005; ADR-011 extends ADR-006; ADR-013 extends ADR-008; ADR-015 extends
  ADR-004; ADR-016 extends ADR-007; ADR-020 extends ADR-019; ADR-023 extends ADR-021; ADR-024
  extends ADR-012.

## References

- [plan.md, Constitution Check and ADR list](../../specs/001-investigate-mvp/plan.md#constitution-check)
- [plan.md, ADR coverage of later decisions](../../specs/001-investigate-mvp/plan.md#adr-coverage-of-later-decisions-fr-037-to-fr-045-p1-to-p19)
- [Constitution, Development Workflow](../../.specify/memory/constitution.md#development-workflow)
