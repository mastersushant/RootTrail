"""OpenTelemetry for `roottrail-api` and `roottrail-worker` (research R10, T051).

Traces go over OTLP/HTTP to the OTel Collector; metrics are exposed to Prometheus through the
Prometheus exporter (`/metrics`). FastAPI, SQLAlchemy and httpx are instrumented.

Telemetry carries IDs, timings and token counts only, never content: every exported span passes
`ContentFreeSpanExporter`, which keeps only allow-listed attribute keys (HTTP method, route
template and status, DB system/operation, RootTrail ids, counts and token usage), drops exception
messages and stack traces, status descriptions and link attributes. URLs, query strings (which
carry OIDC codes and states), SQL text, headers, prompts and results never leave the process.
HTTP server metrics keep only method, route and status labels.
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.view import View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Link, Status
from opentelemetry.util.types import Attributes
from prometheus_client import CollectorRegistry

from roottrail_app.config.observability_settings import ObservabilitySettings

ALLOWED_SPAN_ATTRIBUTES: Final = frozenset(
    {
        # HTTP (old and stable semantic conventions): method, route template, status only.
        "http.method",
        "http.request.method",
        "http.route",
        "http.status_code",
        "http.response.status_code",
        "http.scheme",
        "url.scheme",
        "network.protocol.version",
        "error.type",
        # Database: system and operation, never statements or parameters.
        "db.system",
        "db.system.name",
        "db.operation",
        "db.operation.name",
        # Model calls: model names and token counts (GenAI conventions).
        "gen_ai.operation.name",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        # RootTrail: ids, enums, counts and durations.
        "roottrail.investigation.id",
        "roottrail.service.id",
        "roottrail.worker_call.id",
        "roottrail.worker_call.kind",
        "roottrail.worker_call.status",
        "roottrail.trace_step.seq",
        "roottrail.phase",
        "roottrail.connector.type",
        "roottrail.capability",
        "roottrail.tool",
        "roottrail.tokens.in",
        "roottrail.tokens.out",
        "roottrail.tool_calls",
        "roottrail.records",
        "roottrail.error_code",
    }
)
ALLOWED_EVENT_ATTRIBUTES: Final = frozenset({"exception.type"})
HTTP_METRIC_LABELS: Final = frozenset(
    {
        "http.method",
        "http.request.method",
        "http.route",
        "http.status_code",
        "http.response.status_code",
    }
)


def _filter(attributes: Attributes, allowed: frozenset[str]) -> dict[str, object]:
    if not attributes:
        return {}
    return {key: value for key, value in attributes.items() if key in allowed}


def content_free(span: ReadableSpan) -> ReadableSpan:
    """A copy of `span` with only allow-listed, content-free attributes."""
    events = [
        Event(
            name=event.name,
            attributes=_filter(event.attributes, ALLOWED_EVENT_ATTRIBUTES),  # pyright: ignore[reportArgumentType] - values come from valid attributes
            timestamp=event.timestamp,
        )
        for event in span.events
    ]
    links = [Link(link.context) for link in span.links]
    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=_filter(span.attributes, ALLOWED_SPAN_ATTRIBUTES),  # pyright: ignore[reportArgumentType] - values come from valid attributes
        events=events,
        links=links,
        kind=span.kind,
        status=Status(span.status.status_code),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class ContentFreeSpanExporter(SpanExporter):
    """Wraps an exporter and strips everything but allow-listed attributes from each span."""

    def __init__(self, delegate: SpanExporter) -> None:
        self._delegate = delegate

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._delegate.export([content_free(span) for span in spans])

    def shutdown(self) -> None:
        self._delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self._delegate.force_flush(timeout_millis)


@dataclass(slots=True)
class Telemetry:
    """Per-process providers; passed explicitly to the instrumentations."""

    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    registry: CollectorRegistry
    _shut_down: bool = field(default=False)

    def shutdown(self) -> None:
        if not self._shut_down:
            self._shut_down = True
            self.tracer_provider.shutdown()
            self.meter_provider.shutdown()


def configure_telemetry(
    service_name: str,
    settings: ObservabilitySettings,
    *,
    span_exporter: SpanExporter | None = None,
) -> Telemetry:
    """Build the providers (no global side effects; see `install_global_telemetry`).

    `span_exporter` overrides the OTLP exporter (tests); it is wrapped in the content filter too.
    """
    # Stable HTTP semantic conventions: route templates instead of raw targets.
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")
    resource = Resource.create({"service.name": service_name, "service.namespace": "roottrail"})
    tracer_provider = TracerProvider(
        resource=resource,
        sampler=ParentBased(TraceIdRatioBased(settings.trace_sample_ratio)),
    )
    exporter = span_exporter
    if exporter is None and settings.otlp_endpoint is not None:
        endpoint = str(settings.otlp_endpoint).rstrip("/") + "/v1/traces"
        exporter = OTLPSpanExporter(endpoint=endpoint)
    if exporter is not None:
        tracer_provider.add_span_processor(BatchSpanProcessor(ContentFreeSpanExporter(exporter)))
    registry = CollectorRegistry(auto_describe=True)
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[PrometheusMetricReader(registry=registry)],
        views=[
            View(instrument_name="http.server.*", attribute_keys=set(HTTP_METRIC_LABELS)),
            View(instrument_name="http.client.*", attribute_keys=set(HTTP_METRIC_LABELS)),
        ],
    )
    return Telemetry(
        tracer_provider=tracer_provider, meter_provider=meter_provider, registry=registry
    )


def install_global_telemetry(telemetry: Telemetry) -> None:
    """Process-wide registration (once, at process start): global providers and httpx clients."""
    trace.set_tracer_provider(telemetry.tracer_provider)
    metrics.set_meter_provider(telemetry.meter_provider)
    HTTPXClientInstrumentor().instrument(
        tracer_provider=telemetry.tracer_provider, meter_provider=telemetry.meter_provider
    )
