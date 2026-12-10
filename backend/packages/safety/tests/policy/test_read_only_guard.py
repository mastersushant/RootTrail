"""Read-only guard (connector-spi C7): anything off the allow-lists is blocked with
``ReadOnlyViolation``, recorded as ``POLICY_DECISION(deny)`` and ``EXTERNAL_CALL_BLOCKED``."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    LabelMatcher,
    MatchOp,
    MetricsRangeQuery,
    MetricsScope,
    ReadOnlyViolation,
    ServiceScope,
    TimeRange,
)
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AuditAction, AuditClassification, BudgetLimits, TraceStepType
from roottrail_safety.budget import BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.policy import (
    ELASTICSEARCH_RULES,
    PROMETHEUS_RULES,
    GitArgvGuard,
    KubernetesCallGuard,
    PolicyEnforcingConnector,
    ReadOnlyGuard,
    ReadOnlyTransport,
    ScopeValidator,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

PROM = ReadOnlyGuard("prometheus", PROMETHEUS_RULES, allowed_hosts=["prom"])
ES = ReadOnlyGuard("elasticsearch", ELASTICSEARCH_RULES, allowed_hosts=["es"])


@pytest.mark.parametrize(
    ("guard", "method", "url"),
    [
        (PROM, "GET", "http://prom:9090/api/v1/query?query=up"),
        (PROM, "POST", "http://prom:9090/api/v1/query_range"),
        (PROM, "GET", "http://prom:9090/api/v1/series"),
        (PROM, "GET", "http://prom:9090/api/v1/labels"),
        (PROM, "GET", "http://prom:9090/api/v1/label/job/values"),
        (ES, "POST", "http://es:9200/logs-checkout-*/_search"),
        (ES, "GET", "http://es:9200/_cat/indices"),
    ],
)
def test_allow_listed_http_operations_pass(guard: ReadOnlyGuard, method: str, url: str) -> None:
    guard.check(method, url)


@pytest.mark.parametrize(
    ("guard", "method", "url"),
    [
        (PROM, "DELETE", "http://prom:9090/api/v1/query"),
        (PROM, "POST", "http://prom:9090/api/v1/admin/tsdb/delete_series"),
        (PROM, "PUT", "http://prom:9090/api/v1/series"),
        (PROM, "POST", "http://prom:9090/api/v1/series"),
        (PROM, "GET", "http://prom:9090/api/v1/query/../admin/tsdb/snapshot"),
        (PROM, "GET", "http://prom:9090/api/v1/%2e%2e/admin"),
        (PROM, "GET", "http://prom:9090/-/quit"),
        (ES, "DELETE", "http://es:9200/logs-checkout-1"),
        (ES, "POST", "http://es:9200/logs-checkout-1/_doc"),
        (ES, "POST", "http://es:9200/_search/scroll"),
        (ES, "POST", "http://es:9200/_all/_delete_by_query"),
        (ES, "POST", "http://es:9200/logs/_update_by_query"),
        (ES, "PUT", "http://es:9200/_cluster/settings"),
        (ES, "GET", "http://es:9200/_security/user"),
        (ES, "POST", "http://es:9200/*/_search"),
        (ES, "POST", "http://es:9200/**/_search"),
        (ES, "POST", "http://es:9200/%2A/_search"),
        (ES, "POST", "http://es:9200/.security-7/_search"),
        (ES, "POST", "http://es:9200/.kibana/_search"),
        (ES, "POST", "http://es:9200/*security*/_search"),
        (ES, "POST", "http://es:9200/?/_search"),
        (ES, "POST", "http://es:9200/_all/_search"),
        (PROM, "GET", "http://169.254.169.254:9090/api/v1/query"),
    ],
)
def test_non_allow_listed_http_operations_blocked(
    guard: ReadOnlyGuard, method: str, url: str
) -> None:
    with pytest.raises(ReadOnlyViolation) as raised:
        guard.check(method, url)
    assert raised.value.operation is not None
    assert raised.value.operation.startswith(method)


def test_base_path_and_host_pinning() -> None:
    guard = ReadOnlyGuard(
        "prometheus", PROMETHEUS_RULES, base_path="/prometheus", allowed_hosts=["prom.internal"]
    )
    guard.check("GET", "https://prom.internal/prometheus/api/v1/query")
    with pytest.raises(ReadOnlyViolation):
        guard.check("GET", "https://prom.internal/api/v1/query")
    with pytest.raises(ReadOnlyViolation):
        guard.check("GET", "https://evil.example/prometheus/api/v1/query")


@pytest.mark.parametrize("hosts", [(), [""], ["  "]])
def test_allowed_hosts_are_required(hosts: list[str]) -> None:
    """An empty host allow-list would disable host pinning (SSRF), so it is refused."""
    with pytest.raises(ValueError, match="allowed_hosts"):
        ReadOnlyGuard("prometheus", PROMETHEUS_RULES, allowed_hosts=hosts)


async def test_transport_refuses_redirects() -> None:
    """A 3xx from an allowed host is never followed (even to an allowed path elsewhere)."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.host == "prom":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/api/v1/query"})
        return httpx.Response(200)

    transport = ReadOnlyTransport(PROM, httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
        with pytest.raises(ReadOnlyViolation, match="redirect"):
            await client.get("http://prom:9090/api/v1/query")
    assert [r.url.host for r in sent] == ["prom"]


async def test_event_hook_refuses_redirects() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(307, headers={"Location": "http://prom:9090/api/v1/labels"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        event_hooks={"request": [PROM.event_hook], "response": [PROM.response_event_hook]},
    ) as client:
        with pytest.raises(ReadOnlyViolation, match="redirect"):
            await client.get("http://prom:9090/api/v1/query")
    assert len(sent) == 1


async def test_transport_blocks_before_the_network() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"status": "success"})

    transport = ReadOnlyTransport(PROM, httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport, base_url="http://prom:9090") as client:
        assert (await client.get("/api/v1/query", params={"query": "up"})).status_code == 200
        with pytest.raises(ReadOnlyViolation):
            await client.post("/api/v1/admin/tsdb/delete_series")
    assert len(sent) == 1


async def test_event_hook_blocks_before_the_network() -> None:
    sent: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
    async with httpx.AsyncClient(
        transport=transport, event_hooks={"request": [ES.event_hook]}
    ) as client:
        with pytest.raises(ReadOnlyViolation):
            await client.delete("http://es:9200/logs-1")
    assert sent == []


@pytest.mark.parametrize(
    ("verb", "resource"), [("get", "pods"), ("list", "events"), ("LIST", "Deployments")]
)
def test_kubernetes_allowed(verb: str, resource: str) -> None:
    KubernetesCallGuard().check(verb, resource)


@pytest.mark.parametrize(
    ("verb", "resource"),
    [
        ("get", "secrets"),
        ("list", "secrets"),
        ("watch", "pods"),
        ("create", "pods"),
        ("delete", "pods"),
        ("patch", "deployments"),
        ("create", "pods/exec"),
        ("get", "pods/exec"),
        ("get", "pods/log"),
        ("get", "configmaps"),
        ("deletecollection", "events"),
    ],
)
def test_kubernetes_blocked(verb: str, resource: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        KubernetesCallGuard().check(verb, resource)


@pytest.mark.parametrize(
    "argv",
    [
        [
            "git",
            "--no-pager",
            "log",
            "--format=%H%x00%s",
            "--since=2026-12-09",
            "main",
            "--",
            "src/api",
        ],
        ["git", "show", "--stat", "--no-patch", "abc1234"],
        ["git", "log", "-n5", "HEAD~3..HEAD@{1}", "main^2"],
        ["git", "diff", "--numstat", "abc1234..def5678", "--", "README.md"],
        ["git", "rev-parse", "--verify", "refs/heads/main"],
        ["git", "cat-file", "-t", "abc1234"],
        ["git", "fetch", "--prune", "origin", "+refs/heads/*:refs/heads/*"],
        ["log", "-n20", "HEAD"],
    ],
)
def test_git_allowed(argv: list[str]) -> None:
    GitArgvGuard().check(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "push", "origin", "main"],
        ["git", "commit", "-m", "x"],
        ["git", "config", "core.sshCommand", "sh"],
        ["git", "-c", "core.sshCommand=touch /tmp/x", "fetch", "origin"],
        ["git", "fetch", "--upload-pack=touch /tmp/x", "origin"],
        ["git", "fetch", "ext::sh -c touch% /tmp/x"],
        ["git", "log", "--output=/etc/passwd"],
        ["git", "diff", "--ext-diff"],
        ["git", "log", "--textconv"],
        ["git", "log", "--", "../../etc/passwd"],
        ["git", "log", "--", "/etc/passwd"],
        ["git", "log", "-c"],
        ["git", "rev-parse", "--", "x"],
        ["git", "gc"],
        ["git", "remote", "add", "x", "y"],
        # The repository is the executor's working directory: no -C / --git-dir / --work-tree.
        ["git", "-C", "/cache/repo.git", "show", "abc1234"],
        ["git", "-C", "/etc", "log"],
        ["git", "--git-dir=/cache/other.git", "log"],
        ["git", "--git-dir", "/cache/other.git", "log"],
        ["git", "--work-tree=/", "log"],
        ["git", "--work-tree", "/", "log"],
        # "rev:path" and ":/text" read blobs outside GitScope.paths.
        ["git", "show", "HEAD:secrets/prod.env"],
        ["git", "cat-file", "-p", "HEAD:secrets/prod.env"],
        ["git", "cat-file", "-p", "main:../x"],
        ["git", "diff", "HEAD:a", "HEAD:b"],
        ["git", "rev-parse", "HEAD:secrets"],
        ["git", "show", ":/password"],
        ["git", "show", ":0:secrets/prod.env"],
        ["git"],
        [],
    ],
)
def test_git_blocked(argv: list[str]) -> None:
    with pytest.raises(ReadOnlyViolation):
        GitArgvGuard().check(argv)


# --- recording through the policy layer ------------------------------------------------------

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


class WriteAttemptingConnector:
    """A connector whose guarded client refuses the call it tries to make."""

    type = "prometheus"
    capabilities = frozenset({Capability.METRICS_RANGE_QUERY})

    def __init__(self) -> None:
        self.sent = 0

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        return HealthStatus(healthy=True, detail="ok", checked_at=NOW)

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        PROM.check("POST", "http://prom:9090/api/v1/admin/tsdb/delete_series")
        self.sent += 1
        raise AssertionError


async def test_blocked_call_is_recorded_as_policy_decision_and_blocked_audit() -> None:
    clock = FixedClock(NOW)
    state = KillSwitchState(clock)
    state.apply_snapshot({})
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"g" * 32)), now=clock.now)
    inner = WriteAttemptingConnector()
    connector = PolicyEnforcingConnector(
        inner,
        service_id=uuid.uuid4(),
        scope_validator=ScopeValidator(clock),
        budget=BudgetLedger(
            BudgetLimits(wall_clock_s=480, max_tokens=50_000, max_tool_calls=5, max_rounds=3),
            BudgetSettings(),
            clock,
        ),
        kill_switch=KillSwitchGuard(state),
        writer=writer,
    )
    ctx = ExecutionContext(
        investigation_id=uuid.uuid4(),
        scope=ServiceScope(
            service_key="svc",
            metrics=(
                MetricsScope(
                    data_source="prom",
                    required_matchers=(LabelMatcher(label="ns", op=MatchOp.EQ, value="a"),),
                ),
            ),
        ),
        connection=ConnectionRef(name="prom", connector_type="prometheus"),
        timeout=timedelta(seconds=5),
        max_results=10,
    )
    query = MetricsRangeQuery(
        data_source="prom",
        promql='up{ns="a"}',
        range=TimeRange(start=NOW - timedelta(minutes=5), end=NOW),
    )
    with pytest.raises(ReadOnlyViolation):
        await connector.execute(query, ctx)
    assert inner.sent == 0
    (step,) = writer.steps(ctx.investigation_id)
    assert step.type is TraceStepType.POLICY_DECISION
    assert step.content["decision"] == "deny"
    (event,) = writer.audit_events
    assert event.action is AuditAction.EXTERNAL_CALL_BLOCKED
    assert event.classification is AuditClassification.BLOCKED
    assert event.after is not None
    assert event.after["operation"] == "POST /api/v1/admin/tsdb/delete_series"
