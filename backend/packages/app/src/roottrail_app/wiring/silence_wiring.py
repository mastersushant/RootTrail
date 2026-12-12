"""Silences polling wiring in `roottrail-worker` (T142, T143; FR-036, research R20, R21).

Builds, from `roottrail.ack-tracking` (and the alert-source types of `roottrail.alert-sources`):

- one `SilenceEndpoint` per source: `ReadOnlyTransport(ReadOnlyGuard("alertsource",
  ALERTSOURCE_RULES))` pinned to the host (and base path) of `base-url`, so only the two
  allow-listed `GET` paths ever reach the wire and redirects are refused (C7); credentials from
  the source's Secret files (`token` → Bearer, `username` + `password` → Basic);
- the `SilencesReader`, wrapped in `AuditedSilenceSource`: every read that reached the source is an
  `EXTERNAL_CALL` audit event (`READ`; connector `alertsource`, operation `GET <path>`, data source
  = the alert source name), and a guard refusal is an `EXTERNAL_CALL_BLOCKED` event. This is the
  `TracingConnector` role for a reader that is not an investigation `Connector` (no trace steps:
  the poll belongs to no investigation). Redaction of what is stored happens in `AckTracker`;
- the `AckTracker` over `SqlAckTrackerStore`, ticked every `roottrail.ack-tracking.interval`.

Without configured sources nothing is built and nothing is polled.
"""

import base64
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from roottrail_app.config import Settings
from roottrail_app.wiring.connector_wiring import ConnectorWiringError, SecretFiles
from roottrail_connectors.alertsource import SilenceEndpoint, SilenceRead, SilencesReader
from roottrail_connectors.spi import ConnectorError, ReadOnlyViolation
from roottrail_domain.clock import Clock, SystemClock
from roottrail_investigation.ack.ack_tracker import AckTracker, SqlAckTrackerStore
from roottrail_safety.policy import ALERTSOURCE_RULES, ReadOnlyGuard, ReadOnlyTransport
from roottrail_safety.redaction import Redactor
from roottrail_safety.trace import (
    AuditEvents,
    AuditEventStore,
    ExternalCallAudit,
    SessionTraceWriter,
    TraceStepStore,
    TraceWriter,
)

__all__ = [
    "AckTrackerRuntime",
    "AuditedSilenceSource",
    "build_ack_tracker",
    "build_silences_reader",
]

_CONNECTOR = "alertsource"


class AuditedSilenceSource:
    """`SilenceSource` decorator: `EXTERNAL_CALL` / `EXTERNAL_CALL_BLOCKED` audit per read."""

    def __init__(self, inner: SilencesReader, writer: TraceWriter) -> None:
        self._inner = inner
        self._writer = writer

    async def silences(self, source_instance: str) -> SilenceRead:
        known = source_instance in self._inner.source_instances
        call = ExternalCallAudit(
            connector=_CONNECTOR,
            operation=self._inner.operation(source_instance) or "GET (unknown source)",
            data_source=source_instance[:200],
        )
        try:
            snapshot = await self._inner.silences(source_instance)
        except ReadOnlyViolation as exc:
            blocked = call.model_copy(update={"blocked_reason": exc.message[:200]})
            await self._writer.audit(AuditEvents.external_call_blocked(blocked))
            raise
        except ConnectorError:
            if known:  # reached (or tried to reach) the source
                await self._writer.audit(AuditEvents.external_call(call))
            raise
        await self._writer.audit(AuditEvents.external_call(call))
        return snapshot


@dataclass(slots=True)
class AckTrackerRuntime:
    tracker: AckTracker
    reader: SilencesReader

    async def tick(self) -> None:
        await self.tracker.tick()

    async def aclose(self) -> None:
        await self.reader.aclose()


def _headers(secrets: SecretFiles) -> dict[str, str]:
    token = secrets.get("token")
    if token is not None and token.get_secret_value():
        return {"Authorization": f"Bearer {token.get_secret_value()}"}
    username = secrets.get("username")
    if username is not None and username.get_secret_value():
        password = secrets.require("password").get_secret_value()
        raw = f"{username.get_secret_value()}:{password}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    return {}


def _transport(base_url: str, inner: httpx.AsyncBaseTransport | None) -> ReadOnlyTransport:
    parts = urlsplit(base_url)
    guard = ReadOnlyGuard(
        _CONNECTOR,
        ALERTSOURCE_RULES,
        base_path=parts.path,
        allowed_hosts=[parts.hostname or ""],
    )
    return ReadOnlyTransport(guard, inner)


def build_silences_reader(
    settings: Settings, *, inner_transport: httpx.AsyncBaseTransport | None = None
) -> SilencesReader | None:
    """The reader of every `roottrail.ack-tracking.sources` entry, or `None` without any."""
    ack = settings.ack_tracking
    if not ack.sources:
        return None
    endpoints: dict[str, SilenceEndpoint] = {}
    for name, source in sorted(ack.sources.items()):
        api = source.type
        if api is None:
            alert_source = settings.alert_sources.get(name)
            if alert_source is None:
                msg = (
                    f"ack-tracking source {name!r}: set its type or configure"
                    f" roottrail.alert-sources.{name}"
                )
                raise ConnectorWiringError(msg)
            api = alert_source.type
        endpoints[name] = SilenceEndpoint(
            base_url=source.base_url,
            api=api,
            transport=_transport(source.base_url, inner_transport),
            headers=_headers(SecretFiles(source.secrets_path(name))),
        )
    return SilencesReader(endpoints, timeout=ack.timeout, max_results=ack.max_silences)


def build_ack_tracker(
    settings: Settings,
    engine: AsyncEngine,
    redactor: Redactor,
    *,
    clock: Clock | None = None,
    writer: TraceWriter | None = None,
    inner_transport: httpx.AsyncBaseTransport | None = None,
) -> AckTrackerRuntime | None:
    """The silences poll, or `None` when no silence source is configured."""
    reader = build_silences_reader(settings, inner_transport=inner_transport)
    if reader is None:
        return None
    if writer is None:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        writer = SessionTraceWriter(sessions, TraceStepStore(redactor), AuditEventStore(redactor))
    tracker = AckTracker(
        AuditedSilenceSource(reader, writer),
        SqlAckTrackerStore(engine),
        redactor,
        clock or SystemClock(),
        reader.source_instances,
        window=settings.ack_tracking.window,
    )
    return AckTrackerRuntime(tracker=tracker, reader=reader)
