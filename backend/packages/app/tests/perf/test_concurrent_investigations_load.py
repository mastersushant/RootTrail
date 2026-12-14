"""T187a: 10 alerts for 10 onboarded services fired at once, all investigated concurrently (SC-001).

Marker `load`: outside every `check`; run nightly and before shadow mode with
`uv run python -m pytest -m load backend/packages/app/tests/perf -s`.

Setup (own Postgres container, see conftest.py): the real `roottrail-api` intake app and the
in-process `roottrail-worker` runtime (queue claim with concurrency cap 10, kill-switch listener,
pipeline, delivery) with recorded evidence from `FixtureConnector` behind the real safety
decorators, and a stub OpenAI-compatible model served by a **threaded** pytest-httpserver whose
per-role latency and token usage follow research R7 (one model profile per role, so the stub knows
the role from the request's `model`). The same server stubs Mattermost.

The ten webhooks are sent concurrently; the worker starts right after they are accepted, so all
ten are queued when it first claims and the claim order can be checked against the queue order.

Asserted: every investigation `COMPLETED` with exactly one post to its service's channel; median
alert-to-RCA-posted time < 10 min (SC-001; p90 reported); peak concurrency 10; no lease lost
(no `investigation_lease_lost` log, no re-queue); claim order = queue order (severity, then age);
budget ledgers independent (identical per-investigation usage, nothing exhausted); DB pool below
capacity and no pool timeout; event-loop lag below 1 s. The report (median, p90, per-phase time,
peaks, profile) is written to `reports/load/` (git-ignored).

Latency profile (`ROOTTRAIL_LOAD_PROFILE`): `r7` (default; planner 20 s, analyst 40 s, verifier
40 s, summarizer 10 s) or `smoke` (sub-second, for a quick local run). `ROOTTRAIL_LOAD_LATENCY`
overrides single roles, e.g. `planner=5,analyst=8`. Replace the r7 numbers with the measured
platform vLLM latencies once T096a has run (plan risk 5).
"""

import asyncio
import json
import math
import os
import socket
import statistics
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import psycopg.rows
import pytest
from pydantic import AnyUrl, SecretStr
from pytest_httpserver import HTTPServer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from werkzeug import Request, Response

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
from roottrail_investigation.queue import QueueSettings
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.load

SERVICES: Final = 10
CONCURRENCY: Final = 10
SC_001_MEDIAN_S: Final = 600.0
MAX_LOOP_LAG_S: Final = 1.0
NAMESPACE: Final = "demo"
CLUSTER: Final = "kind-roottrail"
INDEX: Final = "podinfo-logs-*"
PROMQL: Final = f'sum(rate(http_requests_total{{namespace="{NAMESPACE}",code="500"}}[5m]))'
LINK: Final = "https://grafana.example.com/explore?load=1"
CLAIM: Final = "Rollout 1.42.0 of podinfo introduced the 5xx errors in the checkout handler"
BOT_USER: Final = "rtbotuser0000000000000000001"
AM_TOKEN: Final = "am-token-load-0123456789"  # noqa: S105 - test-only token
AM_URL: Final = "/api/v1/intake/alertmanager?source=local-alertmanager"
SEVERITIES: Final = ("critical", "warning", "high", "critical", "info")
REPORTS: Final = Path(__file__).resolve().parents[5] / "reports" / "load"

ROLES: Final = ("planner", "analyst", "verifier", "summarizer")
PROFILES: Final[Mapping[str, Mapping[str, float]]] = {
    # research R7 / tasks.md T187a example; replace with measured vLLM latencies (T096a)
    "r7": {"planner": 20.0, "analyst": 40.0, "verifier": 40.0, "summarizer": 10.0},
    "smoke": {"planner": 0.3, "analyst": 0.6, "verifier": 0.6, "summarizer": 0.2},
}
TOKENS: Final[Mapping[str, tuple[int, int]]] = {  # (prompt, completion) per call
    "planner": (1500, 300),
    "analyst": (4000, 800),
    "verifier": (3000, 400),
    "summarizer": (2500, 300),
}


def latency_profile() -> tuple[str, dict[str, float]]:
    name = os.environ.get("ROOTTRAIL_LOAD_PROFILE", "r7")
    if name not in PROFILES:
        raise pytest.UsageError(f"ROOTTRAIL_LOAD_PROFILE must be one of {sorted(PROFILES)}")
    profile = dict(PROFILES[name])
    override = os.environ.get("ROOTTRAIL_LOAD_LATENCY", "")
    for part in filter(None, (p.strip() for p in override.split(","))):
        role, _, seconds = part.partition("=")
        if role not in profile:
            raise pytest.UsageError(f"unknown role in ROOTTRAIL_LOAD_LATENCY: {role}")
        profile[role] = float(seconds)
        name = f"{name}+override"
    return name, profile


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup for {host}")


def percentile(samples: list[float], pct: float) -> float:
    ordered = sorted(samples)
    return ordered[max(1, math.ceil(pct / 100 * len(ordered))) - 1]


def service_key(n: int) -> str:
    return f"load-svc-{n:02d}"


def channel(n: int) -> str:
    return f"rtloadchannel{n:014d}"


# --- recorded evidence (FixtureConnector, T045) ------------------------------------------------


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
    recorded = {
        "prom": [FixtureRecording(query=metrics, result=_result(metrics, [series]))],
        "logs": [FixtureRecording(query=logs, result=_result(logs, lines))],
        "k8s": [FixtureRecording(query=rollout, result=_result(rollout, rollouts))],
    }

    def factory(definition: ConnectionDefinition) -> Connector:
        return FixtureConnector(
            recorded[definition.ref.name],
            connector_type=definition.ref.connector_type,
            match_ignoring_range=True,
            source_link=LINK,
        )

    return {"prometheus": factory, "elasticsearch": factory, "kubernetes": factory}


# --- stub model and Mattermost (threaded pytest-httpserver) ------------------------------------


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
        return {"sentences": [{"text": "The rollout most likely caused it.", "hypotheses": ["H1"]}]}
    if '"intents"' in schema:
        return {
            "done": True,
            "intents": [
                {
                    "tool": "metrics.range_query",
                    "reason": "error rate",
                    "args": {"dataSource": "prom", "promql": PROMQL, "start": start, "end": end},
                },
                {
                    "tool": "logs.search",
                    "reason": "error logs",
                    "args": {
                        "dataSource": "logs",
                        "indexPattern": INDEX,
                        "query": "level:error",
                        "start": start,
                        "end": end,
                    },
                },
                {
                    "tool": "k8s.rollout_history",
                    "reason": "recent rollouts",
                    "args": {
                        "cluster": CLUSTER,
                        "namespace": NAMESPACE,
                        "deployment": "podinfo",
                        "since": (now - timedelta(hours=12)).isoformat(),
                    },
                },
            ],
        }
    raise AssertionError(f"unexpected structured output request: {schema[:200]}")


@dataclass
class Stub:
    """Per-role latency and token usage; counts calls and the peak of in-flight model calls."""

    latency: dict[str, float]
    calls: dict[str, int] = field(default_factory=dict[str, int])
    in_flight: int = 0
    peak_in_flight: int = 0
    posts: list[tuple[str, float]] = field(default_factory=list[tuple[str, float]])

    def chat(self, request: Request) -> Response:
        body: dict[str, Any] = json.loads(request.get_data(as_text=True))
        role = str(body["model"]).removeprefix("load-")
        self.calls[role] = self.calls.get(role, 0) + 1
        self.in_flight += 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
        try:
            time.sleep(self.latency[role])
        finally:
            self.in_flight -= 1
        prompt, completion = TOKENS[role]
        content = json.dumps(_output(json.dumps(body.get("response_format", {}))))
        return Response(
            json.dumps(
                {
                    "id": f"cmpl-{uuid.uuid4().hex[:8]}",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": content},
                        }
                    ],
                    "usage": {
                        "prompt_tokens": prompt,
                        "completion_tokens": completion,
                        "total_tokens": prompt + completion,
                    },
                }
            ),
            status=200,
            content_type="application/json",
        )

    def embeddings(self, request: Request) -> Response:
        body: dict[str, Any] = json.loads(request.get_data(as_text=True))
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        data = [
            {"object": "embedding", "index": i, "embedding": [0.5, 0.5, 0.5, 0.5]}
            for i in range(len(inputs))
        ]
        return Response(
            json.dumps(
                {
                    "object": "list",
                    "data": data,
                    "model": "embed",
                    "usage": {"prompt_tokens": 8, "total_tokens": 8},
                }
            ),
            status=200,
            content_type="application/json",
        )

    def post(self, request: Request) -> Response:
        body: dict[str, Any] = json.loads(request.get_data(as_text=True))
        self.posts.append((str(body.get("channel_id")), time.time()))
        post_id = uuid.uuid4().hex[:26]
        return Response(
            json.dumps({"id": post_id, "channel_id": body.get("channel_id")}),
            status=201,
            content_type="application/json",
        )


@pytest.fixture
def stub() -> Iterator[tuple[HTTPServer, Stub]]:
    _, latency = latency_profile()
    state = Stub(latency)
    server = HTTPServer(host="127.0.0.1", port=0, threaded=True)
    server.expect_request("/v1/chat/completions", method="POST").respond_with_handler(state.chat)
    server.expect_request("/v1/embeddings", method="POST").respond_with_handler(state.embeddings)
    server.expect_request("/api/v4/posts", method="POST").respond_with_handler(state.post)
    server.start()
    try:
        yield server, state
    finally:
        server.clear()
        if server.is_running():
            server.stop()


@pytest.fixture
def settings(
    perf_postgres: RoottrailPostgres,
    stub: tuple[HTTPServer, Stub],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Settings:
    server, _ = stub
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "redaction-hmac").write_bytes(b"r" * 32)
    (secrets / "callback-hmac").write_bytes(b"c" * 32)
    (secrets / "mattermost-token").write_text("mm-test-token-0123456789", encoding="utf-8")
    base = server.url_for("/v1").rstrip("/")
    models = {
        "allowed-cidrs": ["127.0.0.0/8"],
        "profiles": {
            **{
                role: {"base-url": base, "model": f"load-{role}", "max-tokens": 2048}
                for role in ROLES
            },
            "embedder": {"base-url": base, "model": "embed", "dimensions": 4},
        },
        "routes": {**{role: role for role in ROLES}, "embedding": "embedder"},
    }
    return Settings(  # pyright: ignore[reportCallIssue] - the profile comes from the environment
        db=DbSettings(url=SecretStr(perf_postgres.url(DbRole.APP))),
        redaction=RedactionSettings(hmac_key_file=secrets / "redaction-hmac"),
        connectors=ConnectorsSettings(
            connections={
                "prom": ConnectionSettings(type="prometheus"),
                "logs": ConnectionSettings(type="elasticsearch"),
                "k8s": ConnectionSettings(type="kubernetes"),
            }
        ),
        models=ModelProfilesSettings.model_validate(models),
        mattermost=MattermostSettings(
            base_url=server.url_for("/").rstrip("/"),
            bot_user_id=BOT_USER,
            token_file=secrets / "mattermost-token",
            callback_hmac_key_file=secrets / "callback-hmac",
        ),
        observability=ObservabilitySettings(worker_http_port=free_port()),
        investigation=QueueSettings(max_concurrent=CONCURRENCY),
        alert_sources={
            "local-alertmanager": AlertSourceSettings.model_validate(
                {"type": "ALERTMANAGER", "token": AM_TOKEN}
            )
        },
    )


@pytest.fixture
async def api(
    perf_postgres: RoottrailPostgres, settings: Settings
) -> AsyncIterator[httpx.AsyncClient]:
    engine: AsyncEngine = perf_postgres.engine(DbRole.APP)
    redactor = PipelineRedactor(
        HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
    )
    sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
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
            service_keys=PostgresServiceKeyLookup(engine),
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
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://load.test"
        ) as client:
            yield client
    finally:
        await engine.dispose()


def service_body(n: int) -> ServiceWriteBody:
    key = service_key(n)
    return ServiceWriteBody.model_validate(
        {
            "key": key,
            "displayName": key,
            "postingMode": "SHADOW",
            "shadowChannel": channel(n),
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
                {"priority": 1, "matchers": [{"label": "service", "op": "=", "value": key}]}
            ],
            "budget": {"maxTokens": 40000, "maxToolCalls": 10},
            "owningGroups": ["team-a"],
            "enabled": True,
        }
    )


def webhook(n: int, now: datetime) -> dict[str, Any]:
    key = service_key(n)
    return {
        "version": "4",
        "groupKey": f'{{}}:{{alertname="LoadHighErrorRate", service="{key}"}}',
        "truncatedAlerts": 0,
        "status": "firing",
        "receiver": "roottrail-intake",
        "groupLabels": {"alertname": "LoadHighErrorRate", "service": key},
        "commonLabels": {"alertname": "LoadHighErrorRate", "service": key},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "LoadHighErrorRate",
                    "namespace": NAMESPACE,
                    "service": key,
                    "severity": SEVERITIES[n % len(SEVERITIES)],
                },
                "annotations": {"summary": "podinfo 5xx ratio above 5%"},
                "startsAt": (now - timedelta(seconds=30)).isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": uuid.uuid4().hex[:16],
            }
        ],
    }


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall()) if cur.description else []


@dataclass
class Monitor:
    """Samples the event-loop lag, the worker's DB pool, active investigations and DB sessions."""

    loop_lag_max_s: float = 0.0
    pool_checked_out_max: int = 0
    active_max: int = 0
    db_sessions_max: int = 0

    async def loop_lag(self, stop: asyncio.Event) -> None:
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            started = loop.time()
            await asyncio.sleep(0.05)
            self.loop_lag_max_s = max(self.loop_lag_max_s, loop.time() - started - 0.05)

    async def database(
        self, stop: asyncio.Event, postgres: RoottrailPostgres, runtime: WorkerRuntime
    ) -> None:
        query = (
            "SELECT (SELECT count(*) FROM roottrail.investigation "
            "        WHERE status IN ('RUNNING', 'REPORTING')) AS active, "
            "       (SELECT count(*) FROM pg_stat_activity WHERE usename = 'roottrail_app') "
            "        AS sessions"
        )
        while not stop.is_set():
            self.pool_checked_out_max = max(
                self.pool_checked_out_max,
                int(runtime.engine.pool.checkedout()),  # pyright: ignore[reportAttributeAccessIssue]
            )
            [sample] = await asyncio.to_thread(rows, postgres, query)
            self.active_max = max(self.active_max, int(sample["active"]))
            self.db_sessions_max = max(self.db_sessions_max, int(sample["sessions"]))
            await asyncio.sleep(0.25)


async def test_ten_concurrent_investigations_meet_sc_001(
    api: httpx.AsyncClient,
    settings: Settings,
    perf_postgres: RoottrailPostgres,
    stub: tuple[HTTPServer, Stub],
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    profile_name, latency = latency_profile()
    _, model = stub
    now = datetime.now(UTC)
    for n in range(SERVICES):
        outcome, _ = await onboard(settings, service_body(n))
        assert outcome == "created"

    def investigations(s: Settings, engine: AsyncEngine) -> InvestigationRuntime:
        return build_investigation_runtime(
            s, engine, connector_factories=fixture_factories(now), model_resolver=no_dns
        )

    runtime = WorkerRuntime.build(settings, investigation_factory=investigations)

    # Fire all ten at once.
    fired_at = datetime.now(UTC)
    responses = await asyncio.gather(
        *(
            api.post(
                AM_URL, json=webhook(n, fired_at), headers={"Authorization": f"Bearer {AM_TOKEN}"}
            )
            for n in range(SERVICES)
        )
    )
    ids: dict[str, int] = {}
    for n, response in enumerate(responses):
        assert response.status_code == 202, response.text
        [result] = response.json()["alerts"]
        assert result["disposition"] == "INVESTIGATED"
        ids[result["investigationId"]] = n
    assert len(ids) == SERVICES

    stop, monitor_stop, monitor = asyncio.Event(), asyncio.Event(), Monitor()
    worker = asyncio.create_task(runtime.run(stop))
    monitors = [
        asyncio.create_task(monitor.loop_lag(monitor_stop)),
        asyncio.create_task(monitor.database(monitor_stop, perf_postgres, runtime)),
    ]
    deadline = time.monotonic() + max(900.0, 4 * sum(latency.values()) + 120)
    try:
        while True:
            if worker.done():
                worker.result()  # surface a crashed worker
            delivered = rows(
                perf_postgres,
                "SELECT count(DISTINCT investigation_id) AS n FROM roottrail.delivery_attempt "
                "WHERE status = 'DELIVERED' AND investigation_id = ANY(%s::uuid[])",
                list(ids),
            )[0]["n"]
            if delivered == SERVICES:
                break
            assert time.monotonic() < deadline, f"only {delivered}/{SERVICES} delivered in time"
            await asyncio.sleep(0.5)
        await asyncio.sleep(1.5)  # room for a duplicate post or a late lease-lost event
    finally:
        monitor_stop.set()
        await asyncio.gather(*monitors, return_exceptions=True)
        stop.set()
        await asyncio.wait_for(worker, timeout=60)

    logs = capsys.readouterr().out + caplog.text

    found = rows(
        perf_postgres,
        "SELECT i.id::text AS id, i.status, i.outcome, i.severity_rank, i.first_alert_at, "
        "i.queued_at, i.started_at, i.completed_at, i.usage, i.exhausted_limit, i.limitations, "
        "(SELECT min(d.delivered_at) FROM roottrail.delivery_attempt d "
        " WHERE d.investigation_id = i.id AND d.status = 'DELIVERED') AS delivered_at, "
        "(SELECT count(*) FROM roottrail.delivery_attempt d WHERE d.investigation_id = i.id) "
        " AS attempts "
        "FROM roottrail.investigation i WHERE i.id = ANY(%s::uuid[])",
        list(ids),
    )
    phases = rows(
        perf_postgres,
        "SELECT investigation_id::text AS id, phase, "
        "extract(epoch FROM max(created_at) - min(created_at)) AS span_s, "
        "coalesce(sum(duration_ms), 0) AS duration_ms "
        "FROM roottrail.trace_step WHERE investigation_id = ANY(%s::uuid[]) "
        "GROUP BY investigation_id, phase",
        list(ids),
    )

    seconds = [(r["delivered_at"] - fired_at).total_seconds() for r in found]
    median, p90 = statistics.median(seconds), percentile(seconds, 90)
    per_phase: dict[str, dict[str, float]] = {}
    for phase in sorted({p["phase"] for p in phases}):
        of_phase = [p for p in phases if p["phase"] == phase]
        per_phase[phase] = {
            "meanSpanS": round(statistics.mean(float(p["span_s"]) for p in of_phase), 2),
            "meanDurationMs": round(statistics.mean(int(p["duration_ms"]) for p in of_phase)),
        }
    claim_order = [r["id"] for r in sorted(found, key=lambda r: r["started_at"])]
    queue_order = [
        r["id"]
        for r in sorted(found, key=lambda r: (r["severity_rank"], r["first_alert_at"], r["id"]))
    ]
    posts_per_channel = {channel(n): 0 for n in range(SERVICES)}
    for posted_channel, _ in model.posts:
        if posted_channel in posts_per_channel:
            posts_per_channel[posted_channel] += 1
    usages = [r["usage"] for r in found]
    report = {
        "at": datetime.now(UTC).isoformat(),
        "profile": {"name": profile_name, "latencyS": latency, "tokens": TOKENS},
        "investigations": SERVICES,
        "concurrencyCap": CONCURRENCY,
        "alertToRcaPostedS": {
            "median": round(median, 2),
            "p90": round(p90, 2),
            "min": round(min(seconds), 2),
            "max": round(max(seconds), 2),
            "all": sorted(round(s, 2) for s in seconds),
        },
        "perPhase": per_phase,
        "peaks": {
            "activeInvestigations": monitor.active_max,
            "modelCallsInFlight": model.peak_in_flight,
            "workerPoolCheckedOut": monitor.pool_checked_out_max,
            "workerPoolCapacity": settings.db.pool_size + 10,
            "appDbSessions": monitor.db_sessions_max,
            "eventLoopLagS": round(monitor.loop_lag_max_s, 3),
        },
        "modelCalls": model.calls,
        "usagePerInvestigation": usages[0] if usages else None,
        "claimOrderMatchesQueueOrder": claim_order == queue_order,
        "leaseLostEvents": logs.count("investigation_lease_lost"),
    }
    REPORTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    text = json.dumps(report, indent=2, default=str)
    (REPORTS / f"load-{stamp}-{profile_name}.json").write_text(text, encoding="utf-8")
    (REPORTS / "latest.json").write_text(text, encoding="utf-8")
    with capsys.disabled():
        print(f"\nT187a load report ({profile_name}):\n{text}")  # noqa: T201

    # Every investigation finished with exactly one post to its own channel.
    assert all(r["status"] == "COMPLETED" and r["outcome"] == "RCA" for r in found), found
    assert posts_per_channel == {channel(n): 1 for n in range(SERVICES)}, posts_per_channel
    assert all(r["attempts"] == 1 for r in found), "a delivery was retried"
    # SC-001
    assert median < SC_001_MEDIAN_S, report["alertToRcaPostedS"]
    # All ten ran concurrently under the cap.
    assert monitor.active_max == CONCURRENCY, report["peaks"]
    # No lease lost, nothing re-queued.
    assert "investigation_lease_lost" not in logs
    assert "investigation_leases_expired" not in logs
    assert all(r["started_at"] >= r["queued_at"] for r in found), "an investigation was re-queued"
    # Queue order: claimed by severity, then age.
    assert claim_order == queue_order
    # Independent budget ledgers: identical work, identical usage, nothing exhausted.
    assert all(r["exhausted_limit"] is None for r in found)
    # Each ledger counts exactly its own calls: one planner, analyst and verifier call, two
    # summarizer calls and the three recorded tool calls (a shared ledger would add up).
    per_call = {role: model.calls[role] // SERVICES for role in ROLES}
    assert all(model.calls[role] % SERVICES == 0 for role in ROLES), model.calls
    expected = {
        "tokens_in": sum(TOKENS[role][0] * per_call[role] for role in ROLES),
        "tokens_out": sum(TOKENS[role][1] * per_call[role] for role in ROLES),
        "tool_calls": 3,
    }
    ledgers = [{key: u.get(key) for key in expected} for u in usages]
    assert ledgers == [expected] * SERVICES, ledgers
    # Neither the DB pool nor the event loop was exhausted.
    assert monitor.pool_checked_out_max < settings.db.pool_size + 10, report["peaks"]
    assert "TimeoutError" not in logs
    assert monitor.loop_lag_max_s < MAX_LOOP_LAG_S, report["peaks"]
