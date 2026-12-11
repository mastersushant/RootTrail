"""T100: the worker fails closed when it cannot confirm the kill-switch state (FR-038, US7-4, V15).

A dedicated migrated Postgres container (it is frozen with `docker pause`, so it is not the shared
session database) and the real worker parts: `KillSwitchListener`/`KillSwitchState`, the pipeline
with fixture connectors behind the safety decorators, `InvestigationWorker` over the Postgres queue
(recording its claims and lease recoveries). The fake model never answers, so the investigation
is `RUNNING` with a model call in flight when the database is frozen.

While frozen past the 6 s staleness: the state turns `UNCONFIRMED`, the in-flight call is cancelled,
no model or connector call starts afterwards, nothing is claimed or recovered, and the worker stops
heartbeating (the 3 s lease expires during the freeze). After unpause the investigation is
`HALTED` with reason `KILL_SWITCH_UNCONFIRMED` (never re-queued or failed) and the worker resumes
claiming once it has read the state again.

Check on arrival (user decision 2026-12-11, V15): the intake snapshots the replica's kill-switch
state when the notification arrives. An alert that arrives while the state is `UNCONFIRMED` is
recorded `STOPPED` (never queued or investigated), even when the database is back and the state is
confirmed again before the intake transaction writes.
"""

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx2
import psycopg.rows
import pytest
from pydantic import SecretStr
from pytest_httpserver import HTTPServer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.services import ServiceWriteBody
from roottrail_app.config import Settings
from roottrail_app.config.connector_settings import ConnectionSettings, ConnectorsSettings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.mattermost_settings import MattermostSettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.jobs.onboard import onboard
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.wiring.connector_wiring import ConnectionDefinition, ImplementationFactory
from roottrail_app.wiring.investigation_wiring import (
    InvestigationRuntime,
    build_investigation_runtime,
)
from roottrail_connectors.spi import Connector, ConnectorQuery, ConnectorResult, ExecutionContext
from roottrail_connectors.testing.fixture_connector import FixtureConnector
from roottrail_domain.clock import SystemClock
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    IntakeDispositionResult,
    IntakeStore,
    sql_intake_unit_of_work,
)
from roottrail_investigation.queue import (
    KILL_SWITCH_UNCONFIRMED,
    ClaimedInvestigation,
    HaltSince,
    InvestigationWorker,
    PostgresQueueRepository,
    QueueSettings,
    RecoveryReport,
)
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.killswitch import KillSwitchGuard
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

SERVICE: Final = "ks-fail-closed"
SOURCE: Final = "ks-fc-alertmanager"
SHADOW_CHANNEL: Final = "rtshadowchannel000000000098"
BOT_USER: Final = "rtbotuser0000000000000000098"
MODEL_BASE: Final = "http://10.0.0.5:8000/v1"
LINK: Final = "https://grafana.example.com/explore?ksfc=1"
FREEZE_S: Final = 12.0
SETTINGS_QUEUE: Final = QueueSettings(
    max_concurrent=1,
    heartbeat_interval=timedelta(seconds=1),
    lease_ttl=timedelta(seconds=3),
    poll_interval=timedelta(milliseconds=500),
    shutdown_grace=timedelta(seconds=1),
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


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup for {host}")


@dataclass
class Calls:
    """Monotonic start times of the external calls the worker made."""

    model: list[float] = field(default_factory=list[float])
    connector: list[float] = field(default_factory=list[float])
    claims: list[float] = field(default_factory=list[float])
    recoveries: list[float] = field(default_factory=list[float])
    model_cancelled: int = 0

    async def model_handler(self, request: httpx2.Request) -> httpx2.Response:
        del request
        self.model.append(time.monotonic())
        try:
            await asyncio.sleep(3600)  # never answers
        except asyncio.CancelledError:
            self.model_cancelled += 1
            raise
        raise AssertionError("unreachable")


class RecordingConnector(FixtureConnector):
    def __init__(self, calls: Calls, connector_type: str) -> None:
        super().__init__(
            [], connector_type=connector_type, match_ignoring_range=True, source_link=LINK
        )
        self._calls = calls

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        self._calls.connector.append(time.monotonic())
        return await super().execute(query, ctx)


class RecordingQueue(PostgresQueueRepository):
    def __init__(self, engine: AsyncEngine, calls: Calls) -> None:
        super().__init__(engine)
        self._calls = calls

    async def claim(
        self, owner: str, *, max_active: int, lease_ttl: timedelta
    ) -> ClaimedInvestigation | None:
        self._calls.claims.append(time.monotonic())
        return await super().claim(owner, max_active=max_active, lease_ttl=lease_ttl)

    async def recover_expired(
        self, *, limit: int = 100, halt_since: HaltSince | None = None
    ) -> RecoveryReport:
        self._calls.recoveries.append(time.monotonic())
        return await super().recover_expired(limit=limit, halt_since=halt_since)


def factories(calls: Calls) -> Mapping[str, ImplementationFactory]:
    def factory(definition: ConnectionDefinition) -> Connector:
        return RecordingConnector(calls, definition.ref.connector_type)

    return {"prometheus": factory, "elasticsearch": factory}


def rows(postgres: RoottrailPostgres, statement: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(statement, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall()) if cur.description else []


async def wait_for(condition: Callable[[], bool], what: str, timeout_s: float = 30.0) -> float:
    """Poll `condition`; return the monotonic time it became true."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.05)
    return time.monotonic()


def webhook() -> bytes:
    now = datetime.now(UTC)
    return json.dumps(
        {
            "version": "4",
            "groupKey": f'{{}}:{{service="{SERVICE}"}}',
            "status": "firing",
            "receiver": "roottrail-intake",
            "groupLabels": {"service": SERVICE},
            "commonLabels": {"service": SERVICE},
            "commonAnnotations": {},
            "externalURL": "http://alertmanager:9093",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {"alertname": "KsDown", "service": SERVICE, "severity": "critical"},
                    "annotations": {"summary": "down"},
                    "startsAt": (now - timedelta(minutes=3)).isoformat(),
                    "endsAt": "0001-01-01T00:00:00Z",
                    "generatorURL": "http://prometheus:9090/graph",
                    "fingerprint": uuid.uuid4().hex[:16],
                }
            ],
        }
    ).encode()


SERVICE_BODY: Final[dict[str, Any]] = {
    "key": SERVICE,
    "displayName": SERVICE,
    "postingMode": "SHADOW",
    "shadowChannel": SHADOW_CHANNEL,
    "dataSources": [
        {
            "kind": "METRICS",
            "connectorType": "prometheus",
            "connectionRef": "prom",
            "scope": {"required_matchers": [{"label": "service", "op": "=", "value": SERVICE}]},
        },
        {
            "kind": "LOGS",
            "connectorType": "elasticsearch",
            "connectionRef": "logs",
            "scope": {"index_patterns": ["logs-*"]},
        },
    ],
    "routingRules": [
        {"priority": 1, "matchers": [{"label": "service", "op": "=", "value": SERVICE}]}
    ],
    "budget": {"maxTokens": 40000, "maxToolCalls": 10},
    "owningGroups": ["team-a"],
    "enabled": True,
}


# --- fixtures ----------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def frozen_db() -> Iterator[RoottrailPostgres]:
    """Its own container: freezing the shared session database would stall other tests."""
    with RoottrailPostgres() as database:
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(database.migrate).result()
        yield database


@pytest.fixture
def settings(
    frozen_db: RoottrailPostgres,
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
        db=DbSettings(url=SecretStr(frozen_db.url(DbRole.APP))),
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
        investigation=SETTINGS_QUEUE,
    )


@dataclass
class Stack:
    runtime: InvestigationRuntime
    worker: InvestigationWorker
    calls: Calls
    intake: AlertIntakeService
    normaliser: AlertmanagerNormaliser

    async def alert(self) -> uuid.UUID:
        [result] = await self.intake.ingest(self.normaliser.normalise(webhook(), SOURCE))
        assert result.investigation_id is not None
        return result.investigation_id


@pytest.fixture
async def stack(settings: Settings, frozen_db: RoottrailPostgres) -> AsyncIterator[Stack]:
    outcome, _ = await onboard(settings, ServiceWriteBody.model_validate(SERVICE_BODY))
    assert outcome in {"created", "updated"}
    engine = frozen_db.engine(DbRole.APP)
    calls = Calls()
    clock = SystemClock()
    runtime = build_investigation_runtime(
        settings,
        engine,
        connector_factories=factories(calls),
        model_http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(calls.model_handler)),
        model_resolver=no_dns,
    )
    worker = InvestigationWorker(
        RecordingQueue(engine, calls),
        runtime.run_claimed,
        owner="fail-closed-worker",
        settings=SETTINGS_QUEUE,
        kill_switch=runtime.kill_switch,
    )
    redactor = PipelineRedactor(
        HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
    )
    sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
    stop = asyncio.Event()
    listener = asyncio.create_task(runtime.run_kill_switch_listener(stop))
    loop = asyncio.create_task(worker.run(stop))
    try:
        yield Stack(
            runtime=runtime,
            worker=worker,
            calls=calls,
            intake=AlertIntakeService(sql_intake_unit_of_work(sessions), clock),
            normaliser=AlertmanagerNormaliser(redactor, clock),
        )
    finally:
        stop.set()
        await asyncio.wait_for(asyncio.gather(listener, loop, return_exceptions=True), 60)
        await runtime.aclose()
        await engine.dispose()


def investigation(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> dict[str, Any]:
    (row,) = rows(
        postgres,
        "SELECT status, started_at, queued_at, completed_at, limitations, verification_status "
        "FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )
    return row


# --- the test ----------------------------------------------------------------------------------


async def test_frozen_database_halts_the_investigation_and_claims_nothing(
    stack: Stack, frozen_db: RoottrailPostgres
) -> None:
    state = stack.runtime.kill_switch_state
    await wait_for(lambda: state.confirmed, "the worker's first kill-switch read")

    first = await stack.alert()
    await wait_for(lambda: first in stack.worker.running, "the claim")
    await wait_for(lambda: bool(stack.calls.model), "a model call in flight")
    queued_at = investigation(frozen_db, first)["queued_at"]

    frozen_at = time.monotonic()
    await asyncio.to_thread(frozen_db.pause)
    try:
        unconfirmed_at = await wait_for(lambda: not state.confirmed, "UNCONFIRMED", 15)
        staleness = state.max_staleness.total_seconds()
        assert unconfirmed_at - frozen_at <= staleness + 1.0, "fail closed after the staleness"
        await wait_for(lambda: stack.calls.model_cancelled >= 1, "the in-flight call cancelled", 2)
        remaining = FREEZE_S - (time.monotonic() - frozen_at)
        await asyncio.sleep(max(remaining, 0.0))  # the 3 s lease expires meanwhile
        assert not state.confirmed
    finally:
        await asyncio.to_thread(frozen_db.unpause)
    confirmed_at = await wait_for(lambda: state.confirmed, "a confirmed read after unpause")

    assert not [t for t in stack.calls.model if t >= unconfirmed_at], "no model call afterwards"
    assert not [t for t in stack.calls.connector if t >= unconfirmed_at], "no connector call"
    assert not [t for t in stack.calls.claims if unconfirmed_at <= t < confirmed_at]
    assert not [t for t in stack.calls.recoveries if unconfirmed_at <= t < confirmed_at]

    def finalised() -> bool:
        row = investigation(frozen_db, first)
        return row["status"] == "HALTED" and row["completed_at"] is not None

    await wait_for(finalised, "HALTED after unpause")
    row = investigation(frozen_db, first)
    assert row["queued_at"] == queued_at, "never re-queued by the expired-lease rule"
    assert KILL_SWITCH_UNCONFIRMED in {lim["problem"] for lim in row["limitations"]}
    assert "LEASE_EXPIRED" not in {lim["problem"] for lim in row["limitations"]}
    assert row["verification_status"] == "UNVERIFIED_KILL_SWITCH"

    # Resumed: the next investigation is claimed once the state is confirmed again.
    calls_before = len(stack.calls.model)
    second = await stack.alert()
    await wait_for(lambda: second in stack.worker.running, "a claim after recovery")
    await wait_for(lambda: len(stack.calls.model) > calls_before, "model calls again")


async def test_alert_arriving_unconfirmed_is_stopped_even_if_the_database_returns_first(
    stack: Stack, frozen_db: RoottrailPostgres
) -> None:
    state = stack.runtime.kill_switch_state
    await wait_for(lambda: state.confirmed, "the first kill-switch read")
    engine = frozen_db.engine(DbRole.APP)
    real = sql_intake_unit_of_work(async_sessionmaker[AsyncSession](engine, expire_on_commit=False))

    @contextlib.asynccontextmanager
    async def after_recovery() -> AsyncGenerator[IntakeStore]:
        """The database is back and the state confirmed again before the intake writes."""
        await wait_for(lambda: state.confirmed, "a confirmed read after unpause")
        async with real() as store:
            yield store

    intake = AlertIntakeService(after_recovery, SystemClock(), kill_switch=KillSwitchGuard(state))
    alerts = stack.normaliser.normalise(webhook(), SOURCE)
    try:
        await asyncio.to_thread(frozen_db.pause)
        try:
            await wait_for(lambda: not state.confirmed, "UNCONFIRMED", 15)
            arrival = asyncio.create_task(intake.ingest(alerts))
            await asyncio.sleep(0.5)
            assert not arrival.done(), "the intake waits for the database"
        finally:
            await asyncio.to_thread(frozen_db.unpause)
        [result] = await asyncio.wait_for(arrival, 30)
        assert state.confirmed, "the state was confirmed again before the write"

        assert result.disposition is IntakeDispositionResult.STOPPED
        assert result.investigation_id is not None
        await asyncio.sleep(SETTINGS_QUEUE.poll_interval.total_seconds() * 4)
        (row,) = rows(
            frozen_db,
            "SELECT status, not_investigated_reason, queued_at, started_at "
            "FROM roottrail.investigation WHERE id = %s",
            result.investigation_id,
        )
        assert row["status"] == "NOT_INVESTIGATED"
        assert row["not_investigated_reason"] == "STOPPED"
        assert row["queued_at"] is None, "never queued"
        assert row["started_at"] is None, "never investigated"
        assert result.investigation_id not in stack.worker.running
    finally:
        await engine.dispose()
