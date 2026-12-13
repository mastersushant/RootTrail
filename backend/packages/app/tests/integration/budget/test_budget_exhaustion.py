"""T155: a tool-call budget too small for the plan ends `PARTIAL_BUDGET`, and VERIFY still runs
(US5, FR-016, FR-037).

webhook → `roottrail-api` intake → the in-process `roottrail-worker` runtime (queue claim, pipeline
with fixture connectors behind the real safety decorators and a fake OpenAI-compatible model) →
a Mattermost stub. The planner asks for three queries; the service allows only one tool call above
the verifier reserve, so GATHER stops after the first (`exhaustedLimit=TOOL_CALLS`, a
`BUDGET_EXHAUSTED` limitation), the analysis short-circuits to HYPOTHESIZE, and VERIFY still runs
its falsification query from the verifier reserve (`verificationStatus=VERIFIED`).

`maxToolCalls=3` (tasks.md T155, quickstart V8) is below the floor every service budget must meet
(verifier reserve, default 3, plus one main-phase tool call; `BudgetSettings.minimum_tool_calls`
and the `service.budget_max_tool_calls >= 4` check): the test uses that floor, 4, which leaves
GATHER exactly one tool call, and asserts that 3 is refused at onboarding.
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
from roottrail_investigation.catalog import ServiceValidationError
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

SERVICE: Final = "podinfo-budget"
NAMESPACE: Final = "demo"
CLUSTER: Final = "kind-roottrail"
INDEX: Final = "podinfo-logs-*"
PROMQL: Final = f'sum(rate(http_requests_total{{namespace="{NAMESPACE}",code="500"}}[5m]))'
SHADOW_CHANNEL: Final = "rtbudgetchannel00000000001"
BOT_USER: Final = "rtbotuser0000000000000000001"
AM_TOKEN: Final = "am-token-budget-0123456789"  # noqa: S105 - test-only token
AM_URL: Final = "/api/v1/intake/alertmanager?source=local-alertmanager"
LINK: Final = "https://grafana.example.com/explore?budget=1"
CLAIM: Final = "Rollout 1.42.0 of podinfo introduced the 5xx errors in the checkout handler"
MODEL_BASE: Final = "http://10.0.0.5:8000/v1"  # an IP literal: no DNS lookup at start-up
TOOL_CALL_FLOOR: Final = 4
"""The smallest valid `maxToolCalls`: the verifier reserve (3) plus one GATHER tool call."""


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
            message="checkout failed: NullPointerException",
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


def _window() -> tuple[str, str, str]:
    now = datetime.now(UTC)
    return (
        (now - timedelta(minutes=40)).isoformat(),
        now.isoformat(),
        (now - timedelta(hours=12)).isoformat(),
    )


def _rollout_intent(since: str) -> dict[str, Any]:
    return {
        "tool": "k8s.rollout_history",
        "args": {
            "cluster": CLUSTER,
            "namespace": NAMESPACE,
            "deployment": "podinfo",
            "since": since,
        },
        "reason": "recent rollouts",
    }


class FakeModel:
    """Answers each structured-output request by the schema it asks for."""

    def __init__(self) -> None:
        self.verifier_requests = 0

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body: dict[str, Any] = json.loads(request.content.decode())
        schema = json.dumps(body.get("response_format", {}))
        content = json.dumps(self._output(schema))
        return httpx2.Response(
            200,
            json={
                "id": "cmpl-budget",
                "object": "chat.completion",
                "created": 1,
                "model": "open-budget",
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

    def _output(self, schema: str) -> dict[str, Any]:
        start, end, since = _window()
        if '"verdict"' in schema:
            self.verifier_requests += 1
            first = self.verifier_requests == 1
            return {
                "hypothesisRank": 1,
                "predictions": [
                    {
                        "prediction": "errors start after a rollout",
                        "status": "CONFIRMED",
                        "evidence": ["E2"],
                    }
                ],
                "verdict": "SUPPORTED",
                "contradictingEvidence": [],
                "notes": "the error rate rises abruptly; check for a rollout",
                # The first pass asks for one falsification query: VERIFY's own tool call,
                # paid from the verifier reserve GATHER could not touch.
                **(
                    {"falsificationQueries": {"done": True, "intents": [_rollout_intent(since)]}}
                    if first
                    else {}
                ),
            }
        if '"hypotheses"' in schema:
            return {
                "hypotheses": [
                    {
                        "claim": CLAIM,
                        "mechanism": "the new release throws on every checkout request",
                        "category": "DEPLOY",
                        "citations": ["E1", "E2"],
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
            # Three queries; the budget allows GATHER only the first.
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
                    _rollout_intent(since),
                ],
            }
        raise AssertionError(f"unexpected structured output request: {schema[:200]}")


MODELS: Final[dict[str, Any]] = {
    "profiles": {
        "large": {"base-url": MODEL_BASE, "model": "open-budget", "max-tokens": 2048},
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


def service_body(max_tool_calls: int) -> dict[str, Any]:
    return {
        "key": SERVICE,
        "displayName": "podinfo (budget)",
        "postingMode": "SHADOW",
        "shadowChannel": SHADOW_CHANNEL,
        "dataSources": [
            {
                "kind": "METRICS",
                "connectorType": "prometheus",
                "connectionRef": "prom",
                "scope": {
                    "required_matchers": [{"label": "namespace", "op": "=", "value": NAMESPACE}]
                },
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
        "budget": {"maxTokens": 40000, "maxToolCalls": max_tool_calls},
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
                "annotations": {"summary": "podinfo 5xx ratio above 5%"},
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


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall()) if cur.description else []


@pytest.fixture
def quiet(postgres: RoottrailPostgres) -> None:
    """The session database is shared: park other tests' active work and release every switch."""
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


async def wait_for(condition: Any, timeout_s: float = 90.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for the investigation to be delivered")
        await asyncio.sleep(0.25)


# --- the tests ---------------------------------------------------------------------------------


async def test_below_the_floor_is_refused(settings: Settings) -> None:
    """`maxToolCalls=3` leaves GATHER nothing above the verifier reserve: onboarding refuses it."""
    floor = settings.budget.minimum_tool_calls
    assert floor == TOOL_CALL_FLOOR
    with pytest.raises(ServiceValidationError) as refused:
        await onboard(settings, ServiceWriteBody.model_validate(service_body(floor - 1)))
    assert any("maxToolCalls" in problem for problem in refused.value.problems), (
        refused.value.problems
    )


async def test_tool_call_budget_ends_partial_and_verify_still_runs(
    api: httpx.AsyncClient,
    settings: Settings,
    postgres: RoottrailPostgres,
    httpserver: HTTPServer,
    quiet: None,
) -> None:
    del quiet
    now = datetime.now(UTC)
    model = FakeModel()
    httpserver.expect_request("/api/v4/posts", method="POST").respond_with_json(
        {"id": "rtpost000000000000000000002", "channel_id": SHADOW_CHANNEL}, status=201
    )
    outcome, _ = await onboard(
        settings, ServiceWriteBody.model_validate(service_body(TOOL_CALL_FLOOR))
    )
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
    finally:
        stop.set()
        await asyncio.wait_for(worker, timeout=30)

    [investigation] = rows(
        postgres,
        "SELECT status, outcome, exhausted_limit, verification_status, usage, limitations "
        "FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )
    assert investigation["status"] == "COMPLETED"
    assert investigation["outcome"] == "PARTIAL_BUDGET"
    assert investigation["exhausted_limit"] == "TOOL_CALLS"
    # FR-037: the verifier reserve was kept for VERIFY, which verified the leading hypothesis.
    assert investigation["verification_status"] == "VERIFIED"
    budget = [
        limitation
        for limitation in investigation["limitations"]
        if limitation["problem"] == "BUDGET_EXHAUSTED"
    ]
    assert len(budget) == 1
    assert budget[0]["source"] == "budget"
    assert "TOOL_CALLS limit reached" in budget[0]["impact"]
    # One GATHER call (the floor's main-phase call) + VERIFY's falsification call.
    assert investigation["usage"]["tool_calls"] == 2

    steps = rows(
        postgres,
        "SELECT phase, type, content FROM roottrail.trace_step "
        "WHERE investigation_id = %s ORDER BY seq",
        investigation_id,
    )
    short_circuits = [s for s in steps if s["content"].get("event") == "SHORT_CIRCUIT"]
    assert [s["content"]["limit"] for s in short_circuits] == ["TOOL_CALLS"]
    assert any(s["phase"] == "VERIFY" and s["type"] == "VERIFIER_FINDING" for s in steps)
    assert model.verifier_requests >= 1

    evidence = rows(
        postgres,
        "SELECT source_kind FROM roottrail.evidence_item WHERE investigation_id = %s "
        "ORDER BY label",
        investigation_id,
    )
    # ALERT, then the one GATHER query (metrics); the logs query was refused by the budget;
    # the rollout history came from VERIFY's falsification query.
    assert [e["source_kind"] for e in evidence] == ["ALERT", "METRICS", "DEPLOY"]

    posts = [
        r
        for r, _ in httpserver.log
        if r.path == "/api/v4/posts"
        and json.loads(r.get_data(as_text=True)).get("channel_id") == SHADOW_CHANNEL
    ]
    assert len(posts) == 1
    message: str = json.loads(posts[0].get_data(as_text=True))["message"]
    assert "Partial (budget: tool calls)" in message
