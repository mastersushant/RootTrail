# Specification Quality Checklist: RootTrail Investigate MVP

**Purpose**: Validate specification completeness and quality before proceeding to planning
**Created**: 2026-12-08
**Feature**: [spec.md](../spec.md)

## Content Quality

- [x] No implementation details (languages, frameworks, APIs)
- [x] Focused on user value and business needs
- [x] Written for non-technical stakeholders
- [x] All mandatory sections completed

## Requirement Completeness

- [x] No [NEEDS CLARIFICATION] markers remain
- [x] Requirements are testable and unambiguous
- [x] Success criteria are measurable
- [x] Success criteria are technology-agnostic (no implementation details)
- [x] All acceptance scenarios are defined
- [x] Edge cases are identified
- [x] Scope is clearly bounded
- [x] Dependencies and assumptions identified

## Feature Readiness

- [x] All functional requirements have clear acceptance criteria
- [x] User scenarios cover primary flows
- [x] Feature meets measurable outcomes defined in Success Criteria
- [x] No implementation details leak into specification

## Notes

- Validation iteration 1 (2026-12-08): all items pass except the open clarification markers.
- Named integrations (Alertmanager, Grafana, Prometheus, Elasticsearch/OpenSearch, Kubernetes, Git,
  Mattermost) are product scope chosen by the requester and product owner, not implementation
  choices; no languages, frameworks, storage or model-serving technologies appear in the spec.
- Validation iteration 2 (2026-12-08, after clarification session 2026-12-08): all items pass. The
  3 former [NEEDS CLARIFICATION] markers were resolved by the product owner and recorded under
  `## Clarifications`:
  - FR-020: Mattermost (self-hosted) is the only chat platform at MVP, behind a chat-delivery
    interface; Slack and Teams moved to the out-of-scope list
  - FR-026: 1-year retention for traces, evidence, grades and RCAs, then purge; derived incident
    memory entries may be kept longer (SC-011)
  - FR-033: one-time, redacted import of past resolved incidents and postmortems seeds incident
    memory and the replay benchmark (US6 scenarios 3-4, SC-012)
- All Assumptions confirmed by the product owner as defaults tunable during shadow mode.
- Spec is ready for `/speckit-plan`.
- Validation iteration 3 (2026-12-09, after clarification session 2026-12-09): all items pass.
  - SC-002 / FR-036: first human acknowledgement defined as the earliest of an Alertmanager silence,
    the Mattermost Acknowledge button, or any human action on the investigation in RootTrail
  - FR-035 (new) and FR-026: audit events retained separately (configurable, default 7 years, final
    value from the security review); traces, evidence, grades and RCAs still purged after 1 year
    (SC-011 updated)
  - Backend module collapse (about 8 modules) is a plan-level decision; no requirement changed
- Validation iteration 4 (2026-12-09, after the later 2026-12-09 decisions): all items pass.
  New requirements, each testable and mapped to acceptance scenarios and quickstart validations:
  - FR-037 verifier reserve and "UNVERIFIED - partial" label with capped confidence and KPI
    exclusion (US1-7, edge case, SC-003; constitution II v1.1.0; quickstart V14)
  - FR-038 fail-closed kill switch (US7-4, edge case; quickstart V15)
  - FR-039 user-bound, single-use Mattermost callbacks; two-click Acknowledge/Useful/Not useful
    accepted (US7-5, edge case; quickstart V16)
  - FR-040 per-service access control from SSO owning groups and a read-all auditor role, amending
    FR-027 (US7-6; quickstart V17)
  - FR-041 webhook allow-list, per-source rate limit, per-service hourly cap with "capped" status,
    audited authentication failures (US7-7, edge cases; quickstart V18)
  - Defaults accepted as configurable and tuned in shadow mode: cap 20/h per service, 10 req/s per
    source, unverified confidence cap 0.49, fail-closed staleness 6 s, verifier reserve 90 s + 12k
    tokens (Clarifications; values live in plan/research/data-model, not as requirements)
  - Per-replica in-memory rate limiting accepted for the pilot; shared limit before scale-out is a
    tracked follow-up (plan FU-1), not an open question
  Plan-level platform decisions, recorded in plan.md (P1-P8) and ADR-010 to ADR-018; no
  implementation detail added to the spec beyond the FR-026/SC-011 backup bound:
  - P1 CloudNativePG cluster for PostgreSQL + pgvector; P2 platform-owned shared vLLM; P3 `/mcp`
    only on an internal Ingress; P4 migrations only in a Helm hook Job; P5 35-day backup
    retention (reflected in FR-026 and SC-011 as "backups expire within 35 days"); P6 ServiceNow
    deferred to feature 002 (spec clarification, Assumptions out-of-scope list); P7 security
    hardening (FR-038 to FR-041); P8 unverified partial RCAs (FR-037)
- Spec is ready for `/speckit-tasks`.
- Validation iteration 5 (2026-12-09, after `/speckit-analyze` of the 190-task plan): all items pass.
  - FR-042 (new, product owner decision, clarification session 2026-12-09): batch promotion gate
    for incident memory to honour constitution Principle V. New and changed entries are pending and
    not retrieved; a scheduled replay-benchmark run (default daily) promotes a batch only without
    regression or with a recorded tech-lead and product-lead waiver; regressing batches are
    rejected with a report; retrieval reads active entries only; leads may lag by about one cycle.
    Testable through US6 scenario 5, a new edge case and quickstart V19; FR-015, FR-032, FR-033
    and FR-035 reference it; Key Entities gain the promotion status and Memory Promotion Batch
  - FR-037 reworded: the "UNVERIFIED - partial" label appears wherever the RCA is shown
    (kill-switch-halted RCAs are web-UI only, never posted)
  - FR-036 is the canonical acknowledgement definition (SC-002, Assumptions and the Acknowledgement
    entity now reference it); FR-041 is canonical for intake hardening (edge cases reference it)
  - Terminology note disambiguates "partially correct" (grade), "partial (budget)" (outcome) and
    "UNVERIFIED - partial" (label)
  - New edge case: Alertmanager re-sends do not open duplicate investigations (FR-004)
  Plan and artifact changes without requirement impact: P9/ADR-019 and research R22 (promotion
  gate); separate audit action `WEBHOOK_AUTH_REJECTED` for intake failures (`CALLBACK_REJECTED`
  stays Mattermost-only); `ServiceAccessPolicy` as a `domain` port; retention purges of trace,
  evidence and audit only through `safety.trace`; CNPG topology 1 primary + 2 replicas in plan and
  HLD; Mattermost tests on WireMock with one optional Testcontainer smoke test; Docker-based tests
  always run in CI `check`; Job hardening (limits, least-privilege ServiceAccounts); CI waiver file
  for the synthetic suite; silences reader contract coverage (C5/C6 documented N/A).
- Validation iteration 6 (2026-12-09, after the first analysis re-run): all items pass. Constitution
  alignment changes, recorded as an analysis follow-up and confirmed by the product owner on
  2026-12-10 (spec clarification session 2026-12-10):
  FR-006/SC-005 now allow exactly one approved write action type (RootTrail bot chat messages to a
  service's configured channels, policy-checked and audited) and measure "zero unapproved
  actions"; FR-032 captures every investigation outcome in memory (Principle V), with only entries
  that have a known actual cause retrievable; FR-013 applies the threshold before the FR-037 cap;
  FR-042 waivers need authenticated approvals from both the tech lead and the product lead;
  Assumptions name the platform-operator and approver groups.
- Validation iteration 7 (2026-12-09, after the second analysis re-run): all items pass. FR-006
  includes the grade-reminder DM to the investigation's resolver in the approved chat action type;
  FR-035/FR-041 allow de-duplicated webhook-rejection audit events (429s in metrics only); grade
  reminders without a resolver reply in the RCA's own thread (never the incident channel for a
  shadow-mode service). Plan-level: a refuted leader triggers one bounded re-verification and a
  VERIFIED RCA never reports an unverified rank 1 (Principle II, research R1).
- Validation iteration 8 (2026-12-10, product-owner decisions): all items pass. The approved
  chat-message write type and "every outcome in memory" are confirmed (no longer pending); FR-043
  (postmortem attached when grading, redacted, link never fetched, through the FR-042 gate) and
  FR-044 (shadow → assist accuracy gate of ≥ 50% top-1 over ≥ 20 graded shadow-mode RCAs plus an
  audited operator reason; ASSIST → SHADOW always allowed) added with US3-5, US4-3/4 and US6-6;
  minimum budgets (180 s / 30,000 tokens) and the refuted-leader re-verification confirmed
  (FR-016, FR-013); measurement definitions for SC-004 and SC-009; edge cases for malformed
  authenticated webhooks, the refused assist switch and postmortem content.
- Validation iteration 9 (2026-12-10, backend language switch Java → Python, product-owner
  decision; plan P13, research R25, constitution v1.2.0): all items pass. The spec needed no change
  beyond a clarification confirming it stays technology-agnostic (no implementation details,
  frameworks or languages appear in requirements, scenarios or success criteria; re-checked with a
  search for stack terms). Plan, research, data model, contracts, quickstart and tasks were
  rewritten for the Python stack (uv workspace `backend/packages/*`, FastAPI, Pydantic AI, SQLAlchemy
  + Alembic, import-linter, `roottrail-api` and `roottrail-worker` processes); requirement coverage
  and acceptance scenarios are unchanged.
- Validation iteration 10 (2026-12-10, later product-owner decisions; plan P14-P19, constitution
  v1.3.0): all items pass. FR-045 (dual-approval assist-gate waiver) with US4-5/6 and edge cases;
  its validity is bounded (1-365 days, default 90) and a half-approved waiver is cancelled after 7
  days (configurable), audited (FR-035); constitution Principle III now names this kind of
  time-limited, dual-approval, audited waiver explicitly. The deployment decisions (MCP execution in
  the worker, content-audit job, auth renames, the API's narrow Mattermost egress for the three
  callback follow-ups) are plan-level and recorded as clarifications that change no requirement.
- Spec is ready for `/speckit-implement` once the analysis re-run shows no CRITICAL or HIGH issues.
