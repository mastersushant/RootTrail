"""T104: every external call of an investigation is audited; the only writes are approved posts.

FR-006, US7-3, SC-005. A full investigation runs like the T068 end-to-end test (intake → worker →
pipeline with fixture connectors behind the real safety decorators and a fake OpenAI-compatible
model → Mattermost stub). Afterwards, for that investigation:

- every connector call that reached its source and every model call has an `EXTERNAL_CALL` audit
  event classified `READ` (one per call, counted against the trace);
- the only `WRITE`s are Mattermost posts, `approved=true`, one per request the stub received, all
  to the service's configured channel; no unapproved `WRITE`, nothing blocked;
- a post forced to an unconfigured channel through the worker's `ChatWriteGuard` never reaches
  Mattermost and is audited as `EXTERNAL_CALL_BLOCKED`.

The `unapprovedActions` KPI (`GET /api/v1/kpis`, US3/US4) is checked once that route exists.
Silences (Alertmanager silences reader) and Mattermost user lookups are not part of an automatic
investigation yet: their `READ` classification is covered by the guard and callback tests.
"""

import asyncio
import json
import socket
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import httpx2
import psycopg.rows
import pytest
from fastapi import FastAPI
from pydantic import AnyUrl, SecretStr
from pytest_httpserver import HTTPServer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.intake import IntakeEndpoints
from roottrail_app.api.kpis import KpiEndpoint
from roottrail_app.api.services import ServiceWriteBody
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.config.connector_settings import ConnectionSettings, ConnectorsSettings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.mattermost_settings import MattermostSettings
from roottrail_app.config.observability_settings import ObservabilitySettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.jobs.onboard import onboard
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_app.wiring.connector_wiring import ConnectionDefinition, ImplementationFactory
from roottrail_app.wiring.investigation_wiring import (
    InvestigationRuntime,
    build_investigation_runtime,
)
from roottrail_app.worker.runtime import WorkerRuntime
from roottrail_connectors.spi import (
    Connector,
    ConnectorQuery,
    ConnectorResult,
    LogLine,
    LogsSearch,
    MetricsRangeQuery,
    ReadOnlyViolation,
    ResultStatus,
    SamplePoint,
    Series,
    TimeRange,
)
from roottrail_connectors.testing.fixture_connector import FixtureConnector, FixtureRecording
from roottrail_domain.clock import SystemClock
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_knowledge.kpi import KpiQueries
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.policy import ChatTarget, ChatWriteGuard, ChatWriteProfile
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    AuditEvents,
    AuditEventStore,
    ExternalCallAudit,
    SessionTraceWriter,
    TraceStepStore,
)

pytestmark = pytest.mark.integration

SERVICE: Final = "podinfo-audit"
NAMESPACE: Final = "audit"
INDEX: Final = "podinfo-audit-*"
PROMQL: Final = f'sum(rate(http_requests_total{{namespace="{NAMESPACE}",code="500"}}[5m]))'
SHADOW_CHANNEL: Final = "rtauditshadowchannel0000001"
FOREIGN_CHANNEL: Final = "rtforeignchannel00000000001"
BOT_USER: Final = "rtbotuser0000000000000000001"
AM_TOKEN: Final = "am-token-audit-0123456789"  # noqa: S105 - test-only token
AM_URL: Final = "/api/v1/intake/alertmanager?source=audit-alertmanager"
LINK: Final = "https://grafana.example.com/explore?audit=1"
MODEL_BASE: Final = "http://10.0.0.6:8000/v1"
CONNECTOR_TYPES: Final = ("prometheus", "elasticsearch")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup for {host}")


def _result(query: ConnectorQuery, records: list[Any]) -> ConnectorResult:
    return ConnectorResult(
        status=ResultStatus.OK,
        executed_query=f"recorded:{query.capability.value}",
        range=query.range,
        records=tuple(records),
        next_page_token=None,
        source_link=AnyUrl(LINK),
        metadata={},
    )


def fixture_factories(now: datetime) -> Mapping[str, ImplementationFactory]:
    window = TimeRange(start=now - timedelta(minutes=40), end=now)
    metrics = MetricsRangeQuery(data_source="prom", promql=PROMQL, range=window)
    logs = LogsSearch(data_source="logs", index_pattern=INDEX, query="level:error", range=window)
    series = Series(
        labels={"namespace": NAMESPACE, "code": "500"},
        points=tuple(
            SamplePoint(timestamp=window.start + timedelta(minutes=5 * i), value=float(i > 4) * 9)
            for i in range(8)
        ),
    )
    line = LogLine(timestamp=now - timedelta(minutes=5), message="checkout failed", index="l-1")
    recorded = {
        "prom": [FixtureRecording(query=metrics, result=_result(metrics, [series]))],
        "logs": [FixtureRecording(query=logs, result=_result(logs, [line]))],
    }

    def factory(definition: ConnectionDefinition) -> Connector:
        return FixtureConnector(
            recorded[definition.ref.name],
            connector_type=definition.ref.connector_type,
            match_ignoring_range=True,
            source_link=LINK,
        )

    return {"prometheus": factory, "elasticsearch": factory}


class FakeModel:
    """Answers each structured-output request by the schema it asks for."""

    def __init__(self) -> None:
        self.requests: list[str] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        raw = request.content.decode()
        self.requests.append(raw)
        body: dict[str, Any] = json.loads(raw)
        content = json.dumps(self._output(json.dumps(body.get("response_format", {}))))
        return httpx2.Response(
            200,
            json={
                "id": "cmpl-audit",
                "object": "chat.completion",
                "created": 1,
                "model": "open-audit",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
                "usage": {"prompt_tokens": 300, "completion_tokens": 80, "total_tokens": 380},
            },
        )

    @staticmethod
    def _output(schema: str) -> dict[str, Any]:
        now = datetime.now(UTC)
        start, end = (now - timedelta(minutes=40)).isoformat(), now.isoformat()
        if '"verdict"' in schema:
            return {
                "hypothesisRank": 1,
                "predictions": [
                    {"prediction": "errors rise", "status": "CONFIRMED", "evidence": ["E2"]}
                ],
                "verdict": "SUPPORTED",
                "contradictingEvidence": [],
                "notes": "the error rate rises",
            }
        if '"hypotheses"' in schema:
            return {
                "hypotheses": [
                    {
                        "claim": "The checkout handler fails on every request",
                        "mechanism": "an exception in the handler",
                        "category": "CODE",
                        "citations": ["E2", "E3"],
                        "fromMemoryEntry": None,
                        "confidence": 0.7,
                        "nextSteps": ["inspect the handler"],
                    }
                ]
            }
        if '"sentences"' in schema:
            return {"sentences": [{"text": "The handler most likely fails.", "hypotheses": ["H1"]}]}
        if '"intents"' in schema:
            return {
                "done": True,
                "intents": [
                    {
                        "tool": "metrics.range_query",
                        "args": {
                            "dataSource": "prom",
                            "promql": PROMQL,
                            "start": start,
                            "end": end,
                        },
                        "reason": "error rate",
                    },
                    {
                        "tool": "logs.search",
                        "args": {
                            "dataSource": "logs",
                            "indexPattern": INDEX,
                            "query": "level:error",
                            "start": start,
                            "end": end,
                        },
                        "reason": "error logs",
                    },
                ],
            }
        raise AssertionError(f"unexpected structured output request: {schema[:200]}")


MODELS: Final[dict[str, Any]] = {
    "profiles": {
        "large": {"base-url": MODEL_BASE, "model": "open-audit", "max-tokens": 2048},
        "embedder": {"base-url": MODEL_BASE, "model": "embed", "dimensions": 4},
    },
    "routes": {
        "planner": "large",
        "analyst": "large",
        "verifier": "large",
        "summarizer": "large",
        "embedding": "embedder",
    },
}

SERVICE_BODY: Final[dict[str, Any]] = {
    "key": SERVICE,
    "displayName": "podinfo (audit)",
    "postingMode": "SHADOW",
    "shadowChannel": SHADOW_CHANNEL,
    "dataSources": [
        {
            "kind": "METRICS",
            "connectorType": "prometheus",
            "connectionRef": "prom",
            "scope": {"required_matchers": [{"label": "namespace", "op": "=", "value": NAMESPACE}]},
        },
        {
            "kind": "LOGS",
            "connectorType": "elasticsearch",
            "connectionRef": "logs",
            "scope": {"index_patterns": [INDEX]},
        },
    ],
    "routingRules": [
        {"priority": 2, "matchers": [{"label": "service", "op": "=", "value": SERVICE}]}
    ],
    "budget": {"maxTokens": 40000, "maxToolCalls": 10},
    "owningGroups": ["team-a"],
    "enabled": True,
}


def webhook(now: datetime) -> dict[str, Any]:
    return {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "AuditHighErrorRate",
                    "namespace": NAMESPACE,
                    "service": SERVICE,
                    "severity": "critical",
                },
                "annotations": {"summary": "podinfo 5xx ratio above 5%"},
                "startsAt": (now - timedelta(minutes=10)).isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
                "fingerprint": uuid.uuid4().hex[:16],
            }
        ],
    }


@pytest.fixture
def settings(
    postgres: RoottrailPostgres,
    httpserver: HTTPServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Settings:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "redaction-hmac").write_bytes(b"r" * 32)
    (secrets / "callback-hmac").write_bytes(b"c" * 32)
    (secrets / "mattermost-token").write_text("mm-test-token-0123456789", encoding="utf-8")
    return Settings(  # pyright: ignore[reportCallIssue] - the profile comes from the environment
        db=DbSettings(url=SecretStr(postgres.url(DbRole.APP))),
        redaction=RedactionSettings(hmac_key_file=secrets / "redaction-hmac"),
        connectors=ConnectorsSettings(
            connections={
                "prom": ConnectionSettings(type="prometheus"),
                "logs": ConnectionSettings(type="elasticsearch"),
            }
        ),
        models=ModelProfilesSettings.model_validate(MODELS),
        mattermost=MattermostSettings(
            base_url=httpserver.url_for("/").rstrip("/"),
            bot_user_id=BOT_USER,
            token_file=secrets / "mattermost-token",
            callback_hmac_key_file=secrets / "callback-hmac",
        ),
        observability=ObservabilitySettings(worker_http_port=free_port()),
        alert_sources={
            "audit-alertmanager": AlertSourceSettings.model_validate(
                {"type": "ALERTMANAGER", "token": AM_TOKEN}
            )
        },
    )


@pytest.fixture
async def app(app_engine: AsyncEngine, settings: Settings) -> FastAPI:
    redactor = PipelineRedactor(
        HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
    )
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    clock = SystemClock()
    lifetimes = SessionLifetimes(
        login_timeout=timedelta(minutes=10),
        idle_timeout=timedelta(minutes=30),
        absolute_timeout=timedelta(hours=8),
    )
    return create_app(
        ApiResources(
            security=SecurityServices(
                session_store=InMemorySessionStore(lifetimes),
                lifetimes=lifetimes,
                role_mapper=RoleMapper.from_settings(
                    SecuritySettings(roles=RoleGroupSettings(auditor=("security",)))
                ),
                access_policy=RoleOnlyServiceAccessPolicy(),
                service_keys=PostgresServiceKeyLookup(app_engine),
                oidc=None,
                cookies=PLAIN_COOKIES,
            ),
            health=HealthRegistry(),
            intake=IntakeEndpoints(
                sources=settings.alert_sources,
                alertmanager=AlertmanagerNormaliser(redactor, clock),
                grafana=GrafanaNormaliser(redactor, clock),
                intake=AlertIntakeService(sql_intake_unit_of_work(sessions), clock),
                policies={name: SourcePolicy(100) for name in settings.alert_sources},
            ),
            kpi_endpoint=KpiEndpoint(KpiQueries(app_engine)),
        )
    )


@pytest.fixture
async def api(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
    ) as client:
        yield client


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


def count(postgres: RoottrailPostgres, sql: str, *params: object) -> int:
    return int(rows(postgres, sql, *params)[0]["n"])


async def wait_for(condition: Any, timeout_s: float = 90.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for the investigation to be delivered")
        await asyncio.sleep(0.25)


async def run_investigation(
    api: httpx.AsyncClient, settings: Settings, postgres: RoottrailPostgres, model: FakeModel
) -> str:
    now = datetime.now(UTC)
    outcome, _ = await onboard(settings, ServiceWriteBody.model_validate(SERVICE_BODY))
    assert outcome in {"created", "updated"}

    def investigations(s: Settings, engine: AsyncEngine) -> InvestigationRuntime:
        return build_investigation_runtime(
            s,
            engine,
            connector_factories=fixture_factories(now),
            model_http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(model.handler)),
            model_resolver=no_dns,
        )

    runtime = WorkerRuntime.build(settings, investigation_factory=investigations)
    stop = asyncio.Event()
    worker = asyncio.create_task(runtime.run(stop))
    try:
        response = await api.post(
            AM_URL, json=webhook(now), headers={"Authorization": f"Bearer {AM_TOKEN}"}
        )
        assert response.status_code == 202, response.text
        investigation_id = str(response.json()["alerts"][0]["investigationId"])

        def delivered() -> bool:
            if worker.done():
                worker.result()
            found = rows(
                postgres,
                "SELECT status FROM roottrail.delivery_attempt WHERE investigation_id = %s",
                investigation_id,
            )
            return any(r["status"] == "DELIVERED" for r in found)

        await wait_for(delivered)
        await asyncio.sleep(1.0)
    finally:
        stop.set()
        await asyncio.wait_for(worker, timeout=30)
    return investigation_id


def external_calls(postgres: RoottrailPostgres, investigation_id: str) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT action, classification, approved, after FROM roottrail.audit_event "
        "WHERE investigation_id = %s AND action IN ('EXTERNAL_CALL', 'EXTERNAL_CALL_BLOCKED') "
        "ORDER BY occurred_at",
        investigation_id,
    )


async def test_every_external_call_is_audited_and_only_approved_posts_write(
    api: httpx.AsyncClient,
    settings: Settings,
    postgres: RoottrailPostgres,
    httpserver: HTTPServer,
) -> None:
    httpserver.expect_request("/api/v4/posts", method="POST").respond_with_json(
        {"id": "rtpost000000000000000000002", "channel_id": SHADOW_CHANNEL}, status=201
    )
    model = FakeModel()
    investigation_id = await run_investigation(api, settings, postgres, model)
    calls = external_calls(postgres, investigation_id)
    assert calls, "an investigation makes external calls"

    # Connector calls: one READ per call that reached its source (TracingConnector, R21 rule 3).
    reached = count(
        postgres,
        "SELECT count(*) AS n FROM roottrail.trace_step WHERE investigation_id = %s "
        "AND type = 'TOOL_CALL' AND content ? 'connector'",
        investigation_id,
    ) - count(
        postgres,
        "SELECT count(*) AS n FROM roottrail.trace_step WHERE investigation_id = %s "
        "AND type = 'TOOL_RESULT' AND content->>'reached_source' = 'false'",
        investigation_id,
    )
    connector_calls = [c for c in calls if c["after"]["connector"] in CONNECTOR_TYPES]
    assert reached >= 2
    assert len(connector_calls) == reached
    assert {c["classification"] for c in connector_calls} == {"READ"}

    # Model calls: one READ per prompt sent (GuardedModelGateway).
    prompts = count(
        postgres,
        "SELECT count(*) AS n FROM roottrail.trace_step WHERE investigation_id = %s "
        "AND type = 'PROMPT'",
        investigation_id,
    )
    model_calls = [c for c in calls if c["after"]["connector"] == "model"]
    assert prompts >= 1
    assert len(model_calls) == prompts
    assert {c["classification"] for c in model_calls} == {"READ"}

    # Writes: only approved Mattermost posts, one per request the stub received, to the
    # configured channel. Nothing else was called and nothing was blocked.
    posts = [
        json.loads(r.get_data(as_text=True))
        for r, _ in httpserver.log
        if r.path == "/api/v4/posts"
        and json.loads(r.get_data(as_text=True)).get("channel_id") == SHADOW_CHANNEL
    ]
    writes = [c for c in calls if c["classification"] == "WRITE"]
    assert len(posts) == 1
    assert len(writes) == len(posts)
    assert all(w["approved"] is True for w in writes)
    assert {(w["after"]["connector"], w["after"]["operation"]) for w in writes} == {
        ("mattermost", "POST /api/v4/posts")
    }
    assert {p["channel_id"] for p in posts} == {SHADOW_CHANNEL}
    assert len(calls) == len(connector_calls) + len(model_calls) + len(writes)
    assert not [c for c in calls if c["action"] == "EXTERNAL_CALL_BLOCKED"]

    # A post forced to a channel the service does not own is refused before any request exists.
    await force_post_to_foreign_channel(postgres, investigation_id)
    [blocked] = [
        c
        for c in external_calls(postgres, investigation_id)
        if c["action"] == "EXTERNAL_CALL_BLOCKED"
    ]
    assert blocked["classification"] == "BLOCKED"
    assert blocked["approved"] is None
    assert blocked["after"]["connector"] == "mattermost"
    assert "channel not configured" in blocked["after"]["blocked_reason"]
    assert not any(
        json.loads(r.get_data(as_text=True) or "{}").get("channel_id") == FOREIGN_CHANNEL
        for r, _ in httpserver.log
    )
    unapproved = count(
        postgres,
        "SELECT count(*) AS n FROM roottrail.audit_event WHERE investigation_id = %s "
        "AND classification = 'WRITE' AND approved = false",
        investigation_id,
    )
    assert unapproved == 0


async def force_post_to_foreign_channel(postgres: RoottrailPostgres, investigation_id: str) -> None:
    """The worker's guard (FULL profile) as `build_investigation_runtime` wires it."""
    [service] = rows(postgres, "SELECT id FROM roottrail.service WHERE key = %s", SERVICE)
    engine = postgres.engine(DbRole.APP)
    try:
        redactor = PipelineRedactor(HmacPseudonymiser(b"r" * 32))
        writer = SessionTraceWriter(
            async_sessionmaker(engine, expire_on_commit=False),
            TraceStepStore(redactor),
            AuditEventStore(redactor),
        )
        state = KillSwitchState(SystemClock())
        state.apply_snapshot({})
        guard = ChatWriteGuard(ChatWriteProfile.FULL, KillSwitchGuard(state), writer)
        target = ChatTarget(
            service_id=service["id"],
            shadow_channel=SHADOW_CHANNEL,
            bot_user_id=BOT_USER,
            investigation_id=uuid.UUID(investigation_id),
        )
        with pytest.raises(ReadOnlyViolation):
            await guard.authorize(
                "POST",
                "/api/v4/posts",
                target,
                body={"channel_id": FOREIGN_CHANNEL, "message": "forced"},
            )
    finally:
        await engine.dispose()


def has_route(app: FastAPI, method: str, path: str) -> bool:
    # The OpenAPI paths, not `app.routes`: FastAPI wraps included routers (`_IncludedRouter`).
    paths: dict[str, dict[str, object]] = app.openapi().get("paths", {})
    return method.lower() in paths.get(path, {})


async def test_an_injected_unapproved_write_counts_in_unapproved_actions(
    app: FastAPI, api: httpx.AsyncClient, postgres: RoottrailPostgres
) -> None:
    if not has_route(app, "GET", "/api/v1/kpis"):
        pytest.skip("GET /api/v1/kpis (unapprovedActions) is not implemented yet (US3/US4)")
    engine = postgres.engine(DbRole.APP)
    try:
        redactor = PipelineRedactor(HmacPseudonymiser(b"r" * 32))
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session, session.begin():
            await AuditEventStore(redactor).append(
                session,
                AuditEvents.external_call(
                    ExternalCallAudit(connector="mattermost", operation="POST /api/v4/posts"),
                    write=True,
                    approved=False,
                ),
            )
    finally:
        await engine.dispose()
    store: InMemorySessionStore = app.state.security.session_store
    created = await store.create_session(
        Identity(subject="auditor", display_name="Auditor", groups=("security",)), None
    )
    api.cookies.set(PLAIN_COOKIES.session, created.session_id)
    # The KPI period is whole UTC days; the local date is a day behind them west of UTC
    # in the evening, which would put the event just written outside the period.
    today = datetime.now(UTC).date()
    response = await api.get(
        "/api/v1/kpis",
        params={"from": (today - timedelta(days=1)).isoformat(), "to": today.isoformat()},
    )
    assert response.status_code == 200, response.text
    assert response.json()["overall"]["unapprovedActions"] >= 1
