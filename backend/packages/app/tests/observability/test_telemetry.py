"""T051: telemetry carries IDs, timings and counts only; health endpoints; worker listener."""

import asyncio
import socket
from collections.abc import Sequence
from datetime import timedelta

import httpx
import pytest
from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode

from roottrail_app.api_main import create_app
from roottrail_app.config import Settings
from roottrail_app.config.observability_settings import ObservabilitySettings
from roottrail_app.observability.health import CheckKind, HealthRegistry, health_router
from roottrail_app.observability.telemetry import configure_telemetry
from roottrail_app.observability.worker_http import MetricsListener, create_worker_http_app
from roottrail_app.worker.scheduler import SchedulerHeartbeat

SECRET = "the-authorization-code-value"  # noqa: S105 - canary, not a credential


class Capture(SpanExporter):
    def __init__(self) -> None:
        self.spans: list[ReadableSpan] = []

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS


def test_exported_spans_keep_only_allow_listed_attributes() -> None:
    capture = Capture()
    telemetry = configure_telemetry("t", ObservabilitySettings(), span_exporter=capture)
    tracer = telemetry.tracer_provider.get_tracer("test")
    with tracer.start_as_current_span("call") as span:
        span.set_attribute("http.route", "/auth/callback")
        span.set_attribute("url.full", f"https://x/auth/callback?code={SECRET}")
        span.set_attribute("db.statement", f"SELECT '{SECRET}'")
        span.set_attribute("roottrail.investigation.id", "inv-1")
        span.set_attribute("gen_ai.usage.input_tokens", 12)
        span.add_event("exception", {"exception.type": "ValueError", "exception.message": SECRET})
        span.set_status(Status(StatusCode.ERROR, SECRET))
    telemetry.shutdown()
    (exported,) = capture.spans
    assert dict(exported.attributes or {}) == {
        "http.route": "/auth/callback",
        "roottrail.investigation.id": "inv-1",
        "gen_ai.usage.input_tokens": 12,
    }
    assert [dict(e.attributes or {}) for e in exported.events] == [{"exception.type": "ValueError"}]
    assert exported.status.status_code is StatusCode.ERROR
    assert not exported.status.description
    assert SECRET not in repr(exported.to_json())


async def test_instrumented_api_exports_no_query_string() -> None:
    capture = Capture()
    telemetry = configure_telemetry("t", ObservabilitySettings(), span_exporter=capture)
    app = create_app(telemetry=telemetry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://t"
        ) as client:
            await client.get("/auth/callback", params={"code": SECRET, "state": SECRET})
            metrics = await client.get("/metrics")
        telemetry.tracer_provider.force_flush()
    finally:
        FastAPIInstrumentor.uninstrument_app(app)
        telemetry.shutdown()
    assert capture.spans
    assert all(SECRET not in span.to_json() for span in capture.spans)
    assert metrics.status_code == 200
    assert SECRET not in metrics.text


async def test_health_readiness_conditions_and_details() -> None:
    registry = HealthRegistry(timeout=timedelta(milliseconds=200))
    state = {"db": True}

    async def db() -> bool:
        return state["db"]

    async def mattermost() -> bool:
        return False

    async def hangs() -> bool:
        await asyncio.sleep(10)
        return True

    registry.add("db", CheckKind.READINESS, db)
    registry.add("mattermost", CheckKind.DETAIL, mattermost)
    registry.add("loop", CheckKind.LIVENESS, hangs)
    app = FastAPI()
    app.include_router(health_router(registry))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://t"
    ) as client:
        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "UP",
            "checks": {"db": "UP"},
            "details": {"mattermost": "DOWN"},
        }
        state["db"] = False
        assert (await client.get("/health/ready")).status_code == 503
        live = await client.get("/health/live")
        assert live.status_code == 503  # a hanging check times out as DOWN
        assert live.json()["checks"] == {"loop": "DOWN"}


async def test_worker_listener_liveness_follows_the_scheduler_heartbeat() -> None:
    now = [100.0]
    heartbeat = SchedulerHeartbeat(clock=lambda: now[0])
    registry = HealthRegistry()

    async def ticked() -> bool:
        return heartbeat.ticked_within(timedelta(seconds=30))

    registry.add("scheduler", CheckKind.LIVENESS, ticked)
    telemetry = configure_telemetry("w", ObservabilitySettings())
    app = create_worker_http_app(registry, telemetry.registry)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://w"
    ) as client:
        assert (await client.get("/health/live")).status_code == 503  # never ticked
        heartbeat.tick()
        assert (await client.get("/health/live")).status_code == 200
        now[0] += 31
        assert (await client.get("/health/live")).status_code == 503
        metrics = await client.get("/metrics")
        assert metrics.status_code == 200
        assert metrics.headers["content-type"].startswith("text/plain")
        assert (await client.get("/openapi.json")).status_code == 404
    telemetry.shutdown()


def test_health_routes_are_not_in_the_openapi_document() -> None:
    paths = create_app().openapi()["paths"]
    assert not [p for p in paths if p.startswith(("/health", "/metrics"))]


async def test_api_metrics_port_moves_metrics_off_the_api_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Security review M1: with `api-metrics-port` the API port serves no `/metrics`; the
    separate listener does (the NetworkPolicy gives Prometheus only that port)."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = int(probe.getsockname()[1])
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    settings = Settings(  # pyright: ignore[reportCallIssue] - the profile comes from the environment
        observability=ObservabilitySettings(api_metrics_port=port)
    )
    telemetry = configure_telemetry("t", settings.observability)
    app = create_app(settings=settings, telemetry=telemetry)
    listener = MetricsListener("127.0.0.1", port, telemetry.registry)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://t"
        ) as client:
            assert (await client.get("/metrics")).status_code == 404
        listener.start()
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            for _ in range(50):
                if listener.server.started:
                    break
                await asyncio.sleep(0.05)
            scraped = await client.get("/metrics")
            assert scraped.status_code == 200
            assert (await client.get("/api/v1/me")).status_code == 404
    finally:
        await listener.stop()
        FastAPIInstrumentor.uninstrument_app(app)
        telemetry.shutdown()
