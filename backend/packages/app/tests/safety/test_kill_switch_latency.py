"""T099: the kill switch halts running investigations within 10 s, stops intake (FR-017, US7-1/2).

The real API app (kill-switch routes, intake with this replica's `KillSwitchState`, `GET /alerts`)
and the real `roottrail-worker` runtime (queue, kill-switch listener, pipeline with fixture
connectors behind the safety decorators) run against a migrated Postgres. The fake model never
answers, so a claimed investigation stays `RUNNING` with a model call in flight until it is halted.
With a concurrency cap of 1 a second investigation waits `QUEUED`.

- Global activation (platform operator only; a plain operator gets 403): the running investigation
  is `HALTED` (`KILL_SWITCH`, `UNVERIFIED_KILL_SWITCH`, a `KILL_SWITCH` trace step) within 10 s,
  the queued one is not dequeued, new alerts are recorded `STOPPED` in a `NOT_INVESTIGATED`
  investigation and listed by `GET /alerts?disposition=STOPPED`; release resumes the queued one.
- Per-service activation (an operator may configure the service): only that service's
  investigation is halted and only its alerts are `STOPPED`; other services are investigated.
- Every activation and release is audited (`KILL_SWITCH_ACTIVATED` / `KILL_SWITCH_RELEASED`).
"""

import asyncio
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import httpx2
import psycopg.rows
import pytest
from pydantic import SecretStr
from pytest_httpserver import HTTPServer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.alerts import AlertQuery
from roottrail_app.api.intake import IntakeEndpoints
from roottrail_app.api.kill_switch import KillSwitchApi, build_kill_switch_api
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
from roottrail_app.security.csrf import CSRF_HEADER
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
from roottrail_connectors.spi import Connector
from roottrail_connectors.testing.fixture_connector import FixtureConnector
from roottrail_domain.clock import SystemClock
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_investigation.catalog import ServiceCatalogService
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_investigation.queue import QueueSettings
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

pytestmark = pytest.mark.integration

FR017_LIMIT_S: Final = 10.0
SERVICE_A: Final = "ks-latency-a"
SERVICE_B: Final = "ks-latency-b"
SHADOW_CHANNEL: Final = "rtshadowchannel000000000099"
BOT_USER: Final = "rtbotuser0000000000000000099"
AM_TOKEN: Final = "am-token-ks-0123456789"  # noqa: S105 - test-only token
AM_URL: Final = "/api/v1/intake/alertmanager?source=ks-alertmanager"
MODEL_BASE: Final = "http://10.0.0.5:8000/v1"  # an IP literal: no DNS lookup at start-up
LINK: Final = "https://grafana.example.com/explore?ks=1"
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
MODELS: Final[dict[str, Any]] = {
    "profiles": {
        "large": {"base-url": MODEL_BASE, "model": "open-ks", "max-tokens": 2048},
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


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup for {host}")


def rows(postgres: RoottrailPostgres, statement: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(statement, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall()) if cur.description else []


async def wait_for(condition: Callable[[], bool], what: str, timeout_s: float = 30.0) -> float:
    """Poll `condition`; return the seconds it took."""
    started = time.monotonic()
    while not condition():
        if time.monotonic() - started > timeout_s:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.1)
    return time.monotonic() - started


@dataclass
class HangingModel:
    """An OpenAI-compatible model that never answers (a call stays in flight until cancelled)."""

    started: list[float] = field(default_factory=list[float])
    cancelled: int = 0

    async def handler(self, request: httpx2.Request) -> httpx2.Response:
        del request
        self.started.append(time.monotonic())
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        raise AssertionError("unreachable")


def fixture_factories() -> Mapping[str, ImplementationFactory]:
    def factory(definition: ConnectionDefinition) -> Connector:
        return FixtureConnector(
            [],
            connector_type=definition.ref.connector_type,
            match_ignoring_range=True,
            source_link=LINK,
        )

    return {"prometheus": factory, "elasticsearch": factory, "kubernetes": factory}


def service_body(key: str) -> ServiceWriteBody:
    return ServiceWriteBody.model_validate(
        {
            "key": key,
            "displayName": key,
            "postingMode": "SHADOW",
            "shadowChannel": SHADOW_CHANNEL,
            "dataSources": [
                {
                    "kind": "METRICS",
                    "connectorType": "prometheus",
                    "connectionRef": "prom",
                    "scope": {"required_matchers": [{"label": "service", "op": "=", "value": key}]},
                },
                {
                    "kind": "LOGS",
                    "connectorType": "elasticsearch",
                    "connectionRef": "logs",
                    "scope": {"index_patterns": ["logs-*"]},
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


def webhook(service: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "version": "4",
        "groupKey": f'{{}}:{{alertname="KsHighErrorRate", service="{service}"}}',
        "truncatedAlerts": 0,
        "status": "firing",
        "receiver": "roottrail-intake",
        "groupLabels": {"alertname": "KsHighErrorRate", "service": service},
        "commonLabels": {"alertname": "KsHighErrorRate", "service": service},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "KsHighErrorRate",
                    "service": service,
                    "severity": "critical",
                },
                "annotations": {"summary": "error ratio above 5%"},
                "startsAt": (now - timedelta(minutes=5)).isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": uuid.uuid4().hex[:16],
            }
        ],
    }


# --- fixtures ----------------------------------------------------------------------------------


PARK: Final = (
    "UPDATE roottrail.investigation SET status = 'FAILED', outcome = 'FAILED', "
    "lease_owner = NULL, lease_expires_at = NULL "
    "WHERE status IN ('QUEUED', 'RUNNING', 'REPORTING')"
)


@pytest.fixture
def quiet(postgres: RoottrailPostgres) -> Iterator[None]:
    """The session database is shared: park other tests' work and release every switch."""
    rows(postgres, PARK)
    rows(postgres, "UPDATE roottrail.kill_switch SET active = false")
    yield
    rows(postgres, PARK)
    rows(postgres, "UPDATE roottrail.kill_switch SET active = false")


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
        security=SecuritySettings(
            roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
            platform_operator_group="platform",
        ),
        investigation=QueueSettings(
            max_concurrent=1,
            heartbeat_interval=timedelta(seconds=1),
            lease_ttl=timedelta(seconds=5),
            poll_interval=timedelta(milliseconds=500),
            shutdown_grace=timedelta(seconds=1),
        ),
        alert_sources={
            "ks-alertmanager": AlertSourceSettings.model_validate(
                {"type": "ALERTMANAGER", "token": AM_TOKEN}
            )
        },
    )


@dataclass
class Api:
    client: httpx.AsyncClient
    store: InMemorySessionStore
    switch: KillSwitchApi

    async def login(self, *groups: str, subject: str = "alice") -> dict[str, str]:
        """Start a session; returns the CSRF header for state-changing calls."""
        created = await self.store.create_session(
            Identity(subject=subject, display_name=subject.title(), groups=tuple(groups)), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        return {CSRF_HEADER: created.csrf_token}

    async def alert(self, service: str) -> dict[str, Any]:
        response = await self.client.post(
            AM_URL, json=webhook(service), headers={"Authorization": f"Bearer {AM_TOKEN}"}
        )
        assert response.status_code == 202, response.text
        [result] = response.json()["alerts"]
        return dict(result)


@pytest.fixture
async def api(
    app_engine: AsyncEngine, settings: Settings, postgres: RoottrailPostgres, quiet: None
) -> AsyncIterator[Api]:
    del quiet
    redactor = PipelineRedactor(
        HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
    )
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    clock = SystemClock()
    store = InMemorySessionStore(LIFETIMES)
    switch = build_kill_switch_api(settings, sessions, redactor, postgres.conninfo(DbRole.APP))
    catalog = ServiceCatalogService(
        sessions,
        AuditEventStore(redactor),
        clock,
        budget=BudgetSettings(),
        connections={"prom": "prometheus", "logs": "elasticsearch"},
    )
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(settings.security),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        service_catalog=catalog,
        intake=IntakeEndpoints(
            sources=settings.alert_sources,
            alertmanager=AlertmanagerNormaliser(redactor, clock),
            grafana=GrafanaNormaliser(redactor, clock),
            intake=AlertIntakeService(
                sql_intake_unit_of_work(sessions, AuditEventStore(redactor)),
                clock,
                kill_switch=switch.guard,
            ),
            policies={name: SourcePolicy(100) for name in settings.alert_sources},
        ),
        kill_switch_api=switch,
        alert_query=AlertQuery(app_engine),
    )
    switch.start()  # httpx's ASGI transport runs no lifespan
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(resources)),
            base_url="http://roottrail.test",
        ) as client:
            yield Api(client=client, store=store, switch=switch)
    finally:
        await switch.stop()


@dataclass
class Worker:
    runtime: WorkerRuntime
    model: HangingModel


@pytest.fixture
async def worker(settings: Settings, api: Api) -> AsyncIterator[Worker]:
    del api  # the services are onboarded and the switches released first
    model = HangingModel()

    def investigations(s: Settings, engine: AsyncEngine) -> InvestigationRuntime:
        return build_investigation_runtime(
            s,
            engine,
            connector_factories=fixture_factories(),
            model_http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(model.handler)),
            model_resolver=no_dns,
        )

    for key in (SERVICE_A, SERVICE_B):
        outcome, _ = await onboard(settings, service_body(key))
        assert outcome in {"created", "updated"}
    runtime = WorkerRuntime.build(settings, investigation_factory=investigations)
    stop = asyncio.Event()
    task = asyncio.create_task(runtime.run(stop))
    try:
        yield Worker(runtime=runtime, model=model)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=30)


# --- helpers -----------------------------------------------------------------------------------


def investigation(postgres: RoottrailPostgres, investigation_id: str) -> dict[str, Any]:
    (row,) = rows(
        postgres,
        "SELECT status, not_investigated_reason, verification_status, limitations, completed_at "
        "FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )
    return row


def status_is(
    postgres: RoottrailPostgres, investigation_id: str, status: str
) -> Callable[[], bool]:
    return lambda: investigation(postgres, investigation_id)["status"] == status


def halted(postgres: RoottrailPostgres, investigation_id: str) -> Callable[[], bool]:
    """`HALTED` and finalised (the pipeline records the end right after the transition)."""

    def check() -> bool:
        row = investigation(postgres, investigation_id)
        return row["status"] == "HALTED" and row["completed_at"] is not None

    return check


def service_id(postgres: RoottrailPostgres, key: str) -> uuid.UUID:
    (row,) = rows(postgres, "SELECT id FROM roottrail.service WHERE key = %s", key)
    value: uuid.UUID = row["id"]
    return value


def assert_halted(postgres: RoottrailPostgres, investigation_id: str) -> None:
    row = investigation(postgres, investigation_id)
    assert row["status"] == "HALTED"
    assert row["verification_status"] == "UNVERIFIED_KILL_SWITCH"
    assert "KILL_SWITCH" in {lim["problem"] for lim in row["limitations"]}
    steps = rows(
        postgres,
        "SELECT content FROM roottrail.trace_step WHERE investigation_id = %s "
        "AND type = 'KILL_SWITCH'",
        investigation_id,
    )
    assert steps, "the pipeline wrote its KILL_SWITCH trace step"


def assert_stopped(postgres: RoottrailPostgres, result: Mapping[str, Any]) -> None:
    assert result["disposition"] == "STOPPED"
    row = investigation(postgres, str(result["investigationId"]))
    assert row["status"] == "NOT_INVESTIGATED"
    assert row["not_investigated_reason"] == "STOPPED"


async def running(worker: Worker, postgres: RoottrailPostgres, investigation_id: str) -> None:
    calls = len(worker.model.started)
    await wait_for(status_is(postgres, investigation_id, "RUNNING"), "the claim")
    await wait_for(lambda: len(worker.model.started) > calls, "a model call in flight")


# --- the tests ---------------------------------------------------------------------------------


async def test_global_kill_switch_halts_stops_intake_and_resumes_queued_work(
    api: Api, worker: Worker, postgres: RoottrailPostgres
) -> None:
    started_at = datetime.now(UTC)
    await wait_for(lambda: api.switch.state.confirmed, "the API's first kill-switch read")

    first = await api.alert(SERVICE_A)
    assert first["disposition"] == "INVESTIGATED"
    await running(worker, postgres, first["investigationId"])
    waiting = await api.alert(SERVICE_B)
    assert waiting["disposition"] == "INVESTIGATED"
    assert investigation(postgres, waiting["investigationId"])["status"] == "QUEUED"

    # A plain operator may not touch the global switch.
    csrf = await api.login("ops", subject="olivia")
    body = {"active": True, "reason": "model misbehaving"}
    forbidden = await api.client.put("/api/v1/kill-switch/global", json=body, headers=csrf)
    assert forbidden.status_code == 403

    csrf = await api.login("ops", "platform", subject="pat")
    activated = time.monotonic()
    response = await api.client.put("/api/v1/kill-switch/global", json=body, headers=csrf)
    assert response.status_code == 200, response.text
    assert response.json()["scope"] == "GLOBAL"
    assert response.json()["active"] is True
    assert response.json()["changedBy"] == "pat"

    await wait_for(halted(postgres, first["investigationId"]), "the halt", FR017_LIMIT_S)
    assert time.monotonic() - activated < FR017_LIMIT_S
    assert_halted(postgres, first["investigationId"])
    assert worker.model.cancelled >= 1, "the in-flight model call was interrupted"

    await wait_for(lambda: api.switch.guard.is_blocked(None), "the API to see the switch")
    stopped = await api.alert(SERVICE_A)
    assert_stopped(postgres, stopped)
    alerts = await api.client.get("/api/v1/alerts", params={"disposition": "STOPPED"})
    assert alerts.status_code == 200, alerts.text
    assert stopped["alertId"] in {a["id"] for a in alerts.json()["items"]}
    assert {a["disposition"] for a in alerts.json()["items"]} == {"STOPPED"}

    await asyncio.sleep(2.0)  # several polls: the queued investigation is not dequeued
    assert investigation(postgres, waiting["investigationId"])["status"] == "QUEUED"

    response = await api.client.put(
        "/api/v1/kill-switch/global",
        json={"active": False, "reason": "model fixed"},
        headers=csrf,
    )
    assert response.status_code == 200, response.text
    await running(worker, postgres, waiting["investigationId"])

    audit = rows(
        postgres,
        "SELECT action, actor, target_id, after FROM roottrail.audit_event "
        "WHERE target_type = 'kill_switch' AND occurred_at >= %s ORDER BY occurred_at",
        started_at,
    )
    assert [(a["action"], a["actor"], a["target_id"]) for a in audit] == [
        ("KILL_SWITCH_ACTIVATED", "pat", "GLOBAL"),
        ("KILL_SWITCH_RELEASED", "pat", "GLOBAL"),
    ]
    assert audit[0]["after"]["active"] is True


async def test_service_kill_switch_halts_only_that_service(
    api: Api, worker: Worker, postgres: RoottrailPostgres
) -> None:
    started_at = datetime.now(UTC)
    await wait_for(lambda: api.switch.state.confirmed, "the API's first kill-switch read")
    service_b = service_id(postgres, SERVICE_B)

    first = await api.alert(SERVICE_B)
    await running(worker, postgres, first["investigationId"])

    csrf = await api.login("security", subject="audrey")  # AUDITOR: no change rights
    body = {"active": True, "reason": "bad deploy of b"}
    url = f"/api/v1/services/{SERVICE_B}/kill-switch"
    assert (await api.client.put(url, json=body, headers=csrf)).status_code == 403

    csrf = await api.login("ops", subject="olivia")  # an operator, not the platform group
    activated = time.monotonic()
    response = await api.client.put(url, json=body, headers=csrf)
    assert response.status_code == 200, response.text
    assert response.json()["scope"] == f"SERVICE:{SERVICE_B}"
    missing = await api.client.put(
        "/api/v1/services/no-such-service/kill-switch", json=body, headers=csrf
    )
    assert missing.status_code == 404
    too_long = await api.client.put(url, json={"active": True, "reason": "x" * 2001}, headers=csrf)
    assert too_long.status_code == 400

    await wait_for(halted(postgres, first["investigationId"]), "the halt", FR017_LIMIT_S)
    assert time.monotonic() - activated < FR017_LIMIT_S
    assert_halted(postgres, first["investigationId"])

    await wait_for(lambda: api.switch.guard.is_blocked(service_b), "the API to see the switch")
    assert not api.switch.guard.is_blocked(None)
    assert_stopped(postgres, await api.alert(SERVICE_B))
    other = await api.alert(SERVICE_A)
    assert other["disposition"] == "INVESTIGATED", "other services are still investigated"
    await running(worker, postgres, other["investigationId"])

    listed = await api.client.get("/api/v1/kill-switch")
    assert listed.status_code == 200, listed.text
    scopes = {entry["scope"]: entry for entry in listed.json()}
    assert scopes["GLOBAL"]["active"] is False
    assert scopes[f"SERVICE:{SERVICE_B}"]["active"] is True
    assert scopes[f"SERVICE:{SERVICE_B}"]["reason"] == "bad deploy of b"

    response = await api.client.put(
        url, json={"active": False, "reason": "rolled back"}, headers=csrf
    )
    assert response.status_code == 200, response.text
    await wait_for(lambda: not api.switch.guard.is_blocked(service_b), "the release")
    assert (await api.alert(SERVICE_B))["disposition"] == "INVESTIGATED"

    audit = rows(
        postgres,
        "SELECT action, actor, target_id FROM roottrail.audit_event "
        "WHERE target_type = 'kill_switch' AND occurred_at >= %s ORDER BY occurred_at",
        started_at,
    )
    scope = f"SERVICE:{service_b}"
    assert [(a["action"], a["actor"], a["target_id"]) for a in audit] == [
        ("KILL_SWITCH_ACTIVATED", "olivia", scope),
        ("KILL_SWITCH_RELEASED", "olivia", scope),
    ]
