"""T186: no secret or unredacted payload reaches the structlog JSON logs or OpenTelemetry spans.

Every test runs with the production log pipeline (`configure_logging`: structlog JSON with the
redacting processor, stdlib bridged) writing to a buffer at DEBUG, and with an in-memory span
exporter behind the production `ContentFreeSpanExporter` on the global tracer provider (the
pipeline and model gateway use module-level tracers); the intake and import apps are also
FastAPI- and SQLAlchemy-instrumented. After each test, neither the JSON log text nor any exported
span (name, attributes, events, status) holds a canary, and the RootTrail-owned spans carry no
canary even before the export filter.

Real code paths: the trust boundary helpers directly (log fields, exceptions, stdlib extras,
spans), webhook intake (also a rejected token), the full pipeline with fixture connectors and a
fake model through the worker runtime (the harness of the T068 end-to-end test, loaded by path),
the historical import (API upload and `ImportRunner`) and grading.

Canaries are built by concatenation so that no literal secret sits in the source.
"""

import asyncio
import importlib.util
import io
import json
import logging
import uuid
import zipfile
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Final

import httpx
import httpx2
import pytest
import structlog
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import (  # pyright: ignore[reportMissingTypeStubs]
    SQLAlchemyInstrumentor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import CollectorRegistry
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.admin.imports import ImportEndpoint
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
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.jobs.onboard import onboard
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.observability.logging import LOG_FIELDS, configure_logging
from roottrail_app.observability.telemetry import ContentFreeSpanExporter, Telemetry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing import grading
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_app.wiring.investigation_wiring import (
    InvestigationRuntime,
    build_investigation_runtime,
)
from roottrail_app.worker.import_runner import build_import_runner
from roottrail_app.worker.runtime import WorkerRuntime
from roottrail_domain.clock import SystemClock
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

# --- canaries (built from parts: never a committed literal) -----------------------------------

AWS_KEY: Final = "AKIA" + "QX7T" + "LOGS" + "PANS" + "CNRY"
GH_TOKEN: Final = "ghp" + "_" + "L0gR3d4ct10nC4n4ry" + "000000000000000000"
PASSWORD: Final = "Sup3r" + "S3cret" + "-Canary!"
EMAIL: Final = "log.canary" + "@" + "example-corp.com"
CARD: Final = "4111" + "1111" + "1111" + "1111"
SOURCE_TOKEN: Final = "am-" + "log-redaction-" + "0123456789abcdef"
WRONG_TOKEN: Final = "wrong-" + "bearer-" + "5f8d0c2e9a7b6c41"
CANARIES: Final = (AWS_KEY, GH_TOKEN, PASSWORD, EMAIL, CARD, SOURCE_TOKEN, WRONG_TOKEN)
PAYLOAD: Final = f"key {AWS_KEY} pushed {GH_TOKEN} password={PASSWORD} by {EMAIL} card {CARD}"

AM_URL: Final = "/api/v1/intake/alertmanager?source=log-redaction-am"
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)


# --- sinks -------------------------------------------------------------------------------------


@dataclass
class Sinks:
    logs: io.StringIO
    exported: InMemorySpanExporter
    raw: InMemorySpanExporter
    provider: TracerProvider

    def telemetry(self) -> Telemetry:
        return Telemetry(
            tracer_provider=self.provider,
            meter_provider=MeterProvider(),
            registry=CollectorRegistry(auto_describe=True),
        )

    def log_lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.logs.getvalue().splitlines() if line.strip()]

    def assert_clean(self, *extra: str) -> None:
        canaries = (*CANARIES, *extra)
        text = self.logs.getvalue()
        for line in self.log_lines():  # every line is one JSON object (no raw text slips out)
            assert isinstance(line, dict)
        for canary in canaries:
            assert canary not in text, f"canary in the JSON logs: {canary[:6]}..."
        exported = json.dumps([_span_dump(s) for s in self.exported.get_finished_spans()])
        for canary in canaries:
            assert canary not in exported, f"canary in an exported span: {canary[:6]}..."
        owned = [s for s in self.raw.get_finished_spans() if _roottrail_owned(s)]
        raw = json.dumps([_span_dump(s) for s in owned])
        for canary in canaries:
            assert canary not in raw, f"canary in a RootTrail span attribute: {canary[:6]}..."


def _roottrail_owned(span: ReadableSpan) -> bool:
    scope = span.instrumentation_scope
    return scope is not None and scope.name.startswith("roottrail")


def _span_dump(span: ReadableSpan) -> dict[str, Any]:
    return {
        "name": span.name,
        "attributes": {k: str(v) for k, v in (span.attributes or {}).items()},
        "events": [
            {"name": e.name, "attributes": {k: str(v) for k, v in (e.attributes or {}).items()}}
            for e in span.events
        ],
        "status": span.status.description,
        "links": [{k: str(v) for k, v in (link.attributes or {}).items()} for link in span.links],
    }


class _Recorder(SpanProcessor):
    """Hands finished spans to an exporter while active (a provider's processors cannot be
    removed, so a finished test switches its recorder off instead)."""

    def __init__(self, exporter: InMemorySpanExporter | ContentFreeSpanExporter) -> None:
        self._exporter = exporter
        self.active = True

    def on_end(self, span: ReadableSpan) -> None:
        if self.active:
            self._exporter.export([span])


def _global_provider() -> TracerProvider:
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        trace.set_tracer_provider(TracerProvider())
        provider = trace.get_tracer_provider()
    assert isinstance(provider, TracerProvider), "another test installed a foreign provider"
    return provider


@pytest.fixture
def sinks() -> Iterator[Sinks]:
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    buffer = io.StringIO()
    configure_logging(logging.DEBUG, stream=buffer)
    provider = _global_provider()
    exported, raw = InMemorySpanExporter(), InMemorySpanExporter()
    filtered = _Recorder(ContentFreeSpanExporter(exported))
    unfiltered = _Recorder(raw)
    provider.add_span_processor(filtered)
    provider.add_span_processor(unfiltered)
    try:
        yield Sinks(buffer, exported, raw, provider)
    finally:
        filtered.active = unfiltered.active = False
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)
        structlog.reset_defaults()


# --- the logging and span boundary itself ------------------------------------------------------


def test_log_fields_exceptions_and_extras_are_redacted(sinks: Sinks) -> None:
    log = structlog.get_logger("roottrail.test")
    for field_name in sorted(LOG_FIELDS - {"event"}):
        log.info("field check", **{field_name: PAYLOAD})
    log.warning(PAYLOAD, payload={"nested": [PAYLOAD]}, body=PAYLOAD, headers={"x": PAYLOAD})
    try:
        raise RuntimeError(PAYLOAD)
    except RuntimeError:
        log.exception("connector call failed")
        logging.getLogger("roottrail.stdlib").exception("stdlib %s", PAYLOAD)
    logging.getLogger("roottrail.stdlib").warning(
        "extra fields", extra={"reason": PAYLOAD, "query": PAYLOAD, "status": 500}
    )
    lines = sinks.log_lines()
    assert len(lines) >= len(LOG_FIELDS) + 3
    assert any("<SECRET:" in json.dumps(line) for line in lines)  # redacted, not just dropped
    assert any("query" in line.get("dropped_fields", []) for line in lines)
    sinks.assert_clean()


def test_span_attributes_events_and_status_are_content_free(sinks: Sinks) -> None:
    tracer = sinks.provider.get_tracer("roottrail.test.foreign")
    with tracer.start_as_current_span(f"GET /x?q={AWS_KEY}") as span:
        span.set_attribute("roottrail.investigation.id", str(uuid.uuid4()))
        span.set_attribute("http.url", f"https://api.local/cb?code={GH_TOKEN}")
        span.set_attribute("db.statement", f"SELECT '{PASSWORD}'")
        span.set_attribute("roottrail.prompt", PAYLOAD)
        span.add_event("exception", {"exception.message": PAYLOAD, "exception.type": "E"})
        span.set_status(trace.Status(trace.StatusCode.ERROR, PAYLOAD))
    [exported] = sinks.exported.get_finished_spans()
    assert set(exported.attributes or {}) == {"roottrail.investigation.id"}
    assert exported.status.description is None
    # Only the span name is not filtered: span names are constants in RootTrail code (the
    # FastAPI instrumentation names server spans by route template, never by raw path).
    dump = json.dumps(_span_dump(exported) | {"name": ""})
    for canary in CANARIES:
        assert canary not in dump


# --- intake ------------------------------------------------------------------------------------


@pytest.fixture
async def intake_client(app_engine: AsyncEngine, sinks: Sinks) -> AsyncIterator[httpx.AsyncClient]:
    redactor = PipelineRedactor(HmacPseudonymiser(b"r" * 32))
    clock = SystemClock()
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    sources = {
        "log-redaction-am": AlertSourceSettings.model_validate(
            {"type": "ALERTMANAGER", "token": SOURCE_TOKEN}
        )
    }
    resources = ApiResources(
        security=SecurityServices(
            session_store=InMemorySessionStore(LIFETIMES),
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SecuritySettings()),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        intake=IntakeEndpoints(
            sources=sources,
            alertmanager=AlertmanagerNormaliser(redactor, clock),
            grafana=GrafanaNormaliser(redactor, clock),
            intake=AlertIntakeService(sql_intake_unit_of_work(sessions), clock),
            policies={name: SourcePolicy(100) for name in sources},
        ),
    )
    app = create_app(resources, telemetry=sinks.telemetry())
    SQLAlchemyInstrumentor().instrument(
        engine=app_engine.sync_engine, tracer_provider=sinks.provider, enable_commenter=False
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
        ) as client:
            yield client
    finally:
        SQLAlchemyInstrumentor().uninstrument()
        FastAPIInstrumentor.uninstrument_app(app)


def _webhook(service: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    return {
        "version": "4",
        "groupKey": '{}:{alertname="LogRedaction"}',
        "status": "firing",
        "receiver": "roottrail-intake",
        "groupLabels": {"alertname": "LogRedaction"},
        "commonLabels": {"alertname": "LogRedaction"},
        "commonAnnotations": {"runbook": f"https://wiki.local/rb?token={GH_TOKEN}"},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "LogRedaction",
                    "service": service,
                    "owner_email": EMAIL,
                    "instance": f"pod-{uuid.uuid4().hex[:8]}",
                },
                "annotations": {"description": PAYLOAD, "summary": f"password: {PASSWORD}"},
                "startsAt": (now - timedelta(minutes=5)).isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": f"http://prometheus:9090/graph?g0.expr={AWS_KEY}",
                "fingerprint": uuid.uuid4().hex[:16],
            }
        ],
    }


async def test_intake_logs_and_spans_carry_no_secrets(
    intake_client: httpx.AsyncClient, sinks: Sinks
) -> None:
    accepted = await intake_client.post(
        AM_URL,
        json=_webhook(f"not-onboarded-{uuid.uuid4().hex[:6]}"),
        headers={"Authorization": f"Bearer {SOURCE_TOKEN}"},
    )
    assert accepted.status_code == 202, accepted.text
    rejected = await intake_client.post(
        AM_URL, json=_webhook("x"), headers={"Authorization": f"Bearer {WRONG_TOKEN}"}
    )
    assert rejected.status_code == 401
    malformed = await intake_client.post(
        AM_URL + f"&debug={AWS_KEY}",
        content=b'{"alerts": "' + PAYLOAD.encode() + b'"',
        headers={"Authorization": f"Bearer {SOURCE_TOKEN}", "Content-Type": "application/json"},
    )
    assert malformed.status_code in {400, 422}
    names = {s.name for s in sinks.exported.get_finished_spans()}
    assert any("/api/v1/intake" in name for name in names), names  # the API was traced
    sinks.assert_clean()


# --- the pipeline with fixture connectors (T068 harness) ---------------------------------------


def _e2e() -> ModuleType:
    """The T068 end-to-end module, loaded by path (importlib mode: tests cannot import tests)."""
    path = Path(__file__).parents[1] / "integration" / "e2e" / "test_automatic_rca.py"
    spec = importlib.util.spec_from_file_location("roottrail_t186_e2e_harness", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pipeline_settings(
    e2e: ModuleType, postgres: RoottrailPostgres, mattermost: str, tmp_path: Path
) -> Settings:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "redaction-hmac").write_bytes(b"r" * 32)
    (secrets / "callback-hmac").write_bytes(b"c" * 32)
    (secrets / "mattermost-token").write_text("mm-" + "log-redaction-token", encoding="utf-8")
    connections = {
        "prom": ConnectionSettings(type="prometheus"),
        "logs": ConnectionSettings(type="elasticsearch"),
        "k8s": ConnectionSettings(type="kubernetes"),
    }
    return Settings(  # pyright: ignore[reportCallIssue] - the profile comes from the environment
        db=DbSettings(url=SecretStr(postgres.url(DbRole.APP))),
        redaction=RedactionSettings(hmac_key_file=secrets / "redaction-hmac"),
        connectors=ConnectorsSettings(connections=connections),
        models=ModelProfilesSettings.model_validate(e2e.MODELS),
        mattermost=MattermostSettings(
            base_url=mattermost,
            bot_user_id=e2e.BOT_USER,
            token_file=secrets / "mattermost-token",
            callback_hmac_key_file=secrets / "callback-hmac",
        ),
        observability=ObservabilitySettings(worker_http_port=e2e.free_port()),
        alert_sources={
            "local-alertmanager": AlertSourceSettings.model_validate(
                {"type": "ALERTMANAGER", "token": SOURCE_TOKEN}
            )
        },
    )


async def test_pipeline_with_fixtures_logs_and_spans_carry_no_secrets(
    app_engine: AsyncEngine,
    postgres: RoottrailPostgres,
    sinks: Sinks,
    httpserver: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    e2e = _e2e()
    e2e.rows(postgres, e2e.PARK)
    e2e.rows(postgres, "UPDATE roottrail.kill_switch SET active = false")
    httpserver.expect_request("/api/v4/posts", method="POST").respond_with_json(
        {"id": "rtpost000000000000000000186", "channel_id": e2e.SHADOW_CHANNEL}, status=201
    )
    settings = _pipeline_settings(e2e, postgres, httpserver.url_for("/").rstrip("/"), tmp_path)
    redactor = PipelineRedactor(HmacPseudonymiser(b"r" * 32))
    clock = SystemClock()
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    intake = IntakeEndpoints(
        sources=settings.alert_sources,
        alertmanager=AlertmanagerNormaliser(redactor, clock),
        grafana=GrafanaNormaliser(redactor, clock),
        intake=AlertIntakeService(sql_intake_unit_of_work(sessions), clock),
        policies={name: SourcePolicy(100) for name in settings.alert_sources},
    )
    resources = ApiResources(
        security=SecurityServices(
            session_store=InMemorySessionStore(LIFETIMES),
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SecuritySettings()),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        intake=intake,
    )
    # A service of its own: with the shared session database, an alert for the T068 service would
    # be correlated onto that test's finished investigation and never reach the pipeline here.
    service = f"t186-{uuid.uuid4().hex[:8]}"
    service_body = json.loads(json.dumps(e2e.SERVICE_BODY))
    service_body["key"] = service
    service_body["routingRules"][0]["matchers"][0]["value"] = service
    await onboard(settings, ServiceWriteBody.model_validate(service_body))
    now = datetime.now(UTC)
    model = e2e.FakeModel()

    def investigations(s: Settings, engine: AsyncEngine) -> InvestigationRuntime:
        return build_investigation_runtime(
            s,
            engine,
            connector_factories=e2e.fixture_factories(now),
            model_http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(model.handler)),
            model_resolver=e2e.no_dns,
        )

    body = e2e.webhook(now)
    alert = body["alerts"][0]
    for labels in (alert["labels"], body["groupLabels"], body["commonLabels"]):
        labels["service"] = service
    body["groupKey"] = f'{{}}:{{alertname="DemoHighErrorRate", service="{service}"}}'
    alert["annotations"]["description"] += f" {PAYLOAD}"
    alert["annotations"]["owner"] = EMAIL

    runtime = WorkerRuntime.build(settings, investigation_factory=investigations)
    stop = asyncio.Event()
    worker = asyncio.create_task(runtime.run(stop))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(resources)),
            base_url="http://roottrail.test",
        ) as client:
            response = await client.post(
                e2e.AM_URL, json=body, headers={"Authorization": f"Bearer {SOURCE_TOKEN}"}
            )
        assert response.status_code == 202, response.text
        [result] = response.json()["alerts"]
        investigation_id = result["investigationId"]
        assert result["disposition"] == "INVESTIGATED", result
        assert investigation_id is not None, result

        def finished() -> bool:
            if worker.done():
                worker.result()
            found = e2e.rows(
                postgres,
                "SELECT status FROM roottrail.investigation WHERE id = %s",
                investigation_id,
            )
            return bool(found) and found[0]["status"] in {"COMPLETED", "FAILED", "HALTED"}

        await e2e.wait_for(finished)
    finally:
        stop.set()
        await asyncio.wait_for(worker, timeout=30)

    [investigation] = e2e.rows(
        postgres, "SELECT status FROM roottrail.investigation WHERE id = %s", investigation_id
    )
    assert investigation["status"] == "COMPLETED"

    owned = [s for s in sinks.raw.get_finished_spans() if _roottrail_owned(s)]
    assert owned, "the pipeline and model gateway spans were not recorded"
    assert model.requests
    sinks.assert_clean(e2e.CANARY)


# --- historical import -------------------------------------------------------------------------


class _Embedder:
    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        del timeout_s
        return EmbeddingReply(
            vectors=tuple(tuple([0.25] * 1024) for _ in texts),
            usage=TokenUsage(input_tokens=1),
            profile="embedder",
            model_name="bge-m3",
            latency_s=0.01,
        )


class _Switch:
    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        del service_id
        return False


def _bundle(service: str) -> bytes:
    record = {
        "sourceSystem": "jira-t186",
        "sourceId": f"T186-{uuid.uuid4().hex[:8]}",
        "service": service,
        "title": f"Outage reported by {EMAIL}",
        "startedAt": "2026-10-01T10:00:00Z",
        "resolvedAt": "2026-10-01T11:00:00Z",
        "alerts": [{"name": "HighErrorRate", "labels": {"owner": EMAIL}}],
        "rootCause": f"Deploy leaked aws_access_key_id={AWS_KEY} into the config map",
        "rootCauseCategory": "DEPLOY",
        "resolution": f"rotated; password={PASSWORD}",
        "links": [{"url": f"https://wiki.local/pm?token={GH_TOKEN}"}],
        "evidenceSnapshot": {
            "logs": [
                {
                    "query": "level:error",
                    "lines": [{"ts": "2026-10-01T10:05:00Z", "message": PAYLOAD}],
                }
            ]
        },
    }
    manifest = {
        "schemaVersion": "1.0",
        "exportedAt": "2026-12-01T09:00:00Z",
        "exportedBy": "sre-team",
        "sourceSystems": ["jira-t186"],
        "services": [service],
        "notes": f"contact {EMAIL}",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("incidents.jsonl", json.dumps(record) + '\n{"broken": "' + PAYLOAD)
    return buf.getvalue()


async def test_import_logs_and_spans_carry_no_secrets(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, sinks: Sinks
) -> None:
    service_id = uuid.uuid4()
    service = f"t186-{service_id.hex[:8]}"
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'T186', 'chan', 30000, 40)",
            (service_id, service),
        )
    store = InMemorySessionStore(LIFETIMES)
    security = SecuritySettings(
        roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
        platform_operator_group="platform",
    )
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(security),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        imports=ImportEndpoint(app_engine),
    )
    app = create_app(resources, telemetry=sinks.telemetry())
    runner = build_import_runner(
        app_engine,
        SystemClock(),
        redactor=PipelineRedactor(HmacPseudonymiser(b"k" * 32)),
        embedder=_Embedder(),
        kill_switch=_Switch(),
        owner="t186-worker",
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
        ) as client:
            created = await store.create_session(
                Identity(subject="olga", display_name="Olga", groups=("ops", "platform")), None
            )
            client.cookies.set(PLAIN_COOKIES.session, created.session_id)
            client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
            queued = await client.post(
                "/api/v1/admin/imports",
                params={"dryRun": "false"},
                files={"bundle": ("bundle.zip", _bundle(service), "application/zip")},
                headers={CSRF_HEADER: created.csrf_token},
            )
            assert queued.status_code == 202, queued.text
            run_id = queued.json()["id"]
            status = ""
            for _ in range(10):
                await runner.run_once()
                done = await client.get(f"/api/v1/admin/imports/{run_id}")
                status = done.json()["status"]
                if status in {"COMPLETED", "FAILED"}:
                    break
            assert status == "COMPLETED"
    finally:
        FastAPIInstrumentor.uninstrument_app(app)
    sinks.assert_clean()


# --- grading -----------------------------------------------------------------------------------


async def test_grading_logs_and_spans_carry_no_secrets(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, sinks: Sinks
) -> None:
    investigation_id = grading.seed(postgres)
    async with grading.grading_api(app_engine) as api:
        await api.login("alice", "team-a")
        response = await api.grade(
            investigation_id,
            verdict="WRONG",
            actualRootCause=PAYLOAD,
            postmortemText=f"rotated {AWS_KEY}; contact {EMAIL}",
        )
        assert response.status_code == 201, response.text
        rejected = await api.grade(investigation_id, verdict="WRONG", actualRootCause=None)
        assert rejected.status_code in {400, 422}
    sinks.assert_clean(grading.CANARY)
