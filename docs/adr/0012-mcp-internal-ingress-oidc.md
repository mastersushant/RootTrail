# ADR-012: `/mcp` only on an internal Ingress with OIDC bearer tokens (operator role)

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P3; R18, R14; constitution Principle VI (tools over MCP) and VII
- **Relations**: Extended by ADR-024

## Context

Principle VI requires tools exposed to agents to use MCP. RootTrail publishes its seven read-only
investigation tools (`metrics.range_query`, `metrics.instant_query`, `logs.search`, `k8s.events`,
`k8s.workload_state`, `k8s.rollout_history`, `git.recent_changes`) over MCP for other agents, while
its own pipeline invokes the same tool definitions in-process (Complexity Tracking #1). The
endpoint reaches telemetry through the connectors and must not be exposed to the internet.

## Decision

- An MCP server endpoint in `roottrail-api` (`roottrail_app.mcp`, official MCP Python SDK,
  streamable HTTP transport mounted at `/mcp`) publishes the seven tools. Tool names and JSON
  schemas are generated from the same `ToolDefinition`s the executor validates against
  (`contracts/mcp-tools.md`, versioned).
- `/mcp` is exposed **only through a separate internal Ingress**; the public Ingress does not
  route it.
- Clients present an **OIDC access token** from the org IdP (`Authorization: Bearer`, validated
  against the IdP's JWKS with Authlib JOSE) whose group claim maps to `OPERATOR`. No session cookie
  is accepted. Per-service access (FR-040) applies to the token's groups.
- Tools are read-only and go through the same policy, redaction and budget path as an
  investigation. A2A federation is out of scope for this feature.

## Consequences

### Positive

- Other in-boundary agents can use RootTrail's tools without a second, divergent tool surface.
- No internet exposure; token validation needs only the IdP's JWKS.

### Negative

- MCP clients need an IdP-issued access token carrying the operator group.
- The in-process invocation by the pipeline remains a recorded deviation (Complexity Tracking #1).

## Alternatives considered

- *Internal agent as an MCP client of its own server*: rejected for MVP; extra latency and failure
  mode, no added safety since the policy path is identical.
- *No MCP at all*: rejected; Principle VI.

## References

- [research.md R18](../../specs/001-investigate-mvp/research.md#r18-mcp-usage)
- [research.md R14](../../specs/001-investigate-mvp/research.md#r14-authentication-and-authorisation)
- [plan.md, P3](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [plan.md, Complexity Tracking #1](../../specs/001-investigate-mvp/plan.md#complexity-tracking)
- [contracts/mcp-tools.md](../../specs/001-investigate-mvp/contracts/mcp-tools.md)
- [Constitution, Principle VI](../../.specify/memory/constitution.md#vi-open-and-composable)
- ADR-017, ADR-024
