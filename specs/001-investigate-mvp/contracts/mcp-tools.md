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
`ConnectorError` subclasses. `roottrail-api` holds no connector credentials and no Kubernetes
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

Constraints shared by all tools: `start/end/since` must be within the service's look-back caps;
`dataSource/cluster/namespace/indexPattern/repo` must be in the service scope; results are capped
and redacted; errors map to the `ConnectorError` subclasses in [connector-spi.md](./connector-spi.md).

Versioning: tool names are stable; breaking input changes add a `.v2` suffix and keep `v1` for one
release.
