"""``SilencesReader``: read-only reader of alert-source silences (FR-036, research R20).

Implements the ``roottrail_domain.ports`` protocol ``SilenceSource`` for the configured alert
sources (``roottrail.ack-tracking.sources.<name>``):

* Alertmanager: ``GET /api/v2/silences``;
* Grafana's built-in Alertmanager: ``GET /api/alertmanager/grafana/api/v2/silences``.

Nothing else reaches the wire: the httpx transport of each endpoint is injected by
``roottrail_app.wiring`` and is the ``ReadOnlyTransport(ReadOnlyGuard(..., ALERTSOURCE_RULES))``
of ``roottrail_safety.policy`` (C7, redirects refused), so this module never imports
``roottrail_safety``. The wiring also audits every read as ``EXTERNAL_CALL`` (and a refusal as
``EXTERNAL_CALL_BLOCKED``) and the ack tracker redacts what it stores.

The v2 API has no paging parameters and returns the full list (C5 N/A); the reader keeps at most
``max_results`` silences (active first, then the most recently started), flagged ``truncated``
(C8). There is no per-service scope (C6 N/A). Errors are the SPI's closed set without bodies or
credentials (C3, C9); the deadline and task cancellation surface as ``SourceTimeout`` and
``CancelledError`` (C4).
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, cast
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from roottrail_connectors.spi import (
    ConnectorError,
    QueryInvalid,
    SourceRejected,
    SourceTimeout,
    SourceUnavailable,
)
from roottrail_domain.model import AlertSourceType, Silence, SilenceMatcher, SilenceSnapshot

__all__ = [
    "DEFAULT_MAX_SILENCES",
    "DEFAULT_TIMEOUT",
    "SILENCES_PATHS",
    "SilenceEndpoint",
    "SilenceRead",
    "SilencesReader",
]

DEFAULT_MAX_SILENCES: Final = 1000
"""C8: silences kept per read."""
DEFAULT_TIMEOUT: Final = timedelta(seconds=10)
SILENCES_PATHS: Final[Mapping[AlertSourceType, str]] = {
    AlertSourceType.ALERTMANAGER: "/api/v2/silences",
    AlertSourceType.GRAFANA: "/api/alertmanager/grafana/api/v2/silences",
}
_CREATED_BY_MAX: Final = 256
_ID_MAX: Final = 128
_MAX_MATCHERS: Final = 64
_MATCHER_FIELD_MAX: Final = 1024
_JSON = dict[str, object]


class SilenceRead(SilenceSnapshot):
    """A ``SilenceSnapshot`` with the exact request as executed (C1)."""

    executed_request: str


@dataclass(frozen=True, slots=True)
class SilenceEndpoint:
    """One configured alert source: its base URL, API flavour, guarded transport and headers."""

    base_url: str
    api: AlertSourceType
    transport: httpx.AsyncBaseTransport
    headers: Mapping[str, str] = field(default_factory=lambda: dict[str, str]())

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            msg = "a silences endpoint needs an http(s) base URL"
            raise ValueError(msg)

    def __repr__(self) -> str:  # never shows headers (credentials)
        return f"SilenceEndpoint({self.base_url!r}, {self.api.value})"


class SilencesReader:
    """``SilenceSource`` over the configured alert sources."""

    def __init__(
        self,
        endpoints: Mapping[str, SilenceEndpoint],
        *,
        timeout: timedelta = DEFAULT_TIMEOUT,
        max_results: int = DEFAULT_MAX_SILENCES,
    ) -> None:
        if max_results < 1:
            msg = "max_results must be at least 1"
            raise ValueError(msg)
        self._endpoints = dict(endpoints)
        self._timeout = timeout
        self._max_results = max_results
        self._clients = {
            name: httpx.AsyncClient(
                base_url=endpoint.base_url.rstrip("/"),
                transport=endpoint.transport,
                headers={"Accept": "application/json", **endpoint.headers},
                follow_redirects=False,
                timeout=httpx.Timeout(timeout.total_seconds()),
            )
            for name, endpoint in self._endpoints.items()
        }

    def __repr__(self) -> str:
        return f"SilencesReader({sorted(self._endpoints)!r})"

    @property
    def source_instances(self) -> tuple[str, ...]:
        return tuple(sorted(self._endpoints))

    def operation(self, source_instance: str) -> str:
        """``GET <path>`` of ``source_instance`` (audit records), or ``""`` if unknown."""
        endpoint = self._endpoints.get(source_instance)
        return f"GET {SILENCES_PATHS[endpoint.api]}" if endpoint is not None else ""

    async def aclose(self) -> None:
        for client in self._clients.values():
            await client.aclose()

    async def silences(self, source_instance: str) -> SilenceRead:
        endpoint = self._endpoints.get(source_instance)
        if endpoint is None:
            raise QueryInvalid("alertsource: unknown alert source")
        path = SILENCES_PATHS[endpoint.api]
        executed = f"GET {endpoint.base_url.rstrip('/')}{path}"
        try:
            async with asyncio.timeout(self._timeout.total_seconds()):
                body = await self._send(source_instance, "GET", path)
        except TimeoutError:
            raise SourceTimeout("alertsource: request exceeded the deadline") from None
        if not isinstance(body, list):
            raise SourceUnavailable("alertsource: malformed response")
        parsed = [
            s
            for s in (_silence(item, source_instance) for item in cast("list[object]", body))
            if s is not None
        ]
        parsed.sort(key=lambda s: (s.state != "active", -s.starts_at.timestamp(), s.id))
        kept = parsed[: self._max_results]
        return SilenceRead(
            silences=tuple(kept),
            truncated=len(parsed) > len(kept),
            executed_request=executed,
        )

    async def _raw_request(self, source_instance: str, method: str, path: str) -> None:
        """Test hook for the C7 contract case: sends ``method path`` through the guarded
        transport exactly as a read would."""
        await self._send(source_instance, method, path)

    async def _send(self, source_instance: str, method: str, path: str) -> object:
        """One guarded request; every failure is a secret-free ``ConnectorError`` (C3, C9).
        ``asyncio.CancelledError`` propagates unchanged (httpx closes the response)."""
        client = self._clients.get(source_instance)
        if client is None:
            raise QueryInvalid("alertsource: unknown alert source")
        error: ConnectorError
        try:
            response = await client.request(method, path)
        except ConnectorError:
            raise  # ReadOnlyViolation from the guarded transport
        except httpx.TimeoutException:
            error = SourceTimeout("alertsource: request timed out")
        except httpx.HTTPError as exc:
            error = SourceUnavailable(f"alertsource: source unreachable ({type(exc).__name__})")
        else:
            return _decode(response)
        raise error  # outside the handler: no exception chain to the httpx error (C9)


def _decode(response: httpx.Response) -> object:
    status = response.status_code
    if status in (401, 403, 407):
        raise SourceRejected(f"alertsource: request rejected (HTTP {status})")
    if 300 <= status < 400:
        raise SourceRejected(f"alertsource: unexpected redirect (HTTP {status})")
    if status >= 500 or status in (408, 429):
        raise SourceUnavailable(f"alertsource: source error (HTTP {status})")
    if status >= 400:
        raise QueryInvalid(f"alertsource: request rejected (HTTP {status})")
    try:
        return cast("object", response.json())
    except ValueError:
        pass
    raise SourceUnavailable("alertsource: malformed response")


def _text(value: object, limit: int) -> str | None:
    return value if isinstance(value, str) and len(value) <= limit else None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _matcher(raw: object) -> SilenceMatcher | None:
    if not isinstance(raw, dict):
        return None
    entry = cast("_JSON", raw)
    name = _text(entry.get("name"), _MATCHER_FIELD_MAX)
    value = _text(entry.get("value"), _MATCHER_FIELD_MAX)
    is_regex = entry.get("isRegex", False)
    is_equal = entry.get("isEqual", True)  # absent before Alertmanager 0.22: equality
    if not name or value is None or not isinstance(is_regex, bool):
        return None
    if not isinstance(is_equal, bool):
        return None
    return SilenceMatcher(name=name, value=value, is_regex=is_regex, is_equal=is_equal)


def _silence(raw: object, source_instance: str) -> Silence | None:
    """One ``GettableSilence``; a malformed entry is skipped (never trusted partially)."""
    if not isinstance(raw, dict):
        return None
    entry = cast("_JSON", raw)
    silence_id = _text(entry.get("id"), _ID_MAX)
    starts_at = _time(entry.get("startsAt"))
    ends_at = _time(entry.get("endsAt"))
    status = entry.get("status")
    state = cast("_JSON", status).get("state") if isinstance(status, dict) else None
    raw_matchers = entry.get("matchers")
    if (
        not silence_id
        or starts_at is None
        or ends_at is None
        or not isinstance(state, str)
        or not isinstance(raw_matchers, list)
    ):
        return None
    items = cast("list[object]", raw_matchers)
    matchers = [_matcher(m) for m in items[:_MAX_MATCHERS]]
    if len(items) > _MAX_MATCHERS or any(m is None for m in matchers):
        return None  # a silence must not be evaluated with some of its matchers dropped
    created_by = entry.get("createdBy")
    try:
        return Silence(
            id=silence_id,
            source_instance=source_instance,
            matchers=tuple(m for m in matchers if m is not None),
            starts_at=starts_at,
            ends_at=ends_at,
            created_by=created_by[:_CREATED_BY_MAX] if isinstance(created_by, str) else "",
            state=state[:32],
        )
    except ValidationError:
        return None
