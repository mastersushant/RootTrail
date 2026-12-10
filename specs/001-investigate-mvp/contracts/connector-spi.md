# Contract: Connector SPI v1

**Module**: `api/connectors`, package `spi` (contract tests and the fixture connector in the module's
`testFixtures`) | **Version**: `1.0` (semantic; breaking changes bump major and keep the previous
version until all implementations migrate) | Research: R15, R2, R3, R21

The SPI is the only way core logic reaches telemetry, cluster and code systems (Principle VI). Core
code depends on the `spi` package only, never on an implementation package; ArchUnit rules (research
R21) enforce this, and only `app` wires implementations.

## Interface (signatures, Java 21)

```java
public interface Connector {
    String type();                                   // "prometheus", "elasticsearch", "opensearch", "kubernetes", "git"
    Set<Capability> capabilities();                  // what query kinds this connector serves
    ConnectorResult execute(ConnectorQuery query, ExecutionContext ctx) throws ConnectorException;
    HealthStatus healthCheck(ConnectionRef ref);     // used at onboarding and in /actuator/health details
}

public enum Capability { METRICS_RANGE_QUERY, METRICS_INSTANT_QUERY, LOGS_SEARCH,
                         K8S_EVENTS, K8S_WORKLOAD_STATE, K8S_ROLLOUT_HISTORY, GIT_RECENT_CHANGES }

public sealed interface ConnectorQuery permits MetricsRangeQuery, MetricsInstantQuery, LogsSearch,
        K8sEventsQuery, K8sWorkloadStateQuery, K8sRolloutHistoryQuery, GitRecentChangesQuery {
    Capability capability();
    TimeRange range();
}

public record ExecutionContext(UUID investigationId, ServiceScope scope, ConnectionRef connection,
        Duration timeout, int maxResults, String pageToken, CancellationToken cancel) {}

public record ConnectorResult(ResultStatus status,          // OK | EMPTY | PARTIAL
        String executedQuery,                               // exact query/request as executed (FR-007)
        TimeRange range, List<ResultRecord> records,        // typed: Series, LogLine, K8sEvent, WorkloadState, Rollout, Commit
        String nextPageToken,                               // null when no more pages
        URI sourceLink,                                     // reproducible link (SC-006)
        Map<String, String> metadata) {}

public sealed class ConnectorException extends Exception
        permits SourceUnavailable, SourceTimeout, SourceRejected, QueryInvalid, ScopeViolation, ReadOnlyViolation {}
```

## Behavioural guarantees (each covered by `ConnectorContractTest`)

| # | Guarantee | Contract test case |
|---|---|---|
| C1 | Success returns `OK` with typed records and the exact executed query | `success_returnsRecordsAndExecutedQuery` |
| C2 | No data returns `EMPTY` (not an exception) | `empty_returnsEmptyStatus` |
| C3 | Backend 5xx / connection refused → `SourceUnavailable`; 4xx query error → `QueryInvalid` | `error_*` |
| C4 | Respects `ctx.timeout` and `ctx.cancel` (kill switch) → `SourceTimeout` within timeout + 1 s | `timeout_*`, `cancel_*` |
| C5 | Pagination: `maxResults` respected; `nextPageToken` round-trips; final page has null token | `pagination_*` |
| C6 | Queries outside `ctx.scope` (namespace, index pattern, label matcher, repo) → `ScopeViolation` before any network call | `scope_*` |
| C7 | Only allow-listed read operations reach the wire; anything else → `ReadOnlyViolation`, recorded as `EXTERNAL_CALL_BLOCKED` | `readOnlyGuard_*` |
| C8 | Records are size-capped (`maxResults`, per-record byte cap) and flagged `truncated` | `caps_*` |
| C9 | No credentials, tokens or raw response bodies in exceptions or logs | `noSecretsInErrors` |

Redaction is **not** the connector's job: the `RedactingConnector` decorator (`safety` module, package
`redaction`) wraps every connector, and the `PolicyEnforcingConnector` decorator (`safety` module,
package `policy`) enforces scope, budget and kill switch around it; `TracingConnector` is in package
`trace`. Decorator order (outermost first):
`PolicyEnforcingConnector → TracingConnector → RedactingConnector → <implementation>`.

## Read-only allow-lists (C7)

| Connector | Allowed wire operations |
|---|---|
| prometheus | `GET`/`POST /api/v1/query`, `/api/v1/query_range`, `GET /api/v1/series`, `/api/v1/labels`, `/api/v1/label/*/values` |
| elasticsearch / opensearch | `POST/GET /{indexPattern}/_search`, `GET /_cat/indices` (health), `POST /_search/scroll` is not used (`search_after` instead) |
| kubernetes | `get`, `list` on pods, events, deployments, replicasets, statefulsets, daemonsets, nodes, namespaces; never `secrets`; no `watch`, `create`, `patch`, `delete`, `exec`, `logs` streaming |
| git | `fetch` (read-only deploy key/token); local `log`, `diff --stat` on the mirror |
| alertsource (not an evidence connector; acknowledgement tracking, FR-036, research R20) | Alertmanager `GET /api/v2/silences`; Grafana built-in Alertmanager `GET /api/alertmanager/grafana/api/v2/silences`; nothing else |

## Implementations at MVP

Packages of the `connectors` module: `prometheus`, `elasticsearch` (serves both `elasticsearch` and
`opensearch` types), `kubernetes`, `git`, plus `fixture` in the `testFixtures` source set (test/eval
only: serves recorded results for replay, R17; never on the production classpath). The
`alertsource` package (read-only silences reader for acknowledgements) is not an evidence `Connector`
(it implements the `domain` port `SilenceSource`), but it calls an external system, so it is a
connector for the constitution's contract-test rule and uses the same read-only guard. Its contract
test (`SilencesReaderContractTest`, WireMock as Alertmanager and as Grafana's built-in Alertmanager)
covers:

| # | Applies | Silences reader case |
|---|---|---|
| C1 | yes | active and expired silences parsed into typed records with matchers, `startsAt`, `createdBy`, and the exact request as executed |
| C2 | yes | `[]` → empty result, not an exception |
| C3 | yes | 5xx / connection refused → `SourceUnavailable`; 4xx → `QueryInvalid` |
| C4 | yes | timeout and cancellation (kill switch) → `SourceTimeout` within timeout + 1 s |
| C5 | **N/A** | the Alertmanager v2 `GET /api/v2/silences` API (and Grafana's) has no paging parameters and returns the full list; the reader instead caps the list (C8) and the poller narrows by `filter` matchers |
| C6 | **N/A** | no per-service scope: the reader only reads the configured alert-source instances (`roottrail.alert-sources.<name>`) |
| C7 | yes | only the two `GET` paths above reach the wire; any other method/path → `ReadOnlyViolation` + `EXTERNAL_CALL_BLOCKED` |
| C8 | yes | at most `maxResults` silences (default 1,000) per read, flagged `truncated` |
| C9 | yes | no credentials, tokens or raw bodies in exceptions or logs |
