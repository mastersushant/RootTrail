# Contract: Connector SPI v1

**Package**: `backend/packages/connectors` (`roottrail-connectors`), SPI in `roottrail_connectors.spi`,
implementations in `roottrail_connectors.<impl>`; the contract-test suite and the fixture connector
live in `roottrail_connectors.testing` (excluded from the built wheel) | **Version**: `1.0` (semantic;
breaking changes bump major and keep the previous version until all implementations migrate) |
Research: R15, R2, R3, R21

The SPI is the only way core logic reaches telemetry, cluster and code systems (Principle VI). Core
code imports `roottrail_connectors.spi` only, never an implementation sub-package; import-linter
contracts (research R21) enforce this, and only `roottrail_app.wiring` constructs implementations.

## Interface (signatures, Python 3.13)

```python
# roottrail_connectors/spi/connector.py (abridged; FrozenModel = pydantic BaseModel with
# model_config = ConfigDict(frozen=True, extra="forbid"))
import uuid
from collections.abc import Mapping
from datetime import timedelta
from enum import StrEnum
from typing import Annotated, Protocol
from pydantic import AnyUrl, Field

class Connector(Protocol):
    @property
    def type(self) -> str: ...                       # "prometheus", "elasticsearch", "opensearch", "kubernetes", "git"
    @property
    def capabilities(self) -> frozenset[Capability]: ...   # what query kinds this connector serves
    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult: ...
        # raises ConnectorError subclasses only
    async def health_check(self, ref: ConnectionRef) -> HealthStatus: ...  # onboarding and readiness details

class Capability(StrEnum):
    METRICS_RANGE_QUERY = "METRICS_RANGE_QUERY"; METRICS_INSTANT_QUERY = "METRICS_INSTANT_QUERY"
    LOGS_SEARCH = "LOGS_SEARCH"; K8S_EVENTS = "K8S_EVENTS"; K8S_WORKLOAD_STATE = "K8S_WORKLOAD_STATE"
    K8S_ROLLOUT_HISTORY = "K8S_ROLLOUT_HISTORY"; GIT_RECENT_CHANGES = "GIT_RECENT_CHANGES"

# ConnectorQuery is a closed union discriminated by `capability`:
ConnectorQuery = Annotated[
    MetricsRangeQuery | MetricsInstantQuery | LogsSearch | K8sEventsQuery
    | K8sWorkloadStateQuery | K8sRolloutHistoryQuery | GitRecentChangesQuery,
    Field(discriminator="capability"),
]                                                    # each has `capability` and `range: TimeRange`

class ExecutionContext(FrozenModel):
    investigation_id: uuid.UUID
    scope: ServiceScope
    connection: ConnectionRef
    timeout: timedelta                               # enforced by the caller with asyncio.timeout(...)
    max_results: int
    page_token: str | None = None
    # Cancellation (kill switch) = asyncio task cancellation; no token object.

class ConnectorResult(FrozenModel):
    status: ResultStatus                             # OK | EMPTY | PARTIAL
    executed_query: str                              # exact query/request as executed (FR-007)
    range: TimeRange
    records: tuple[ResultRecord, ...]                # typed: Series, LogLine, K8sEvent, WorkloadState, Rollout, Commit
    next_page_token: str | None                      # None when no more pages
    source_link: AnyUrl                              # reproducible link (SC-006)
    metadata: Mapping[str, str]

# roottrail_connectors/spi/errors.py
class ConnectorError(Exception): ...                 # base; message never holds secrets or bodies (C9)
class RetryableConnectorError(ConnectorError): ...   # transient: may be retried by the caller
class PermanentConnectorError(ConnectorError): ...   # not retried
class SourceUnavailable(RetryableConnectorError): ...
class SourceTimeout(RetryableConnectorError): ...
class SourceRejected(PermanentConnectorError): ...
class QueryInvalid(PermanentConnectorError): ...
class ScopeViolation(PermanentConnectorError): ...
class ReadOnlyViolation(PermanentConnectorError): ...
```

The six concrete exception classes are the closed set; an
implementation never raises anything else from `execute` (other exceptions are wrapped, with
`raise ... from None` so no response body or credential leaks through the chain, C9).

Deadline and cancellation: the caller (`PolicyEnforcingConnector`) runs `execute` inside
`async with asyncio.timeout(ctx.timeout.total_seconds())`; the kill switch cancels the investigation
task. Implementations must not shield the network call from cancellation, must close their HTTP
response / subprocess on `CancelledError` and `TimeoutError`, and surface both as `SourceTimeout`
(re-raising `CancelledError` itself when the task is being cancelled, so asyncio semantics hold).

Wire-level guards for non-HTTP connectors (C7): `roottrail_connectors/spi/guards.py` defines two
Protocols, `CallGuard.check(verb: str, resource: str) -> None` (Kubernetes) and
`ArgvGuard.check(argv: Sequence[str]) -> None` (git), each raising `ReadOnlyViolation` for anything
outside the allow-lists below. `roottrail_safety.policy` implements them and
`roottrail_app.wiring` injects them into the Kubernetes and git connectors, which call them before
every request or subprocess, so `connectors` never imports `safety` (research R21). HTTP-based
connectors are guarded by the `ReadOnlyGuard` httpx transport/event hook instead.

## Behavioural guarantees (each covered by `ConnectorContractSuite`)

| # | Guarantee | Contract test case |
|---|---|---|
| C1 | Success returns `OK` with typed records and the exact executed query | `test_success_returns_records_and_executed_query` |
| C2 | No data returns `EMPTY` (not an exception) | `test_empty_returns_empty_status` |
| C3 | Backend 5xx / connection refused → `SourceUnavailable`; 4xx query error → `QueryInvalid` | `test_error_*` |
| C4 | Respects `ctx.timeout` and task cancellation (kill switch) → `SourceTimeout` within timeout + 1 s | `test_timeout_*`, `test_cancel_*` |
| C5 | Pagination: `max_results` respected; `next_page_token` round-trips; final page has `None` token | `test_pagination_*` |
| C6 | Queries outside `ctx.scope` (namespace, index pattern, label matcher, repo) → `ScopeViolation` before any network call | `test_scope_*` |
| C7 | Only allow-listed read operations reach the wire; anything else → `ReadOnlyViolation`, recorded as `EXTERNAL_CALL_BLOCKED` | `test_read_only_guard_*` |
| C8 | Records are size-capped (`max_results`, per-record byte cap) and flagged `truncated` | `test_caps_*` |
| C9 | No credentials, tokens or raw response bodies in exceptions (message, `__cause__`, `__context__`) or logs | `test_no_secrets_in_errors` |

`ConnectorContractSuite` is a pytest base class in
`backend/packages/connectors/src/roottrail_connectors/testing/contract.py`. Each implementation's
test module subclasses it and provides fixtures for the connector under test and its stub backend:
respx (httpx mocking) or pytest-httpserver (real local HTTP stub) for Prometheus and
Elasticsearch/OpenSearch, the `kubernetes` client against a k3s Testcontainer plus pytest-httpserver
stubs for Kubernetes, and a local bare repository mirror for git.

Redaction is **not** the connector's job: the `RedactingConnector` decorator
(`roottrail_safety.redaction`) wraps every connector, and the `PolicyEnforcingConnector` decorator
(`roottrail_safety.policy`) enforces scope, budget, deadline and kill switch around it;
`TracingConnector` is in `roottrail_safety.trace`. Decorator order (outermost first):
`PolicyEnforcingConnector → TracingConnector → RedactingConnector → <implementation>`.

## Read-only allow-lists (C7)

| Connector | Allowed wire operations |
|---|---|
| prometheus | `GET`/`POST /api/v1/query`, `/api/v1/query_range`, `GET /api/v1/series`, `/api/v1/labels`, `/api/v1/label/*/values` |
| elasticsearch / opensearch | `POST/GET /{indexPattern}/_search`, `GET /_cat/indices` (health), `POST /_search/scroll` is not used (`search_after` instead) |
| kubernetes | `get`, `list` on pods, events, deployments, replicasets, statefulsets, daemonsets, nodes, namespaces; never `secrets`; no `watch`, `create`, `patch`, `delete`, `exec`, `logs` streaming |
| git | `fetch` (read-only deploy key/token) to refresh the mirror; local `git log`, `git show`, `git diff` (incl. `--stat`), `git rev-parse`, `git cat-file` on the read-only mirror. Invoked through the allow-listed subprocess wrapper in `roottrail_connectors.git`: fixed argv built from the allow-list (subcommand and flags; user values only as validated refs/paths after `--`), no shell, `GIT_CONFIG_NOSYSTEM=1`, `GIT_TERMINAL_PROMPT=0`, protocol allow-list (`GIT_ALLOW_PROTOCOL=https:ssh`); any other subcommand → `ReadOnlyViolation` |
| alertsource (not an evidence connector; acknowledgement tracking, FR-036, research R20) | Alertmanager `GET /api/v2/silences`; Grafana built-in Alertmanager `GET /api/alertmanager/grafana/api/v2/silences`; nothing else |

## Implementations at MVP

Sub-packages of `roottrail_connectors`: `prometheus` (httpx), `elasticsearch` (elasticsearch-py 8.x
and opensearch-py; serves both `elasticsearch` and `opensearch` types), `kubernetes` (official
`kubernetes` client, read-only RBAC), `git` (git CLI wrapper above), plus `FixtureConnector` in
`roottrail_connectors/testing/fixture.py` (test/eval only: serves recorded results for replay, R17;
the `testing` sub-package is excluded from the wheel, so it is never in the runtime image). The
`alertsource` sub-package (read-only silences reader for acknowledgements, httpx) is not an evidence
`Connector` (it implements the `roottrail_domain.ports` protocol `SilenceSource`), but it calls an
external system, so it is a connector for the constitution's contract-test rule and uses the same
read-only guard. Its contract test (`test_silences_reader_contract.py`, respx or pytest-httpserver
stubbing Alertmanager and Grafana's built-in Alertmanager) covers:

| # | Applies | Silences reader case |
|---|---|---|
| C1 | yes | active and expired silences parsed into typed records with matchers, `startsAt`, `createdBy`, and the exact request as executed |
| C2 | yes | `[]` → empty result, not an exception |
| C3 | yes | 5xx / connection refused → `SourceUnavailable`; 4xx → `QueryInvalid` |
| C4 | yes | timeout and cancellation (kill switch) → `SourceTimeout` within timeout + 1 s |
| C5 | **N/A** | the Alertmanager v2 `GET /api/v2/silences` API (and Grafana's) has no paging parameters and returns the full list; the reader instead caps the list (C8) and the poller narrows by `filter` matchers |
| C6 | **N/A** | no per-service scope: the reader only reads the configured alert-source instances (`roottrail.alert-sources.<name>`) |
| C7 | yes | only the two `GET` paths above reach the wire; any other method/path → `ReadOnlyViolation` + `EXTERNAL_CALL_BLOCKED` |
| C8 | yes | at most `max_results` silences (default 1,000) per read, flagged `truncated` |
| C9 | yes | no credentials, tokens or raw bodies in exceptions or logs |
