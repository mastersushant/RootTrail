# Contract: MCP tools v1 (read-only investigation tools)

**Module**: `api/investigation` (tool definitions), `api/app` (MCP server endpoint) | Research: R18

The same `ToolDefinition`s are (a) the allowed `tool` values in a `QueryPlan` executed in-process by
the investigation executor and (b) published as MCP tools over Streamable HTTP at `/mcp` for other
in-boundary agents. `/mcp` is exposed only through an internal Ingress (no internet exposure), and
every request must carry an OIDC access token (`Authorization: Bearer`) from the org IdP with the
operator role; otherwise 401/403 (research R14). All calls pass through the same policy, redaction,
trace and budget path; MCP callers must supply an `investigationId` they are authorised for, or a
`serviceKey` with an ad-hoc budget (default 20 tool calls / 10 min). There are **no write tools**.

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
and redacted; errors map to the connector exception types in [connector-spi.md](./connector-spi.md).

Versioning: tool names are stable; breaking input changes add a `.v2` suffix and keep `v1` for one
release.
