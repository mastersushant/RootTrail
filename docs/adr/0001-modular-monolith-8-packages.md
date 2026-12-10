# ADR-001: Modular monolith with 8 workspace packages, run as an API and a worker process

- **Status**: Accepted
- **Date**: 2026-12-09 (process split and technology updated 2026-12-10, see ADR-022)
- **Deciders**: Product owner
- **Covers**: spec clarification 2026-12-09 (about 8 modules), R21, R25, R12; constitution
  Engineering Standards (Quality: "new modules MUST be justified")
- **Relations**: Technology parts superseded by ADR-022

## Context

The first plan split the backend into about 18 build modules. The product owner judged that level
of separation disproportionate for a 3-5 service pilot (clarification 2026-12-09) and asked for
about 8 modules with the finer boundaries enforced by automated architecture tests. The
constitution requires every module to be justified and safety code (redaction, policy, budget, kill
switch, trace) to be reviewable on its own. Python has no compile-time module boundaries.

## Decision

- The backend is one deployable codebase (a modular monolith): a uv workspace with **8 member
  packages** under `backend/packages/<module>` (distribution `roottrail-<module>`, import package
  `roottrail_<module>`): `domain`, `connectors`, `safety`, `llm`, `investigation`, `knowledge`,
  `delivery`, `app`. Finer boundaries are sub-packages inside them.
- The dependency direction is declared in each package's `pyproject.toml` and enforced by
  import-linter contracts (`[tool.importlinter]` in the root `pyproject.toml`, `uv run
  lint-imports`) in CI `check` next to pyright strict. The seven contracts: `roottrail_domain`
  imports only stdlib and pydantic; outside `roottrail_connectors` only `.spi` is imported (except
  by `roottrail_app.wiring`); `safety` depends only on `connectors.spi`, and only `app` constructs
  connectors and wraps them in safety decorators; each `safety` sub-package is independent and only
  `roottrail_safety.trace` writes or purges the trace and audit tables; `pydantic_ai`/`openai` only
  in `roottrail_llm`, `mcp` only in `roottrail_app.mcp`, Mattermost code only in
  `roottrail_delivery.mattermost`; no import cycles, with `investigation` and `knowledge` as peers
  meeting only through `roottrail_domain.ports`; nothing outside `roottrail_app` imports it.
- `testing` sub-packages are excluded from built wheels; the benchmark harness is a separate
  workspace member `eval/` (`roottrail-eval`, own image), never in the runtime image.
- The `app` package provides two long-running entrypoints deployed as two Deployments:
  `roottrail-api` (UI API, intake with dedup and correlation, callbacks, `/mcp`; never runs an
  investigation) and `roottrail-worker` (queue onward: investigations, delivery retries,
  reminders, silences polling, KPI snapshots, import, retention, worker calls).

## Consequences

### Positive

- One distribution per area of responsibility; safety code sits in one reviewable package whose
  sub-packages keep their own tests for the security and risk partner.
- A forbidden import fails the build, replacing compile-time module boundaries.
- Worker pods scale and halt independently of the API and UI; investigations do not compete with
  webhook intake for the event loop.

### Negative

- Boundaries depend on tooling discipline (import-linter plus an architecture test for table
  writes, because import-linter sees imports, not SQL).
- Two Deployments mean a second scaling knob and work handed from API to worker through Postgres
  (ADR-004, ADR-024).

## Alternatives considered

- *18 fine-grained packages* (previous plan): rejected by the product owner; build and dependency
  overhead disproportionate for a 3-5 service pilot.
- *A single package with sub-packages only*: rejected; no declared dependency direction per area,
  and `eval/` needs reusable fixtures from a separate distribution.
- *A custom AST-based checker or pytest-archon instead of import-linter*: rejected; import-linter
  is the established tool with independence, layers and forbidden contracts that map directly onto
  the rules.
- *Single process running API and worker*: rejected; investigations would compete with webhook
  intake for the event loop and CPU, threatening the intake latency target (p95 < 300 ms).

## References

- [research.md R21](../../specs/001-investigate-mvp/research.md#r21-backend-package-layout-and-import-linter-boundaries)
- [research.md R25](../../specs/001-investigate-mvp/research.md#r25-backend-language-switch-java--python-product-owner-2026-12-10)
- [research.md R12](../../specs/001-investigate-mvp/research.md#r12-work-queue-concurrency-and-ownership)
- [plan.md, Module justification and Complexity Tracking #2](../../specs/001-investigate-mvp/plan.md#complexity-tracking)
- [spec.md, Clarifications session 2026-12-09](../../specs/001-investigate-mvp/spec.md#session-2026-12-09)
- [Constitution, Engineering Standards](../../.specify/memory/constitution.md#engineering-standards)
