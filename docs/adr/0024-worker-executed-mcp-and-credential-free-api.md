# ADR-024: MCP tool calls executed by the worker; API without connector or model credentials

- **Status**: Accepted
- **Date**: 2026-12-10
- **Deciders**: Product owner
- **Covers**: P15, P18; R18, R13, R12, R16; constitution Principles VI and VII
- **Relations**: Extends ADR-012

## Context

In the previous plan, `/mcp` tool calls executed in `roottrail-api`, which put every connector
credential and the Kubernetes ServiceAccount into the HTTP-facing process. `roottrail-api` also has
to answer Mattermost interactive callbacks, which need three Mattermost calls (user lookup for SSO
mapping, dialog open with a short-lived `trigger_id`, ephemeral **Confirm**; ADR-016).

## Decision

- **MCP execution (P15)**: `roottrail-api` only terminates the MCP protocol. For each `tools/call`
  it validates the bearer token (JWKS) and operator role, checks per-service access (FR-040),
  validates the arguments against the tool's input schema (invalid: MCP tool error, nothing
  enqueued) and inserts a `worker_call` row (`kind = MCP_TOOL_CALL`, caller subject and groups,
  arguments, `deadline_at`), then `NOTIFY roottrail_worker_call`.
- `roottrail-worker` claims calls with `FOR UPDATE SKIP LOCKED` in its own slots (default 4 per
  replica, outside the investigation concurrency cap), checks the kill switch and the ad-hoc budget
  (default 20 tool calls per caller and service in 10 minutes, counted from `worker_call` rows),
  runs the call through policy, tracing, redaction and connector, stores the redacted, capped result
  and sends `NOTIFY roottrail_worker_call_done`.
- The API awaits completion (`LISTEN`, 500 ms polling fallback) up to
  `roottrail.worker-call.mcp-timeout` (default **60 s**); on timeout the row is `CANCELLED` and an
  MCP tool error is returned. Completed rows are deleted by the daily retention task after 24 hours.
- **Credentials**: connector Secrets, the vLLM API keys and the read-only ServiceAccount
  `roottrail-reader` belong to the worker alone. The API runs under its own ServiceAccount without
  RBAC and with `automountServiceAccountToken: false`.
- **Callback follow-ups (P18, amends P15)**: the API makes the three Mattermost calls itself
  (`GET /api/v4/users/{id}`, `POST /api/v4/actions/dialogs/open`, `POST /api/v4/posts/ephemeral`)
  through `MattermostCallbackClient`, whose `ChatWriteGuard` uses the `CALLBACK_ONLY` allow-list of
  exactly these three method and path pairs; any other request is refused before it is sent and
  audited as `EXTERNAL_CALL_BLOCKED`. The bot token (`roottrail-mattermost`) is mounted in the API
  and the worker. Callbacks do not use `worker_call`; the queue carries only MCP tool calls.
- **API egress** (NetworkPolicy): Postgres, the IdP, the OTel Collector and Mattermost (HTTPS to
  the Mattermost Service/CIDR only).

## Consequences

### Positive

- The HTTP-facing process holds no connector, model or Kubernetes credentials.
- Buttons never wait on a busy or unavailable worker.

### Negative

- `/mcp` calls gain a queue hop and depend on worker availability (60 s timeout).
- Residual risk: the bot token is in the HTTP-facing process, limited to three calls by code and
  NetworkPolicy (recorded in the HLD threat model).

## Alternatives considered

- *Executing MCP tool calls in `roottrail-api`* (the previous plan): rejected by the product owner
  on 2026-12-10; it put every connector credential and the Kubernetes ServiceAccount into the
  HTTP-facing process.
- *Serving `/mcp` from the worker directly*: rejected; the worker would need an HTTP listener and
  Ingress, and the API already owns authentication.
- *A separate broker or RPC between API and worker*: rejected; new infrastructure; Postgres
  `LISTEN`/`NOTIFY` and `SKIP LOCKED` already carry the investigation queue.
- *Routing the callback follow-ups through `worker_call` with a short await* (the first P15
  design, 2 s): rejected by the product owner on 2026-12-10 (P18); a busy or unavailable worker
  would make buttons answer "try again" and the `trigger_id` lifetime left almost no margin.

## References

- [research.md R18](../../specs/001-investigate-mvp/research.md#r18-mcp-usage)
- [research.md R13](../../specs/001-investigate-mvp/research.md#r13-mattermost-delivery-and-interactive-grading)
- [plan.md, P15, P18 and Open risk 16](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md, Clarifications session 2026-12-10](../../specs/001-investigate-mvp/spec.md#session-2026-12-10)
- [Constitution, Principle VII](../../.specify/memory/constitution.md#vii-safe-by-default-non-negotiable)
- ADR-004, ADR-007, ADR-012, ADR-016
