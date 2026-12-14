"""T180: `/mcp` against real Postgres (contracts/mcp-tools.md, research R18, plan P3, P15).

The API app (`create_app` with test resources, its lifespan running the MCP session manager) holds
no `ConnectorRegistry`: a tool call is enqueued as a `MCP_TOOL_CALL` worker call and executed by
`roottrail-worker` executors (two `WorkerCallExecutor`s with the MCP tool executor over fixture
connectors behind the real policy → tracing → redaction decorators).

- 401 without a bearer token, with a session cookie only, or with a token the IdP did not sign;
  403 without the operator role;
- `tools/list` equals the seven read-only tools of contracts/mcp-tools.md;
- invalid arguments → tool error `INVALID_ARGUMENTS` and no `WorkerCall` row; a service the
  caller's groups do not own → `ACCESS_DENIED`;
- a valid call is executed by a worker replica (its `lease_owner`), redacted (no canary);
- the ad-hoc budget (20 calls / 10 min per caller and service) holds across two executors;
- an out-of-scope query → `POLICY_DENIED`; an active kill switch → `KILL_SWITCH_ACTIVE`;
- with no worker running the call returns `TIMEOUT` and the row is `CANCELLED`;
- a call charged to an `investigationId` spends that investigation's budget (verifier reserve
  held back) and is traced in its trace chain.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
from pydantic import AnyHttpUrl, AnyUrl, SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from roottrail_app.api.services import ServiceWriteBody
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.connector_settings import ConnectionSettings, ConnectorsSettings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.mcp_settings import McpSettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.config.security_settings import (
    OidcSettings,
    RoleGroupSettings,
    SecuritySettings,
)
from roottrail_app.config.worker_call_settings import WorkerCallSettings
from roottrail_app.jobs.onboard import onboard
from roottrail_app.mcp.server import McpEndpoint
from roottrail_app.mcp.tool_executor import McpToolExecutor
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.oidc import OidcClient
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, SessionLifetimes
from roottrail_app.testing.oidc_stub import CLIENT_ID, CLIENT_SECRET, ISSUER, REDIRECT_URI, OidcStub
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_app.wiring.connector_wiring import (
    ConnectionDefinition,
    ConnectorRegistry,
    RunBinding,
    SafetyDecorators,
    build_connector_registry,
)
from roottrail_app.workercall.adhoc_trace import AdHocTraceRouter
from roottrail_app.workercall.client import WorkerCallClient
from roottrail_app.workercall.executor import WorkerCallExecutor
from roottrail_app.workercall.listener import NotificationListener
from roottrail_app.workercall.sanitizer import RedactingResultSanitizer
from roottrail_app.workercall.tables import (
    WORKER_CALL_CHANNEL,
    WORKER_CALL_DONE_CHANNEL,
    worker_call,
)
from roottrail_connectors.spi import (
    Connector,
    ConnectorResult,
    MetricsInstantQuery,
    ResultStatus,
    SamplePoint,
    Series,
    TimeRange,
)
from roottrail_connectors.testing.fixture_connector import FixtureConnector, FixtureRecording
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import WorkerCallKind
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState, service_scope
from roottrail_safety.policy import PolicyEnforcingConnector, ScopeValidator
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor, RedactingConnector
from roottrail_safety.trace import (
    AuditEventStore,
    SessionTraceWriter,
    TraceRedactionFailureSink,
    TraceStepStore,
    TracingConnector,
)

pytestmark = pytest.mark.integration

SERVICE: Final = "mcp-tools-svc"
OTHER_SERVICE: Final = "mcp-tools-other"
NAMESPACE: Final = "demo"
PROMQL: Final = f'up{{namespace="{NAMESPACE}"}}'
OPERATORS: Final = "rt-operators"
VIEWERS: Final = "rt-viewers"
TEAM: Final = "team-mcp"
CANARY: Final = "AKIAIOSFODNN7CANARYQ"  # AWS access key id shape: must never reach the row
CONTRACT_TOOLS: Final = {
    "metrics.range_query",
    "metrics.instant_query",
    "logs.search",
    "k8s.events",
    "k8s.workload_state",
    "k8s.rollout_history",
    "git.recent_changes",
}
ACCEPT: Final = "application/json, text/event-stream"
CALL_SETTINGS: Final = WorkerCallSettings(
    mcp_timeout=timedelta(seconds=10), poll_interval=timedelta(milliseconds=100)
)


# --- configuration ---------------------------------------------------------------------------


@pytest.fixture
def settings(
    postgres: RoottrailPostgres, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Settings:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    key = tmp_path / "redaction-hmac"
    key.write_bytes(b"m" * 32)
    return Settings(  # pyright: ignore[reportCallIssue] - the profile comes from the environment
        db=DbSettings(url=SecretStr(postgres.url(DbRole.APP))),
        redaction=RedactionSettings(hmac_key_file=key),
        connectors=ConnectorsSettings(connections={"prom": ConnectionSettings(type="prometheus")}),
    )


def service_body(key: str, groups: list[str]) -> dict[str, Any]:
    return {
        "key": key,
        "displayName": f"{key} (MCP)",
        "postingMode": "SHADOW",
        "shadowChannel": "rtmcpchannel00000000000001",
        "dataSources": [
            {
                "kind": "METRICS",
                "connectorType": "prometheus",
                "connectionRef": "prom",
                "scope": {
                    "required_matchers": [{"label": "namespace", "op": "=", "value": NAMESPACE}]
                },
            }
        ],
        "routingRules": [
            {"priority": 1, "matchers": [{"label": "service", "op": "=", "value": key}]}
        ],
        "budget": {"maxTokens": 40000, "maxToolCalls": 10},
        "owningGroups": groups,
        "enabled": False,  # no intake routing needed; MCP tools serve any configured service
    }


@pytest.fixture
async def services(settings: Settings, app_engine: AsyncEngine) -> dict[str, uuid.UUID]:
    await onboard(settings, ServiceWriteBody.model_validate(service_body(SERVICE, [TEAM])))
    await onboard(
        settings, ServiceWriteBody.model_validate(service_body(OTHER_SERVICE, ["someone-else"]))
    )
    async with app_engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT key, id FROM roottrail.service WHERE key IN (:a, :b)"),
            {"a": SERVICE, "b": OTHER_SERVICE},
        )
        return {str(k): v for k, v in rows.all()}


# --- the API ----------------------------------------------------------------------------------


@dataclass(slots=True)
class Api:
    client: httpx.AsyncClient
    stub: OidcStub

    def token(self, subject: str, groups: list[str], **overrides: Any) -> str:
        return self.stub.id_token({"sub": subject, "groups": groups, **overrides})

    async def rpc(
        self, method: str, params: dict[str, Any], *, token: str | None, **headers: str
    ) -> httpx.Response:
        sent = {"Accept": ACCEPT, "Content-Type": "application/json", **headers}
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return await self.client.post("/mcp", content=json.dumps(body), headers=sent)

    async def call(self, subject: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = await self.rpc(
            "tools/call",
            {"name": tool, "arguments": arguments},
            token=self.token(subject, [OPERATORS, TEAM]),
        )
        assert response.status_code == 200, response.text
        return response.json()["result"]


@asynccontextmanager
async def running_api(
    engine: AsyncEngine, postgres: RoottrailPostgres, call_settings: WorkerCallSettings
) -> AsyncGenerator[Api]:
    stub = OidcStub()
    oidc = OidcClient(
        OidcSettings(
            issuer=AnyHttpUrl(ISSUER),
            client_id=CLIENT_ID,
            client_secret=SecretStr(CLIENT_SECRET),
            redirect_uri=AnyHttpUrl(REDIRECT_URI),
        ),
        transport=stub.transport,
    )
    security_settings = SecuritySettings(
        roles=RoleGroupSettings(operator=(OPERATORS,), viewer=(VIEWERS,))
    )
    lifetimes = SessionLifetimes(
        login_timeout=timedelta(minutes=10),
        idle_timeout=timedelta(minutes=30),
        absolute_timeout=timedelta(hours=8),
    )
    roles = RoleMapper.from_settings(security_settings)
    access = GroupServiceAccessPolicy(engine, platform_operator_group=None)
    listener = NotificationListener(postgres.conninfo(DbRole.APP), [WORKER_CALL_DONE_CHANNEL])
    worker_calls = WorkerCallClient(engine, call_settings, listener=listener)
    resources = ApiResources(
        security=SecurityServices(
            session_store=InMemorySessionStore(lifetimes),
            lifetimes=lifetimes,
            role_mapper=roles,
            access_policy=access,
            service_keys=PostgresServiceKeyLookup(engine),
            oidc=oidc,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        engine=engine,
        listener=listener,
        worker_calls=worker_calls,
        mcp=McpEndpoint(
            engine=engine,
            oidc=oidc,
            role_mapper=roles,
            access_policy=access,
            worker_calls=worker_calls,
            settings=McpSettings(),
        ),
    )
    app = create_app(resources)
    async with app.router.lifespan_context(app):
        assert await listener.wait_listening(10)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://roottrail-int.test"
        ) as client:
            yield Api(client=client, stub=stub)
    await listener.stop()
    await oidc.aclose()


# --- the worker -------------------------------------------------------------------------------


def recorded(now: datetime) -> FixtureConnector:
    at = TimeRange(start=now, end=now)
    query = MetricsInstantQuery(data_source="prom", promql=PROMQL, range=at)
    result = ConnectorResult(
        status=ResultStatus.OK,
        executed_query=PROMQL,
        range=at,
        records=(
            Series(
                labels={"namespace": NAMESPACE, "note": f"key {CANARY}"},
                points=(SamplePoint(timestamp=now, value=1.0),),
            ),
        ),
        next_page_token=None,
        source_link=AnyUrl("https://prometheus.example.com/graph?g0.expr=up"),
        metadata={},
    )
    return FixtureConnector(
        [FixtureRecording(query=query, result=result)],
        connector_type="prometheus",
        match_ignoring_range=True,
    )


@dataclass(slots=True)
class Worker:
    registry: ConnectorRegistry
    kill_state: KillSwitchState
    redactor: PipelineRedactor


def build_worker(engine: AsyncEngine, now: datetime) -> Worker:
    """The worker's connector path as `build_investigation_runtime` wires it (T052, T181a)."""
    redactor = PipelineRedactor(HmacPseudonymiser(b"m" * 32))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    writer = AdHocTraceRouter(
        SessionTraceWriter(sessions, TraceStepStore(redactor), AuditEventStore(redactor))
    )
    kill_state = KillSwitchState(SystemClock(), monotonic=lambda: 0.0)  # never stale
    kill_state.apply_snapshot({})
    guard = KillSwitchGuard(kill_state)
    validator = ScopeValidator(SystemClock())

    def policy(inner: Connector, binding: RunBinding) -> Connector:
        return PolicyEnforcingConnector(
            inner,
            service_id=binding.service_id,
            scope_validator=validator,
            budget=binding.ledger,
            kill_switch=guard,
            writer=writer,
        )

    decorators = SafetyDecorators(
        policy=policy,
        tracing=lambda inner: TracingConnector(inner, writer),
        redacting=lambda inner: RedactingConnector(
            inner, redactor, TraceRedactionFailureSink(writer)
        ),
    )

    def factory(definition: ConnectionDefinition) -> Connector:
        del definition
        return recorded(now)

    registry = build_connector_registry(
        ConnectorsSettings(connections={"prom": ConnectionSettings(type="prometheus")}),
        {"prometheus": factory},
        decorators,
    )
    return Worker(registry=registry, kill_state=kill_state, redactor=redactor)


@asynccontextmanager
async def running_workers(
    engine: AsyncEngine, postgres: RoottrailPostgres, worker: Worker, replicas: int = 2
) -> AsyncGenerator[list[str]]:
    listener = NotificationListener(
        postgres.conninfo(DbRole.APP), [WORKER_CALL_CHANNEL, WORKER_CALL_DONE_CHANNEL]
    )
    listener.start()
    assert await listener.wait_listening(10)
    handler = McpToolExecutor(
        engine,
        worker.registry,
        KillSwitchGuard(worker.kill_state),
        mcp=McpSettings(),
        budget=BudgetSettings(),
        pipeline=PipelineSettings(),
    )
    names = [f"mcp-worker-{i}-{uuid.uuid4().hex[:6]}" for i in range(replicas)]
    executors = [
        WorkerCallExecutor(
            engine,
            CALL_SETTINGS,
            {WorkerCallKind.MCP_TOOL_CALL: handler},
            RedactingResultSanitizer(worker.redactor),
            replica_id=name,
            listener=listener,
        )
        for name in names
    ]
    stop = asyncio.Event()
    tasks = [asyncio.create_task(e.run(stop)) for e in executors]
    try:
        yield names
    finally:
        stop.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)
        await listener.stop()


# --- helpers ----------------------------------------------------------------------------------


def instant_args(service: str = SERVICE, promql: str = PROMQL, **extra: Any) -> dict[str, Any]:
    at = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    return {"serviceKey": service, "dataSource": "prom", "promql": promql, "time": at, **extra}


async def rows_of(engine: AsyncEngine, subject: str) -> list[Any]:
    async with engine.connect() as conn:
        result = await conn.execute(
            select(worker_call)
            .where(worker_call.c.requested_by == subject)
            .order_by(worker_call.c.created_at)
        )
        return list(result.all())


async def external_calls_by(engine: AsyncEngine, actor: str) -> list[Any]:
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT actor, actor_role, investigation_id FROM roottrail.audit_event "
                "WHERE action = 'EXTERNAL_CALL' AND actor = :actor ORDER BY occurred_at"
            ),
            {"actor": actor},
        )
        return list(result.all())


def subject() -> str:
    return f"mcp-user-{uuid.uuid4().hex[:10]}"


# --- authentication and authorisation ---------------------------------------------------------


async def test_bearer_token_and_operator_role_are_required(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    async with running_api(app_engine, postgres, CALL_SETTINGS) as api:
        listing = {"cursor": None}
        no_token = await api.rpc("tools/list", listing, token=None)
        assert no_token.status_code == 401
        assert no_token.headers["www-authenticate"].startswith("Bearer")

        # No session cookie is accepted in place of a bearer token.
        cookie_only = await api.rpc(
            "tools/list", listing, token=None, Cookie="roottrail_session=anything"
        )
        assert cookie_only.status_code == 401

        forged = OidcStub()  # a key the IdP's JWKS does not hold
        bad_signature = forged.id_token({"sub": "mallory", "groups": [OPERATORS]})
        assert (await api.rpc("tools/list", listing, token=bad_signature)).status_code == 401
        wrong_audience = api.token("alice", [OPERATORS], aud="another-client")
        assert (await api.rpc("tools/list", listing, token=wrong_audience)).status_code == 401
        expired = api.token("alice", [OPERATORS], exp=1_000_000)
        assert (await api.rpc("tools/list", listing, token=expired)).status_code == 401

        viewer = api.token("victor", [VIEWERS, TEAM])
        assert (await api.rpc("tools/list", listing, token=viewer)).status_code == 403


async def test_tool_list_equals_the_contract(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    async with running_api(app_engine, postgres, CALL_SETTINGS) as api:
        response = await api.rpc("tools/list", {}, token=api.token("olga", [OPERATORS]))
        assert response.status_code == 200, response.text
        tools = response.json()["result"]["tools"]
    assert {t["name"] for t in tools} == CONTRACT_TOOLS  # read-only only: no write tools
    for tool in tools:
        properties = tool["inputSchema"]["properties"]
        assert {"investigationId", "serviceKey"} <= properties.keys()


# --- arguments, access and execution ----------------------------------------------------------


async def test_invalid_arguments_and_foreign_services_enqueue_nothing(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, services: dict[str, uuid.UUID]
) -> None:
    del services
    who = subject()
    async with running_api(app_engine, postgres, CALL_SETTINGS) as api:
        missing_promql = instant_args()
        del missing_promql["promql"]
        bad = await api.call(who, "metrics.instant_query", missing_promql)
        assert bad["isError"] is True
        assert bad["structuredContent"]["error"] == "INVALID_ARGUMENTS"

        extra = await api.call(who, "metrics.instant_query", instant_args(write=True))
        assert extra["structuredContent"]["error"] == "INVALID_ARGUMENTS"

        no_target = instant_args()
        del no_target["serviceKey"]
        assert (await api.call(who, "metrics.instant_query", no_target))["structuredContent"][
            "error"
        ] == "INVALID_ARGUMENTS"

        foreign = await api.call(who, "metrics.instant_query", instant_args(OTHER_SERVICE))
        assert foreign["structuredContent"]["error"] == "ACCESS_DENIED"
        unknown = await api.call(who, "metrics.instant_query", instant_args("no-such-service"))
        assert unknown["structuredContent"]["error"] == "ACCESS_DENIED"
    assert await rows_of(app_engine, who) == []


async def test_a_valid_call_is_executed_by_the_worker(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, services: dict[str, uuid.UUID]
) -> None:
    who = subject()
    worker = build_worker(app_engine, datetime.now(UTC))
    async with (
        running_api(app_engine, postgres, CALL_SETTINGS) as api,
        running_workers(app_engine, postgres, worker) as replicas,
    ):
        result = await api.call(who, "metrics.instant_query", instant_args())
    assert result.get("isError") is not True, result
    content = result["structuredContent"]
    assert content["status"] == "OK"
    assert content["executedQuery"] == PROMQL
    assert len(content["series"]) == 1
    assert CANARY not in json.dumps(result)

    [row] = await rows_of(app_engine, who)
    assert row.kind == "MCP_TOOL_CALL"
    assert row.status == "SUCCEEDED"
    assert row.service_id == services[SERVICE]
    assert row.investigation_id is None
    assert row.tool == "metrics.instant_query"
    assert row.lease_owner in replicas  # executed by a worker, not by the API process
    assert CANARY not in json.dumps(row.result)

    # The read reached the source once: its EXTERNAL_CALL audit event names the MCP caller
    # (T188 smoke finding: it used to say `system`) and no investigation.
    audits = await external_calls_by(app_engine, who)
    assert [(a.actor_role, a.investigation_id) for a in audits] == [("OPERATOR", None)]


async def test_out_of_scope_and_kill_switch_are_refused_by_the_worker(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, services: dict[str, uuid.UUID]
) -> None:
    who = subject()
    worker = build_worker(app_engine, datetime.now(UTC))
    async with (
        running_api(app_engine, postgres, CALL_SETTINGS) as api,
        running_workers(app_engine, postgres, worker),
    ):
        # No namespace matcher: outside the service scope (the policy decorator refuses it).
        no_matcher = await api.call(who, "metrics.instant_query", instant_args(promql="up"))
        assert no_matcher["structuredContent"]["error"] == "POLICY_DENIED"
        # A data source the service scope does not list.
        other_source = await api.call(
            who, "metrics.instant_query", {**instant_args(), "dataSource": "thanos"}
        )
        assert other_source["structuredContent"]["error"] == "POLICY_DENIED"

        worker.kill_state.apply_snapshot({service_scope(services[SERVICE]): True})
        stopped = await api.call(who, "metrics.instant_query", instant_args())
        assert stopped["structuredContent"]["error"] == "KILL_SWITCH_ACTIVE"
        worker.kill_state.apply_snapshot({"GLOBAL": True})
        stopped = await api.call(who, "metrics.instant_query", instant_args())
        assert stopped["structuredContent"]["error"] == "KILL_SWITCH_ACTIVE"
        worker.kill_state.apply_snapshot({})
        resumed = await api.call(who, "metrics.instant_query", instant_args())
        assert resumed.get("isError") is not True, resumed
    statuses = [(r.status, r.error_code) for r in await rows_of(app_engine, who)]
    assert statuses == [
        ("FAILED", "POLICY_DENIED"),
        ("FAILED", "POLICY_DENIED"),
        ("FAILED", "KILL_SWITCH_ACTIVE"),
        ("FAILED", "KILL_SWITCH_ACTIVE"),
        ("SUCCEEDED", None),
    ]


async def test_adhoc_budget_holds_across_two_executors(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, services: dict[str, uuid.UUID]
) -> None:
    del services
    who = subject()
    limit = McpSettings().adhoc_max_tool_calls
    assert limit == 20
    worker = build_worker(app_engine, datetime.now(UTC))
    async with (
        running_api(app_engine, postgres, CALL_SETTINGS) as api,
        running_workers(app_engine, postgres, worker) as replicas,
    ):
        results = await asyncio.gather(
            *(api.call(who, "metrics.instant_query", instant_args()) for _ in range(limit + 3))
        )
        errors = [r["structuredContent"].get("error") for r in results if r.get("isError")]
        assert len(results) - len(errors) == limit
        assert errors == ["BUDGET_EXHAUSTED"] * 3
        # Another caller has a budget of their own.
        other = await api.call(subject(), "metrics.instant_query", instant_args())
        assert other.get("isError") is not True
    rows = await rows_of(app_engine, who)
    assert {r.lease_owner for r in rows if r.status == "SUCCEEDED"} == set(replicas)


async def test_without_a_worker_the_call_times_out_and_is_cancelled(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, services: dict[str, uuid.UUID]
) -> None:
    del services
    who = subject()
    quick = WorkerCallSettings(
        mcp_timeout=timedelta(seconds=1), poll_interval=timedelta(milliseconds=100)
    )
    async with running_api(app_engine, postgres, quick) as api:
        result = await api.call(who, "metrics.instant_query", instant_args())
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "TIMEOUT"
    [row] = await rows_of(app_engine, who)
    assert row.status == "CANCELLED"
    assert row.result is None


async def test_a_call_charged_to_an_investigation_spends_its_budget(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, services: dict[str, uuid.UUID]
) -> None:
    """`investigationId`: the investigation's ledger (limits and start from its budget snapshot,
    its checkpointed tool calls spent; the verifier reserve stays held back) and its trace."""
    who = subject()
    investigation_id = uuid.uuid4()
    now = datetime.now(UTC)
    snapshot = {
        "wallClockS": 480,
        "maxTokens": 40000,
        "maxToolCalls": 5,  # 1 spent + 3 verifier reserve: one call left for MCP
        "maxRounds": 3,
        "startedAt": now.isoformat(),
    }
    async with app_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
                "severity_rank, group_opened_at, first_alert_at, queued_at, started_at, "
                "completed_at, budget_snapshot, usage) VALUES (:id, :service, 'COMPLETED', 'RCA',"
                " 1, :now, :now, :now, :now, :now, CAST(:snapshot AS jsonb), "
                "CAST(:usage AS jsonb))"
            ),
            {
                "id": investigation_id,
                "service": services[SERVICE],
                "now": now,
                "snapshot": json.dumps(snapshot),
                "usage": json.dumps({"tool_calls": 1}),
            },
        )
    worker = build_worker(app_engine, now)
    arguments = {**instant_args(), "investigationId": str(investigation_id)}
    del arguments["serviceKey"]
    async with (
        running_api(app_engine, postgres, CALL_SETTINGS) as api,
        running_workers(app_engine, postgres, worker),
    ):
        first = await api.call(who, "metrics.instant_query", arguments)
        assert first.get("isError") is not True, first
        second = await api.call(who, "metrics.instant_query", arguments)
        assert second["structuredContent"]["error"] == "BUDGET_EXHAUSTED"
    rows = await rows_of(app_engine, who)
    assert [r.investigation_id for r in rows] == [investigation_id] * 2
    async with app_engine.connect() as conn:
        steps = (
            await conn.execute(
                text(
                    "SELECT phase, type FROM roottrail.trace_step WHERE investigation_id = :id "
                    "ORDER BY seq"
                ),
                {"id": investigation_id},
            )
        ).all()
    assert [(s.phase, s.type) for s in steps] == [
        ("CONTROL", "TOOL_CALL"),
        ("CONTROL", "TOOL_RESULT"),
    ]
    audits = await external_calls_by(app_engine, who)
    assert [(a.actor_role, a.investigation_id) for a in audits] == [("OPERATOR", investigation_id)]
