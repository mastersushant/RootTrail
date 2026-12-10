# RootTrail

**An in-boundary AI reliability platform: an evidence-backed root cause for every alert, and better with every incident.**

![status: implementation](https://img.shields.io/badge/status-implementation-blue)
![phase: foundational](https://img.shields.io/badge/phase-foundational-blue)
![code: in progress](https://img.shields.io/badge/code-in%20progress-yellow)
![license: TBD](https://img.shields.io/badge/license-TBD-lightgrey)

## What RootTrail is

RootTrail is an AI reliability platform that we own and run inside our own boundary: telemetry,
tickets, prompts and model outputs never leave it, and inference uses self-hosted models. It
investigates every production alert and produces a ranked root-cause analysis (RCA) in which every
conclusion cites the exact query, log line, metric series, event or change behind it, and
"insufficient evidence" is a valid answer. Each resolution, grade and postmortem is stored in our
own incident memory, so the next investigation starts from what we have already learned. The full
vision is in the [Vision PRD](RootTrail%20Vision%20PRD%20Self-Improving%20AI%20Reliability%20Platform.md).

## Status

**Implementation of the first feature has started.** Phase 1 (setup: uv workspace, package
skeletons, UI workspace, Helm chart skeleton) is done; Phase 2 (foundational) is in progress.

What exists today:

- The [constitution](.specify/memory/constitution.md) **v1.3.0** (7 principles, engineering
  standards, workflow).
- The **Investigate MVP** (feature `001-investigate-mvp`): a clarified [spec](specs/001-investigate-mvp/spec.md),
  an [implementation plan](specs/001-investigate-mvp/plan.md), research, a data model,
  [contracts](specs/001-investigate-mvp/contracts/), a quickstart/validation guide and
  [tasks](specs/001-investigate-mvp/tasks.md), all updated for the Python backend on 2026-12-10.
- A local dev stack in `deploy/local/` (Docker Compose) that runs today.
- The [High-Level Design](docs/hld/HLD.md) **v0.1 (draft)** for architecture and security review,
  with draw.io diagrams.

Next: the rest of Phase 2 (foundational) with `/speckit-implement`, then the user stories in
priority order.

## Architecture at a glance

![RootTrail system context](docs/hld/diagrams/01-system-context.svg)

- **Backend**: one **Python 3.13** modular monolith in a **uv workspace** (`backend/packages/`),
  built from **8 packages** (domain, connectors, safety, llm, investigation, knowledge, delivery,
  app) with boundaries enforced by import-linter contracts. **FastAPI** for the API, **Pydantic AI**
  for typed model output (driven by our own state machine), **SQLAlchemy 2** and **Alembic** for the
  database. One image runs as two processes: `roottrail-api` (never runs investigations) and
  `roottrail-worker` (the investigation queue and all scheduled work). Switched from Java/Spring by
  the product owner on 2026-12-10 (research R25).
- **UI**: React + Vite + TypeScript (strict) SPA in a pnpm workspace (`ui/`), behind OIDC SSO.
- **Data**: PostgreSQL + pgvector as the only datastore, run in-cluster by the **CloudNativePG**
  operator; Alembic migrations, run only by a Helm hook Job.
- **Models**: self-hosted open-weight models on the platform team's **shared in-boundary vLLM**
  service (OpenAI-compatible), reached only through the `llm` gateway with per-task routing.
- **Integrations**: alert intake from **Alertmanager and Grafana webhooks**; **read-only**
  connectors to **Prometheus, Elasticsearch/OpenSearch, Kubernetes and Git**; RCAs delivered to
  self-hosted **Mattermost** (shadow mode: private channel; assist mode: incident channel).
- **Deployment**: Helm chart on Kubernetes, egress blocked to the internet, read-only RBAC.

Full design, including deployment, trust boundaries and key decisions:
[docs/hld/HLD.md](docs/hld/HLD.md).

## Principles

From the [constitution](.specify/memory/constitution.md):

1. **Our Cloud, Our Data**: runs entirely inside our boundary; no runtime SaaS; self-hosted models only.
2. **Evidence Before Answers**: every claim cites evidence; "insufficient evidence" is first-class; every root cause is adversarially verified.
3. **Humans Set Policy, Agents Do Toil**: read-only unless a human-authored policy grants an action, per service, justified by measured accuracy and revocable instantly; an autonomy gate can be bypassed only by a time-limited, audited waiver from both the tech lead and the product lead.
4. **Measured, Not Claimed**: a replay benchmark of our own incidents scores every release; KPIs are computed from stored data.
5. **Learns From Every Incident**: outcomes, grades and postmortems become incident memory with provenance and a comparability check.
6. **Open and Composable**: OpenTelemetry, MCP and A2A; every external system behind a pluggable connector.
7. **Safe by Default (non-negotiable)**: read-only credentials, untrusted input treated as data, redaction, full audit, kill switch and budgets.

## Investigate MVP scope

| In scope | Out of scope |
|---|---|
| Alert intake from Alertmanager and Grafana webhooks, with dedup and correlation | PagerDuty, Opsgenie and ServiceNow intake (ServiceNow is feature 002) |
| Read-only evidence from Prometheus, Elasticsearch/OpenSearch, Kubernetes and Git | Splunk, Datadog, New Relic, Dynatrace, Loki, Tempo; traces, profiling, memory dumps |
| Fixed agent pipeline with citations, calibrated confidence and an adversarial verifier | Any remediation or write action; autonomy levels |
| Budgets, a fail-closed kill switch and redaction before any model call | External model APIs |
| Mattermost delivery in shadow and assist modes | Slack and Microsoft Teams |
| Web UI: investigation list, full step-by-step trace, KPIs, admin | ITSM reporting, automatic problem tickets |
| Resolver grading, incident memory and a one-time historical import | A2A federation; non-English content |

**Pilot targets, to be validated** (proposed goals, not measured results):

| Measure | Pilot target |
|---|---|
| Time from alert to RCA posted (median) | Under 10 minutes |
| Pilot-service alerts auto-triaged before a human acknowledges | 80% |
| RCA top-1 accuracy (resolver-graded) | 60% |
| Engineers rating RCAs useful | 70% |
| Unapproved actions | Zero |

## Repository layout

| Path | Contents | State |
|---|---|---|
| `.specify/` | Spec Kit configuration, templates, scripts and the constitution (`memory/constitution.md`) | Exists |
| `.claude/skills/` | The `/speckit-*` commands used with Claude Code | Exists |
| `specs/` | One folder per feature (`001-investigate-mvp/`: spec, plan, research, data model, contracts, quickstart, checklists) | Exists |
| `docs/hld/` | High-Level Design and `diagrams/` (`.drawio` sources plus exported `.svg`) | Exists |
| `pyproject.toml`, `uv.lock` | uv workspace root (members `backend/packages/*` and `eval`), shared tool config, lockfile | Exists (Phase 1 skeleton) |
| `backend/packages/` | Python backend: one package per module (`roottrail_<module>`); Alembic migrations in `app/migrations` | Exists (Phase 1 skeleton) |
| `ui/` | pnpm workspace: React SPA and generated API client | Exists (Phase 1 skeleton) |
| `deploy/` | Helm chart (`charts/roottrail`) and local Docker Compose stack (`local/`) | Exists |
| `eval/` | RCA evaluation harness and replay benchmark (separate uv workspace member, never in the runtime image) | Exists (Phase 1 skeleton) |

## How we work

Features follow [Spec Kit](https://github.com/github/spec-kit). Each step is a Claude Code command
defined in `.claude/skills/`:

| Step | Command | Artifact |
|---|---|---|
| Constitution | `/speckit-constitution` | `.specify/memory/constitution.md` |
| Specify | `/speckit-specify` | `specs/NNN-feature/spec.md` |
| Clarify | `/speckit-clarify` | Clarifications section of `spec.md` |
| Plan | `/speckit-plan` | `plan.md`, `research.md`, `data-model.md`, `contracts/`, `quickstart.md` |
| Tasks | `/speckit-tasks` | `tasks.md` |
| Analyze | `/speckit-analyze` | Read-only consistency report (no files changed) |
| Implement | `/speckit-implement` | Code in `backend/`, `ui/`, `deploy/`, `eval/` |

`/speckit-checklist` writes requirement-quality checklists to `specs/NNN-feature/checklists/`.
Every plan includes a Constitution Check, and significant decisions are recorded as ADRs.

**Diagrams** are drawn in draw.io: edit the `.drawio` source in `docs/hld/diagrams/` and re-export
the `.svg` next to it with the draw.io desktop CLI. On Windows, run it through `Start-Process -Wait`
(a bare call returns before the file is written). `--embed-diagram` keeps the SVG editable in draw.io:

```powershell
Start-Process -FilePath "C:\Program Files\draw.io\draw.io.exe" -Wait -NoNewWindow -ArgumentList @(
  '--export','--format','svg','--embed-diagram','--theme','light','--border','10',
  '--output','docs/hld/diagrams/01-system-context.svg','docs/hld/diagrams/01-system-context.drawio')
```

Commit both files together.

## Prerequisites

The local stack needs only Docker. For the backend and UI you also need:

- **uv**, and **Python 3.13** installed through it: `uv python install 3.13`, then `uv sync`.
- **Docker** (Docker Desktop 29.10.1 with WSL 2 on Windows, or Docker Engine/Podman) for
  testcontainers-python and the local stack. Check it with the Testcontainers smoke run:
  `uv run python -m pytest -m integration -k smoke`.
- **Node.js** (22 LTS or later) and **pnpm** 10.x for `ui/`. Install pnpm with `npm i -g pnpm@10`
  (Node 26 no longer ships corepack, so `corepack enable` does not work there).
- **Helm 3** and **kubectl** (plus kind or k3d) for chart validation and a local cluster.
- An OpenAI-compatible model endpoint (the shared vLLM service, or a small local model for laptops).

**Windows Smart App Control** blocks the unsigned `.exe` launchers that uv puts in
`.venv\Scripts` (`pytest.exe`, `pyright.exe`, `ruff.exe`, ...). Run the tools as Python modules
instead: `uv run python -m pytest`, `uv run python -m pyright`, `uv run python -m ruff`, or use the
poe shortcuts, e.g. `uv run python -m poethepoet check`. The poe tasks are `lint` (ruff check),
`format` (ruff format; `format-check` only verifies), `typecheck` (pyright strict), `imports`
(import-linter contracts), `test` (the whole pytest suite, including the Docker-based tests),
`test-int` (only the `integration` tests) and `check` (lint, format check, typecheck, imports and
test, as CI runs them). Smart App Control also blocks SQLAlchemy's compiled `*.pyd` extensions;
after each `uv sync`, run `uv run python -m poethepoet sac-fix` (`scripts/dev/sac_fix.py`), which
renames them to `*.pyd.sac-blocked` so SQLAlchemy uses its pure-Python fallback (a no-op on other
operating systems). The same applies to the entry points: `uv run python -m
roottrail_app.api_main` and `uv run python -m roottrail_app.worker_main` work where
`uv run roottrail-api` is blocked.

Commands:

```powershell
uv python install 3.13
uv sync                                             # create the venv from uv.lock
uv run python -m pytest -m integration -k smoke     # Docker/Testcontainers smoke run
uv run python -m poethepoet check                   # lint, format check, typecheck, imports, tests
uv run python -m alembic upgrade head               # migrate the local database (as roottrail_migrator)
uv run roottrail-api                                # API on http://localhost:8080
uv run roottrail-worker                             # investigation worker
npm i -g pnpm@10
pnpm -C ui install; pnpm -C ui dev
```

The local stack starts with `pwsh deploy/local/scripts/up.ps1` (see
[deploy/local/README.md](deploy/local/README.md)). The run and validation steps are in
[specs/001-investigate-mvp/quickstart.md](specs/001-investigate-mvp/quickstart.md).

## Roadmap

From the [PRD](RootTrail%20Vision%20PRD%20Self-Improving%20AI%20Reliability%20Platform.md): five
capability pillars on one shared foundation (service graph, incident memory, policy engine):

- **Investigate**: evidence-backed RCA for every alert (feature 001, this MVP).
- **Report**: ServiceNow (ESP) analytics and a reliability scorecard.
- **Performance**: continuous profiling and memory/core-dump RCA.
- **Resolve**: progressive, policy-governed autonomy and auto-generated fixes.
- **Learn**: self-improving memory, routing and the incident flight simulator.

Govern (agent control plane) and Collaborate (A2A federation) span the pillars. The PRD's vision
moves in three steps (diagnosis with a human in the loop, then automated fixes for known failures
within guardrails, then predictive reliability), and its roadmap runs in horizons from 2027 to
2029+, each starting only when the previous gate is met. Horizon 1 is the two-quarter pilot on 3 to
5 services and its scale-out.

**Next feature: 002 ServiceNow** (planned, targeted before pilot week 13): ServiceNow INC as an
alert source and the RCA posted as a work note. See [HLD §11](docs/hld/HLD.md#11-roadmap-fit).

## Key documents

| Document | Link |
|---|---|
| Vision PRD | [RootTrail Vision PRD](RootTrail%20Vision%20PRD%20Self-Improving%20AI%20Reliability%20Platform.md) |
| Constitution (v1.3.0) | [.specify/memory/constitution.md](.specify/memory/constitution.md) |
| Feature spec (001) | [specs/001-investigate-mvp/spec.md](specs/001-investigate-mvp/spec.md) |
| Implementation plan | [specs/001-investigate-mvp/plan.md](specs/001-investigate-mvp/plan.md) |
| Research (R1-R26) | [specs/001-investigate-mvp/research.md](specs/001-investigate-mvp/research.md) |
| Data model | [specs/001-investigate-mvp/data-model.md](specs/001-investigate-mvp/data-model.md) |
| Contracts (OpenAPI, SPIs, MCP tools, import schema) | [specs/001-investigate-mvp/contracts/](specs/001-investigate-mvp/contracts/) |
| Quickstart and validation guide | [specs/001-investigate-mvp/quickstart.md](specs/001-investigate-mvp/quickstart.md) |
| High-Level Design (v0.1 draft) | [docs/hld/HLD.md](docs/hld/HLD.md) |

## License

TBD, not yet licensed. Until a license is added, no rights to use, copy or distribute the contents
are granted.

## Contributing

The first feature is being implemented. Issues and comments on the spec, plan and HLD are welcome.
Changes follow the Spec Kit flow above, need peer review, and must comply with the
[constitution](.specify/memory/constitution.md); changes to credentials, policy, redaction or the
kill switch also need a security review.
