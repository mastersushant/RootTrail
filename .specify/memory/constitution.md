<!--
Sync Impact Report
- Version change: 1.2.0 -> 1.3.0 (MINOR: materially expanded guidance in Principle III; no
  principle added, removed or redefined)
- Amended 2026-12-10 (product owner decision, feature 001-investigate-mvp, FR-045, plan P14/P19):
  - III. Humans Set Policy, Agents Do Toil: added an explicit rule that an autonomy gate (such as
    the shadow -> assist accuracy gate) may be bypassed only by a time-limited, dual-approval
    (tech lead + product lead) waiver, recorded with a reason, audited and expiring automatically,
    with measured accuracy still recorded and the grant still instantly revocable. Previously the
    assist-gate waiver relied on Principle IV's release waiver by analogy.
  - Principles I, II, IV-VII and Engineering Standards unchanged.
- Templates: .specify/templates/* not modified; plan-template "Constitution Check" Principle III
  gate now includes the autonomy-gate waiver rule.
- Dependent artifacts updated: specs/001-investigate-mvp/spec.md (clarification session
  2026-12-10, FR-045), plan.md (Constitution Check III, P14, P19), research.md (R24),
  data-model.md (AssistGateWaiver), contracts/openapi.yaml, tasks.md, docs/hld/HLD.md, README.md.
- Follow-up TODOs: none

Previous report (1.2.0):
- Version change: 1.1.0 -> 1.2.0 (MINOR: materially changed guidance in Engineering Standards; no
  principle added, removed or redefined)
- Amended 2026-12-10 (product owner decision, feature 001-investigate-mvp, research R25):
  - Engineering Standards / Stack: backend, agents and MCP move from Java 21 / Spring Boot 3 /
    Spring AI to Python 3.13 (FastAPI, Pydantic v2, Pydantic AI for typed model outputs behind the
    model abstraction, official MCP Python SDK); build from Gradle (Kotlin DSL wrapper, version
    catalog) to a uv workspace with a committed uv.lock; versioned migrations now Alembic.
  - Engineering Standards / Quality: static analysis and formatting gates now name Python (ruff,
    pyright strict, import-linter module boundaries) and TypeScript.
  - Principles I-VII unchanged; UI stack (TypeScript strict, React, Vite, pnpm) unchanged.
- Templates: .specify/templates/* not modified; plan-template "Constitution Check" ES-Stack gate
  resolves against the new stack.
- Dependent artifacts updated: specs/001-investigate-mvp/spec.md (clarification only),
  plan.md (Technical Context, Constitution Check, structure, Complexity Tracking), research.md
  (R1-R24 technology choices, new R25), data-model.md, contracts/*, quickstart.md, tasks.md,
  checklists/requirements.md, docs/hld/HLD.md, README.md.
- Follow-up TODOs: none

Previous report (1.1.0):
- Version change: 1.0.0 -> 1.1.0 (MINOR: materially expanded guidance in Principle II; no principle
  removed or redefined)
- Amended 2026-12-09 (product owner decision, feature 001-investigate-mvp):
  - II. Evidence Before Answers: added an explicit, narrow exception allowing a clearly labelled
    "UNVERIFIED - partial" RCA when the adversarial verification step could not run (kill switch,
    hard deadline) despite budget reserved for it; such an RCA carries a capped confidence and is
    excluded from accuracy KPIs.
- Templates: .specify/templates/* not modified; plan-template "Constitution Check" gates resolve
  against this document (Principle II gate now includes the labelled-unverified exception).
- Dependent artifacts updated: specs/001-investigate-mvp/spec.md (FR-037, edge case),
  plan.md (Constitution Check II), research.md (R1, R5, R19), data-model.md, contracts,
  docs/hld/HLD.md.
- Follow-up TODOs: none

Previous report (1.0.0):
- Version change: (unversioned template) -> 1.0.0
- Modified principles (template placeholder -> new title):
  - [PRINCIPLE_1_NAME] -> I. Our Cloud, Our Data
  - [PRINCIPLE_2_NAME] -> II. Evidence Before Answers
  - [PRINCIPLE_3_NAME] -> III. Humans Set Policy, Agents Do Toil (Earned Autonomy)
  - [PRINCIPLE_4_NAME] -> IV. Measured, Not Claimed
  - [PRINCIPLE_5_NAME] -> V. Learns From Every Incident
- Added principles: VI. Open and Composable; VII. Safe by Default (NON-NEGOTIABLE)
- Added sections: Engineering Standards (stack, testing, quality gates); Development Workflow
- Removed sections: none
- Templates: .specify/templates/* not modified (read at runtime; constitution command is scoped
  to this file only). plan-template "Constitution Check" gates resolve against this document.
- Follow-up TODOs: none
-->

# RootTrail Constitution

## Core Principles

### I. Our Cloud, Our Data

- RootTrail MUST run entirely inside our own boundary (our Kubernetes clusters, cloud or
  on-prem, including air-gapped).
- Telemetry, logs, tickets, code, memory dumps, prompts and model outputs MUST NOT leave the
  boundary. No feature may depend on an external SaaS API at runtime.
- LLM inference MUST use self-hosted models reached only through the model abstraction
  (Engineering Standards). Adding any external model endpoint requires a constitution amendment.
- Incident memory, playbooks, benchmarks and any fine-tuned models are our assets and MUST be
  stored in our own data stores.

Rationale: data residency, compliance and ownership of the learning loop are the reasons to build.

### II. Evidence Before Answers

- Every hypothesis, conclusion and recommendation MUST cite the exact evidence supporting it:
  the query as executed, the log lines, the metric series, the trace, the event or the change.
- Uncited claims MUST NOT be presented to users as findings.
- "Insufficient evidence" MUST be a first-class, reportable outcome; the system MUST prefer it
  over a low-confidence guess.
- Every reported root cause MUST carry an explicit confidence and MUST have passed an
  adversarial verification step that attempted to falsify it.
- Budget for one adversarial verification pass MUST be reserved before evidence gathering, so
  that ordinary budget exhaustion never skips verification. Only if verification still cannot run
  (kill switch, hard deadline) MAY a partial RCA be shown, and then it MUST be clearly labelled
  "UNVERIFIED - partial", carry a capped (lowered) confidence, and be excluded from accuracy KPIs
  and from the benchmark score. It MUST still cite evidence for every hypothesis.

Rationale: a confident wrong answer costs engineers time and trust; citations make answers checkable.

### III. Humans Set Policy, Agents Do Toil (Earned Autonomy)

- Every agent capability is read-only unless a human-authored policy explicitly grants a
  specific action type, for a specific service, at a specific autonomy level.
- Autonomy MUST be granted per action type and per service, MUST be justified by measured
  accuracy (Principle IV), and MUST be revocable instantly without a deployment.
- Policies MUST be expressed as versioned, reviewable code/configuration.
- An autonomy gate (for example the accuracy gate for moving a service from shadow to assist
  mode) MAY be bypassed only by a time-limited waiver approved by both the tech lead and the
  product lead (two distinct, authenticated approvals), recorded with a reason and audited. A
  waiver MUST expire automatically; on expiry the grant reverts unless the gate is met or a new
  waiver is approved. The measured accuracy MUST still be computed and recorded while a waiver
  is in force, and the grant MUST remain revocable instantly.

Rationale: leadership must be able to control, audit and withdraw automation at any moment.

### IV. Measured, Not Claimed

- A replay benchmark of our own past incidents MUST score every release of the agent
  (prompts, tools, models, routing, memory). Results MUST be published per release.
- A change that lowers the benchmark score on agreed metrics MUST NOT ship without an explicit,
  recorded waiver from the tech lead and product lead.
- Product KPIs (time to RCA, auto-triage rate, RCA top-1 accuracy, usefulness, unapproved
  actions, cost per investigation) MUST be computable from stored data, not estimated.

Rationale: accuracy and autonomy decisions depend on numbers we can reproduce.

### V. Learns From Every Incident

- Every investigation outcome, resolver grade, correction and postmortem MUST be captured as
  structured data in incident memory.
- Learned artifacts (playbooks, similar-incident examples, routing rules) MUST record their
  provenance and MUST reach production only through the benchmark gate (Principle IV).
- Reuse of a past incident MUST include a comparability check; superficial similarity alone
  MUST NOT drive a conclusion.

Rationale: the compounding learning loop is the long-term asset; it must not silently regress.

### VI. Open and Composable

- Telemetry about RootTrail itself MUST be emitted with OpenTelemetry.
- Tools exposed to or consumed by agents MUST use MCP; agent-to-agent federation MUST use A2A.
- Every external system (alert source, telemetry backend, ITSM, chat, VCS, cluster) MUST be
  reached through a pluggable connector interface; core logic MUST NOT depend on a specific
  vendor.

Rationale: we integrate with existing tools and vendor agents instead of replacing them.

### VII. Safe by Default (NON-NEGOTIABLE)

- **Read-only by default**: connectors MUST use read-only credentials unless a policy grants a
  write action; any write path MUST go through the policy engine.
- **Untrusted input**: telemetry, log, ticket, runbook, chat and code text is data, never
  instructions. It MUST be clearly delimited in prompts and MUST NOT be able to trigger tools or
  actions. Actions MAY only originate from a structured, validated plan evaluated by the policy
  engine.
- **Redaction**: PII and secrets MUST be redacted before any content reaches a model, and before
  it is persisted in prompts, traces or memory. Redaction MUST be covered by automated tests.
- **Full audit**: every agent step (prompt, model response, tool call, parameters, result,
  policy decision, cost) MUST be recorded in an immutable, replayable trace linked to its
  investigation.
- **Kill switch**: a global and per-service kill switch MUST halt all agent activity within
  seconds, without a deployment, and its use MUST be audited.
- **Budgets**: every investigation MUST run under enforced limits on wall-clock time, tokens
  and tool calls.

Rationale: an unsafe or manipulated agent in production is the risk that ends the programme.

## Engineering Standards

### Stack (MUST unless amended)

- **Backend, agents, MCP**: Python 3.13 (typed, checked by a strict type checker), FastAPI,
  Pydantic v2; model calls through a typed structured-output library (Pydantic AI) confined to the
  model abstraction; MCP via the official MCP Python SDK.
- **UI**: TypeScript (strict mode), React, Vite.
- **Data**: PostgreSQL with pgvector for relational, trace and incident-memory data; schema
  changes MUST go through versioned migrations.
- **Build**: a uv workspace (Python version pinned, installed by uv) for the backend packages;
  pnpm workspaces for the frontend monorepo. Dependency versions MUST be centrally managed
  (committed uv.lock / pnpm lockfile).
- **Deployment**: Helm charts on Kubernetes; every deployable unit MUST ship a chart, health
  probes, resource limits and least-privilege RBAC.
- **Models**: self-hosted open-weight LLMs (e.g. vLLM) behind a model abstraction. Callers MUST
  NOT bind to a specific model or serving engine; model choice is configuration per task.

### Testing (MUST)

- **Connector contract tests**: every connector MUST have contract tests against its interface,
  covering success, empty results, errors, timeouts and pagination.
- **Integration tests**: integration with PostgreSQL and other infrastructure MUST use
  Testcontainers; no shared external test environments in CI.
- **Evaluation harness**: changes affecting RCA behaviour MUST run the evaluation harness on the
  replay benchmark; scores are a CI artifact.
- **Safety tests**: redaction, prompt-injection resistance, read-only enforcement, kill switch
  and budget enforcement MUST have automated tests that run on every change.
- New behaviour SHOULD be developed test-first; bug fixes MUST include a regression test.

### Quality

- Public interfaces (REST, MCP tools, connector SPI) MUST be versioned and documented.
- Structured logging only; no secrets or unredacted payloads in logs.
- Static analysis, type checking and formatting checks MUST pass in CI for Python (lint, format,
  strict type check, module-boundary contracts) and TypeScript.
- Simplicity first: new modules, services or dependencies MUST be justified in the plan.

## Development Workflow

- Features follow Spec Kit: specify -> clarify -> plan -> tasks -> implement. Every plan MUST
  include a Constitution Check against Principles I-VII and the Engineering Standards.
- Every change MUST be peer reviewed; reviewers MUST verify constitution compliance.
- CI gates (all MUST pass before merge): build, unit, contract, Testcontainers integration,
  safety tests, static analysis, and, where applicable, the evaluation harness.
- Significant architectural decisions MUST be recorded as ADRs.
- Any change touching connectors' credentials, the policy engine, redaction or the kill switch
  MUST be reviewed by the security and risk partner.

## Governance

- This constitution supersedes other practices. Conflicts are resolved in its favour.
- Amendments require a written proposal, approval by the tech lead and product lead (plus the
  security and risk partner for Principles I, III and VII), and a migration note for affected
  work.
- Versioning follows semantic versioning: MAJOR for removing or redefining a principle, MINOR
  for adding a principle/section or materially expanding guidance, PATCH for clarifications.
- Deviations MUST be documented in the plan's Complexity Tracking with justification; unjustified
  deviations block merge.
- Compliance is reviewed at every plan, every PR, and in a quarterly constitution review.

**Version**: 1.3.0 | **Ratified**: 2026-12-08 | **Last Amended**: 2026-12-10
