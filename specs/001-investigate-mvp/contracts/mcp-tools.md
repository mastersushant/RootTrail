# Contract: MCP tools v1 (read-only investigation tools)

**Packages**: `roottrail_investigation.pipeline` (tool definitions: name, Pydantic input model,
output model), `roottrail_app.mcp` (MCP server endpoint in `roottrail-api`),
`roottrail_app.workercall` (hand-off to and execution in `roottrail-worker`) | Research: R18 | Plan: P3, P15

The same `ToolDefinition`s are (a) the allowed `tool` values in a `QueryPlan` executed in-process by
the investigation executor and (b) published as MCP tools for other in-boundary agents. The MCP
server is built with the official MCP Python SDK (`mcp`; imported only in `roottrail_app.mcp`), using
the Streamable HTTP transport mounted in the FastAPI app of the `roottrail-api` process at `/mcp`;
each tool's input JSON Schema is the `model_json_schema()` of its Pydantic input model.
`/mcp` is exposed only through an internal Ingress (no internet exposure), and
every request must carry an OIDC access token (`Authorization: Bearer`) from the org IdP with the
operator role, validated by `roottrail_app.security` before the MCP handler runs; otherwise
401/403 (research R14). All calls pass through the same policy, redaction,
trace and budget path; MCP callers must supply an `investigationId` they are authorised for, or a
`serviceKey` with an ad-hoc budget (default 20 tool calls / 10 min). There are **no write tools**.

**Execution (plan P15)**: `roottrail-api` never executes a tool. For each `tools/call` it
(1) authenticates the bearer token and the operator role, (2) checks per-service access for the
`investigationId` or `serviceKey` (FR-040), (3) validates the arguments against the tool's input
JSON Schema (invalid → MCP tool error `INVALID_ARGUMENTS`, nothing enqueued) and (4) enqueues a
`WorkerCall` (`kind=MCP_TOOL_CALL`, data-model.md) and awaits its completion (`LISTEN
roottrail_worker_call_done`, polling fallback) for at most `roottrail.worker-call.mcp-timeout`
(default 60 s). `roottrail-worker` claims the call, checks the kill switch and the budget, runs it
through the decorated connector (policy → tracing → redaction → connector) exactly as for an
investigation, and stores the redacted, capped result, which the API returns as the tool result.
Errors map to MCP tool errors: `POLICY_DENIED` (scope, look-back or read-only guard),
`BUDGET_EXHAUSTED`, `KILL_SWITCH_ACTIVE`, `TIMEOUT` (await timed out; the call is cancelled) and the
`ConnectorError` subclasses; the full list and shape are below. `roottrail-api` holds no connector credentials and no Kubernetes
ServiceAccount token, so it cannot reach a data source itself.

| Tool | Input (JSON schema summary) | Output |
|---|---|---|
| `metrics.range_query` | `{dataSource, promql, start, end, step?}` | series (labels, points, capped), executedQuery, sourceLink |
| `metrics.instant_query` | `{dataSource, promql, time}` | vector/scalar, executedQuery, sourceLink |
| `logs.search` | `{dataSource, indexPattern, query (Lucene/KQL string or DSL subset), start, end, size≤500, fields?}` | log lines (redacted), signature clusters, executedQuery, sourceLink |
| `k8s.events` | `{cluster, namespace, involvedObject?, start, end}` | events (type, reason, message, object, count, times) |
| `k8s.workload_state` | `{cluster, namespace, kind, name? , labelSelector?}` | replicas, conditions, restarts, images, node, resource requests/limits |
| `k8s.rollout_history` | `{cluster, namespace, deployment, since}` | revisions with image/config diffs and timestamps (deploy events) |
| `git.recent_changes` | `{repo, branch?, paths?, since, until}` | commits (sha, author pseudonym, time, title, files changed stats), links |

**Scope argument** (T181): every tool's published input schema is its Pydantic input model's
schema plus two properties, `investigationId` (uuid) and `serviceKey` (service key); **exactly one**
is required (enforced by the server; neither or both → `INVALID_ARGUMENTS`). `investigationId`
charges the call to that investigation (its service's scope, its budget, its trace chain);
`serviceKey` uses that service's scope and the caller's ad-hoc budget
(`roottrail.mcp.adhoc-max-tool-calls`, 20, per caller and service in `roottrail.mcp.adhoc-window`,
10 min). An unknown service or investigation, or one outside the caller's visible services
(FR-040: owning groups; platform operators see all), → `ACCESS_DENIED`, without saying
which. Disabled services (`enabled=false`, no intake routing) can still be queried by their owners;
the kill switch still applies.

**Authentication** (T181): `Authorization: Bearer <access token>`, a JWT signed by a key of the IdP
JWKS, with `iss` = the IdP issuer, `aud` one of `roottrail.mcp.audiences` (required outside the
local/test profiles), `exp` and `sub`; ID tokens are refused (`typ` claim `ID`, or a `nonce`
claim). Missing or invalid → HTTP 401 (`WWW-Authenticate: Bearer`); without the OPERATOR role →
HTTP 403. A session cookie is never accepted. The JWKS is refetched only for an unknown `kid`, at
most once per 60 s.

**Error shape**: tool errors are MCP tool results, not JSON-RPC errors:
`{"isError": true, "structuredContent": {"error": "<CODE>", "message": "<optional, ≤600 chars>"},
"content": [{"type": "text", "text": "<the same object as JSON>"}]}`. A success returns the tool's
output model (camelCase) as `structuredContent` and as JSON text.

| Code | When |
|---|---|
| `INVALID_ARGUMENTS` | arguments fail the tool's input schema, or not exactly one of `investigationId`/`serviceKey` (API: nothing enqueued) |
| `UNKNOWN_TOOL` | no tool of that name |
| `ACCESS_DENIED` | the service or investigation is unknown or not visible to the caller (nothing enqueued) |
| `POLICY_DENIED` | scope, look-back or read-only guard refusal; also no configured connection or capability serves the query |
| `BUDGET_EXHAUSTED` | the investigation's budget (verifier reserve held back) or the ad-hoc budget is spent |
| `KILL_SWITCH_ACTIVE` | global or service kill switch active, or its state unconfirmed (fail closed) |
| `TIMEOUT` | no worker completed the call within `roottrail.worker-call.mcp-timeout`; the call is cancelled |
| `SourceUnavailable`, `SourceTimeout`, `SourceRejected`, `QueryInvalid` | the `ConnectorError` subclass the connector raised |
| `INTERNAL_ERROR` | an unexpected worker failure (logged by type only; nothing unredacted is stored) |

**Tracing of ad-hoc calls**: a `serviceKey` call has no investigation, so it writes no
`trace_step` rows (the hash-chained trace belongs to an investigation); its record is the
`worker_call` row (caller, groups, service, tool, validated arguments, redacted result or error
code; deleted 24 h after completion) plus the `EXTERNAL_CALL` / `EXTERNAL_CALL_BLOCKED` audit
events with `investigation_id` null. A call charged to an investigation writes `TOOL_CALL` /
`TOOL_RESULT` steps in that investigation's trace in phase `CONTROL`, and its audit events carry
the investigation id.

**Budget visibility is one-way**: a call charged to an investigation rebuilds its ledger from the
checkpointed `Investigation.budget_snapshot` (limits, start) and `usage.tool_calls` plus the MCP
calls already charged to it, so MCP calls see the investigation's spend; the running
investigation's in-memory ledger does not see MCP calls made during the run. An investigation past
its wall-clock deadline (e.g. completed) returns `BUDGET_EXHAUSTED`; one not started yet uses its
service's budget from the call time.

Constraints shared by all tools: `start/end/since` must be within the service's look-back caps;
`dataSource/cluster/namespace/indexPattern/repo` must be in the service scope; results are capped
and redacted; errors map to the `ConnectorError` subclasses in [connector-spi.md](./connector-spi.md).

Versioning: tool names are stable; breaking input changes add a `.v2` suffix and keep `v1` for one
release.
