"""The worker's small internal HTTP listener: `/health/live`, `/health/ready`, `/metrics` (T051).

Port 9464 by default (`roottrail.observability.worker-http-port`); exposed only through the
headless metrics Service `roottrail-worker-metrics` for scraping and the kubelet probes (T056). It
serves nothing else: the worker has no API.
"""

import asyncio
import contextlib
from collections.abc import Generator

import uvicorn
from fastapi import FastAPI
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from roottrail_app.config.observability_settings import ObservabilitySettings
from roottrail_app.observability.health import HealthRegistry, health_router


class _EmbeddedServer(uvicorn.Server):
    """Uvicorn inside the worker's event loop: the worker, not uvicorn, owns SIGINT/SIGTERM."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


def metrics_route(app: FastAPI, registry: CollectorRegistry) -> None:
    """Add `GET /metrics` (Prometheus text format) to `app`, outside the OpenAPI document."""

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


def create_worker_http_app(health: HealthRegistry, registry: CollectorRegistry) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.include_router(health_router(health))
    metrics_route(app, registry)
    return app


class MetricsListener:
    """`roottrail-api`'s separate `/metrics` listener (`roottrail.observability.api-metrics-port`,
    security review M1): Prometheus gets this port only, never the API port."""

    def __init__(self, host: str, port: int, registry: CollectorRegistry) -> None:
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        metrics_route(app, registry)
        self.server = _EmbeddedServer(
            uvicorn.Config(
                app, host=host, port=port, log_level="warning", access_log=False, lifespan="off"
            )
        )
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.server.serve(), name="api-metrics-http")

    async def stop(self) -> None:
        if self._task is None:
            return
        self.server.should_exit = True
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None


async def serve_worker_http(
    settings: ObservabilitySettings,
    health: HealthRegistry,
    registry: CollectorRegistry,
    stop: asyncio.Event,
) -> None:
    """Serve the listener until `stop` is set."""
    server = _EmbeddedServer(
        uvicorn.Config(
            create_worker_http_app(health, registry),
            host=settings.worker_http_host,
            port=settings.worker_http_port,
            log_level="warning",
            access_log=False,
            lifespan="off",
        )
    )
    serving = asyncio.create_task(server.serve(), name="worker-http")
    await stop.wait()
    server.should_exit = True
    with contextlib.suppress(asyncio.CancelledError):
        await serving
