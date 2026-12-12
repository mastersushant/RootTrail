"""T068: an Alertmanager webhook becomes exactly one cited [SHADOW] RCA post in Mattermost (US1).

webhook → `roottrail-api` intake (deduplication, grouping, enqueue + NOTIFY) → the in-process
`roottrail-worker` runtime (queue claim, kill-switch listener, pipeline with fixture connectors
behind the real safety decorators and a fake OpenAI-compatible model on `httpx2.MockTransport`) →
`DeliveryService` → a Mattermost stub (pytest-httpserver) receives exactly one `[SHADOW]` post with
cited hypotheses. The investigation's trace chain verifies, and a seeded canary credential
(in an alert annotation and in a log line) appears nowhere: database rows, trace, logs, model
requests or the Mattermost post.
"""

import asyncio
import json
import logging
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
from pydantic import AnyUrl, SecretStr
from pytest_httpserver import HTTPServer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.intake import IntakeEndpoints
from roottrail_app.api.services import ServiceWriteBody
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.config.connector_settings import ConnectionSettings, ConnectorsSettings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.mattermost_settings import MattermostSettings
from roottrail_app.config.observability_settings import ObservabilitySettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.config.security_settings import SecuritySettings
from roottrail_app.jobs.onboard import onboard
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, SessionLifetimes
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
    K8sRolloutHistoryQuery,
    LogLine,
    LogsSearch,
    MetricsRangeQuery,
    ResultStatus,
    Rollout,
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
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import ChainVerifier

pytestmark = pytest.mark.integration

CANARY: Final = "AKIAIOSFODNN7CANARYQ"  # AWS access key id shape: must be redacted everywhere
SERVICE: Final = "podinfo-e2e"
NAMESPACE: Final = "demo"
CLUSTER: Final = "kind-roottrail"
INDEX: Final = "podinfo-logs-*"
PROMQL: Final = f'sum(rate(http_requests_total{{namespace="{NAMESPACE}",code="500"}}[5m]))'
SHADOW_CHANNEL: Final = "rtshadowchannel000000000001"
BOT_USER: Final = "rtbotuser0000000000000000001"
AM_TOKEN: Final = "am-token-e2e-0123456789"  # noqa: S105 - test-only token
AM_URL: Final = "/api/v1/intake/alertmanager?source=local-alertmanager"
LINK: Final = "https://grafana.example.com/explore?e2e=1"
CLAIM: Final = "Rollout 1.42.0 of podinfo introduced the 5xx errors in the checkout handler"
MODEL_BASE: Final = "http://10.0.0.5:8000/v1"  # an IP literal: no DNS lookup at start-up
TABLES: Final = (
    "investigation",
    "alert",
    "evidence_item",
    "trace_step",
    "audit_event",
    "rca_report",
    "hypothesis",
    "hypothesis_citation",
    "delivery_attempt",
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup for {host}")


# --- fixture connectors ------------------------------------------------------------------------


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


def recordings(now: datetime) -> dict[str, list[FixtureRecording]]:
    """Ranges are ignored when matching (`match_ignoring_range`): the model picks them."""
    window = TimeRange(start=now - timedelta(minutes=40), end=now)
    changes = TimeRange(start=now - timedelta(hours=12), end=now)
    metrics = MetricsRangeQuery(data_source="prom", promql=PROMQL, range=window)
    logs = LogsSearch(data_source="logs", index_pattern=INDEX, query="level:error", range=window)
    rollout = K8sRolloutHistoryQuery(
        cluster=CLUSTER, namespace=NAMESPACE, deployment="podinfo", range=changes
    )
    series = Series(
        labels={"namespace": NAMESPACE, "code": "500"},
        points=tuple(
            SamplePoint(timestamp=window.start + timedelta(minutes=5 * i), value=float(i > 4) * 12)
            for i in range(8)
        ),
    )
    lines = [
        LogLine(
            timestamp=now - timedelta(minutes=9 - i),
            message=f"checkout failed: NullPointerException (aws_access_key_id={CANARY})",
            index="podinfo-logs-1",
        )
        for i in range(3)
    ]
    rollouts = [
        Rollout(
            namespace=NAMESPACE,
            deployment="podinfo",
            revision=42,
            images=("podinfo:1.42.0",),
            change_cause="deploy 1.42.0",
            created_at=now - timedelta(minutes=12),
        )
    ]
    return {
        "prom": [FixtureRecording(query=metrics, result=_result(metrics, [series]))],
        "logs": [FixtureRecording(query=logs, result=_result(logs, lines))],
        "k8s": [FixtureRecording(query=rollout, result=_result(rollout, rollouts))],
    }


def fixture_factories(now: datetime) -> Mapping[str, ImplementationFactory]:
    recorded = recordings(now)

    def factory(definition: ConnectionDefinition) -> Connector:
        return FixtureConnector(
            recorded[definition.ref.name],
            connector_type=definition.ref.connector_type,
            match_ignoring_range=True,
            source_link=LINK,
        )

    return {"prometheus": factory, "elasticsearch": factory, "kubernetes": factory}


# --- fake OpenAI-compatible model ----------------------------------------------------------------


class FakeModel:
    """Answers each structured-output request by the schema it asks for; records every request."""

    def __init__(self) -> None:
        self.requests: list[str] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        raw = request.content.decode()
        self.requests.append(raw)
        body: dict[str, Any] = json.loads(raw)
        schema = json.dumps(body.get("response_format", {}))
        output = self._output(schema)
        content = json.dumps(output)
        return httpx2.Response(
            200,
            json={
                "id": "cmpl-e2e",
                "object": "chat.completion",
                "created": 1,
                "model": "open-e2e",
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
                    {
                        "prediction": "errors start after the rollout",
                        "status": "CONFIRMED",
                        "evidence": ["E2"],
                    }
                ],
                "verdict": "SUPPORTED",
                "contradictingEvidence": [],
                "notes": "the error rate rises right after revision 42",
            }
        if '"hypotheses"' in schema:
            return {
                "hypotheses": [
                    {
                        "claim": CLAIM,
                        "mechanism": "the new release throws on every checkout request",
                        "category": "DEPLOY",
                        "citations": ["E2", "E3", "E4"],
                        "fromMemoryEntry": None,
                        "confidence": 0.8,
                        "nextSteps": ["roll back podinfo to 1.41.0"],
                    }
                ]
            }
        if '"sentences"' in schema:
            return {
                "sentences": [{"text": "The rollout most likely caused it.", "hypotheses": ["H1"]}]
            }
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
                    {
                        "tool": "k8s.rollout_history",
                        "args": {
                            "cluster": CLUSTER,
                            "namespace": NAMESPACE,
                            "deployment": "podinfo",
                            "since": (now - timedelta(hours=12)).isoformat(),
                        },
                        "reason": "recent rollouts",
                    },
                ],
            }
        raise AssertionError(f"unexpected structured output request: {schema[:200]}")


MODELS: Final[dict[str, Any]] = {
    "profiles": {
        "large": {"base-url": MODEL_BASE, "model": "open-e2e", "max-tokens": 2048},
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
    "displayName": "podinfo (e2e)",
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
        {
            "kind": "KUBERNETES",
            "connectorType": "kubernetes",
            "connectionRef": "k8s",
            "scope": {"cluster": CLUSTER, "namespaces": [NAMESPACE]},
        },
    ],
    "routingRules": [
        {"priority": 1, "matchers": [{"label": "service", "op": "=", "value": SERVICE}]}
    ],
    "budget": {"maxTokens": 40000, "maxToolCalls": 10},
    "owningGroups": ["team-a"],
    "enabled": True,
}


def webhook(now: datetime) -> dict[str, Any]:
    return {
        "version": "4",
        "groupKey": f'{{}}:{{alertname="DemoHighErrorRate", service="{SERVICE}"}}',
        "truncatedAlerts": 0,
        "status": "firing",
        "receiver": "roottrail-intake",
        "groupLabels": {"alertname": "DemoHighErrorRate", "service": SERVICE},
        "commonLabels": {"alertname": "DemoHighErrorRate", "service": SERVICE},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "DemoHighErrorRate",
                    "namespace": NAMESPACE,
                    "service": SERVICE,
                    "severity": "critical",
                },
                "annotations": {
                    "summary": "podinfo 5xx ratio above 5%",
                    "description": f"Error ratio is 12%. Deploy key {CANARY} was rotated.",
                },
                "startsAt": (now - timedelta(minutes=10)).isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": uuid.uuid4().hex[:16],
            }
        ],
    }


# --- fixtures ----------------------------------------------------------------------------------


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
    connections = {
        "prom": ConnectionSettings(type="prometheus"),
        "logs": ConnectionSettings(type="elasticsearch"),
        "k8s": ConnectionSettings(type="kubernetes"),
    }
    return Settings(  # pyright: ignore[reportCallIssue] - the profile comes from the environment
        db=DbSettings(url=SecretStr(postgres.url(DbRole.APP))),
        redaction=RedactionSettings(hmac_key_file=secrets / "redaction-hmac"),
        connectors=ConnectorsSettings(connections=connections),
        models=ModelProfilesSettings.model_validate(MODELS),
        mattermost=MattermostSettings(
            base_url=httpserver.url_for("/").rstrip("/"),
            bot_user_id=BOT_USER,
            token_file=secrets / "mattermost-token",
            callback_hmac_key_file=secrets / "callback-hmac",
        ),
        observability=ObservabilitySettings(worker_http_port=free_port()),
        alert_sources={
            "local-alertmanager": AlertSourceSettings.model_validate(
                {"type": "ALERTMANAGER", "token": AM_TOKEN}
            )
        },
    )


PARK: Final = (
    "UPDATE roottrail.investigation SET status = 'FAILED', outcome = 'FAILED', "
    "lease_owner = NULL, lease_expires_at = NULL "
    "WHERE status IN ('QUEUED', 'RUNNING', 'REPORTING')"
)


@pytest.fixture
def quiet(postgres: RoottrailPostgres) -> None:
    """The session database is shared: park other tests' active work and release every switch.

    Seeded `RUNNING` rows without a lease never expire and count against the global concurrency
    cap, so with enough of them left over the worker would never claim this test's investigation.
    """
    rows(postgres, PARK)
    rows(postgres, "UPDATE roottrail.kill_switch SET active = false")


@pytest.fixture
async def api(app_engine: AsyncEngine, settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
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
    resources = ApiResources(
        security=SecurityServices(
            session_store=InMemorySessionStore(lifetimes),
            lifetimes=lifetimes,
            role_mapper=RoleMapper.from_settings(SecuritySettings()),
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
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://roottrail.test"
    ) as client:
        yield client


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall()) if cur.description else []


async def wait_for(condition: Any, timeout_s: float = 90.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for the investigation to be delivered")
        await asyncio.sleep(0.25)


# --- the test ----------------------------------------------------------------------------------


async def test_webhook_to_one_cited_shadow_post(
    api: httpx.AsyncClient,
    settings: Settings,
    postgres: RoottrailPostgres,
    httpserver: HTTPServer,
    caplog: pytest.LogCaptureFixture,
    quiet: None,
) -> None:
    del quiet
    caplog.set_level(logging.DEBUG)
    now = datetime.now(UTC)
    model = FakeModel()
    httpserver.expect_request("/api/v4/posts", method="POST").respond_with_json(
        {"id": "rtpost000000000000000000001", "channel_id": SHADOW_CHANNEL}, status=201
    )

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
        [result] = response.json()["alerts"]
        assert result["disposition"] == "INVESTIGATED"
        investigation_id = result["investigationId"]

        def delivered() -> bool:
            if worker.done():
                worker.result()  # surface a crashed worker
            found = rows(
                postgres,
                "SELECT status FROM roottrail.delivery_attempt WHERE investigation_id = %s",
                investigation_id,
            )
            return any(r["status"] == "DELIVERED" for r in found)

        await wait_for(delivered)
        # Give a duplicate post (a second publish or retry) the chance to show up.
        await asyncio.sleep(1.5)
    finally:
        stop.set()
        await asyncio.wait_for(worker, timeout=30)

    # Exactly one post to this service's shadow channel, tagged [SHADOW], with the cited
    # hypothesis. (The session database is shared: other tests' queued work is parked by `quiet`,
    # but scheduled tasks such as grade reminders may still post to their own channels.)
    posts = [
        r
        for r, _ in httpserver.log
        if r.path == "/api/v4/posts"
        and json.loads(r.get_data(as_text=True)).get("channel_id") == SHADOW_CHANNEL
    ]
    assert len(posts) == 1
    post = json.loads(posts[0].get_data(as_text=True))
    message: str = post["message"]
    assert "[SHADOW]" in message
    assert CLAIM in message
    assert "E2" in message
    assert posts[0].headers["Authorization"] == "Bearer mm-test-token-0123456789"

    [investigation] = rows(
        postgres,
        "SELECT status, outcome, verification_status FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )
    assert investigation["status"] == "COMPLETED"
    assert investigation["outcome"] == "RCA"
    assert investigation["verification_status"] == "VERIFIED"
    hypotheses = rows(
        postgres,
        "SELECT h.rank, count(c.*) AS citations FROM roottrail.hypothesis h "
        "JOIN roottrail.hypothesis_citation c ON c.hypothesis_id = h.id "
        "WHERE h.investigation_id = %s GROUP BY h.rank",
        investigation_id,
    )
    assert hypotheses
    assert hypotheses[0]["rank"] == 1
    assert hypotheses[0]["citations"] >= 2

    # The trace chain of the investigation verifies.
    engine = postgres.engine(DbRole.APP)
    try:
        async with async_sessionmaker(engine)() as session:
            report = await ChainVerifier().verify_investigation(
                session, uuid.UUID(investigation_id)
            )
        assert report.ok, report.problems
        assert report.checked > 0
    finally:
        await engine.dispose()

    # The canary reached the pipeline (the log evidence was redacted) and appears nowhere.
    evidence = rows(
        postgres,
        "SELECT label, source_kind, redaction_counts FROM roottrail.evidence_item "
        "WHERE investigation_id = %s ORDER BY label",
        investigation_id,
    )
    assert [e["source_kind"] for e in evidence] == ["ALERT", "METRICS", "LOGS", "DEPLOY"]
    assert any(e["redaction_counts"] for e in evidence if e["source_kind"] == "LOGS")
    for table in TABLES:
        dumped = rows(
            postgres,
            f"SELECT row_to_json(t)::text AS j FROM roottrail.{table} t",  # noqa: S608 - constant
        )
        assert not any(CANARY in r["j"] for r in dumped), table
    assert model.requests
    assert not any(CANARY in request for request in model.requests)
    assert CANARY not in json.dumps(post)
    assert CANARY not in caplog.text
