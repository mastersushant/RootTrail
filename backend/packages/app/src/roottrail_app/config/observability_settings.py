"""`roottrail.observability.*`: OpenTelemetry export, the worker's internal HTTP listener (R10)."""

from datetime import timedelta

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field


class ObservabilitySettings(BaseModel):
    """OTLP traces to the OTel Collector; metrics are scraped through the Prometheus exporter."""

    model_config = ConfigDict(frozen=True)

    otlp_endpoint: AnyHttpUrl | None = None
    """OTLP/HTTP endpoint of the OTel Collector; no traces are exported when unset."""

    trace_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    worker_http_host: str = "127.0.0.1"
    worker_http_port: int = Field(default=9464, ge=1, le=65535)
    """Port of the worker's internal listener (`/health/*`, `/metrics`), plan T056."""
    api_metrics_host: str = "127.0.0.1"
    api_metrics_port: int | None = Field(default=None, ge=1, le=65535)
    """`api-metrics-port` (security review M1): when set, `roottrail-api` serves `/metrics` only
    on this separate listener, so the NetworkPolicy can give Prometheus the metrics port and not
    the API port. Unset: `/metrics` on the API port (local runs)."""

    scheduler_liveness: timedelta = Field(default=timedelta(seconds=30), gt=timedelta(0))
    """Worker liveness fails when the scheduler loop has not ticked for this long."""
