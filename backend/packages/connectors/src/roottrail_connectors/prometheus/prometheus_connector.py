"""``PrometheusConnector``: read-only Prometheus HTTP API v1 client (connector-spi.md, R15).

* ``METRICS_RANGE_QUERY`` -> ``GET /api/v1/query_range`` with an auto-sized step (at most
  ``max_points`` points per series, rounded up to a "nice" step);
* ``METRICS_INSTANT_QUERY`` -> ``GET /api/v1/query`` evaluated at ``range.end``;
* ``health_check`` -> ``GET /api/v1/series?match[]=up&limit=1`` over the last five minutes.

The httpx transport is injected by ``roottrail_app.wiring``: it is the ``ReadOnlyTransport`` of
``roottrail_safety.policy`` (C7), so this module never imports ``roottrail_safety``. Credentials
arrive as request headers (e.g. ``Authorization``) and are never logged or put into errors (C9).

Pagination (C5) is over the series of one result, sorted by their labels: the page token names the
offset and a digest of the request, so a token never applies to another query. Each series is
capped at ``record_byte_cap`` bytes (C8) by evenly thinning its points (the last point is kept),
then by clipping label values; capped series are flagged ``truncated``.

``source_link`` comes from the connection's ``link_template`` (typically Grafana Explore) with the
placeholders ``{expr}`` (URL-encoded PromQL), ``{expr_json}`` (URL-encoded JSON string literal),
``{start}``/``{end}`` (URL-encoded RFC 3339), ``{start_ms}``/``{end_ms}`` (epoch ms) and
``{step_s}``; without a template it links to the Prometheus expression browser.
"""

import asyncio
import base64
import binascii
import hashlib
import json
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Final, cast
from urllib.parse import quote

import httpx
from pydantic import AnyUrl

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    MetricsInstantQuery,
    MetricsRangeQuery,
    QueryInvalid,
    ResultStatus,
    SamplePoint,
    Series,
    SourceRejected,
    SourceTimeout,
    SourceUnavailable,
    TimeRange,
    check_query_scope,
)

__all__ = [
    "DEFAULT_MAX_POINTS",
    "DEFAULT_RECORD_BYTE_CAP",
    "PrometheusConnector",
    "auto_step",
]

DEFAULT_MAX_POINTS: Final = 500
"""Upper bound on points per series in a range query (step auto-sizing)."""
DEFAULT_RECORD_BYTE_CAP: Final = 16 * 1024
"""Per-series cap on the serialised record size in bytes (C8)."""

_NICE_STEPS_S: Final = (
    1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400,
)  # fmt: skip
_TOKEN_PREFIX: Final = "prom1."  # noqa: S105 - a page-token format tag, not a secret
_MAX_LABEL_VALUE: Final = 256
_JSON = dict[str, object]


def auto_step(time_range: TimeRange, requested: timedelta | None, max_points: int) -> timedelta:
    """The step for a range query: the requested step, raised to keep at most ``max_points``
    points per series, rounded up to a nice value (1s, 2s, 5s, 10s, 15s, 30s, 1m, ...)."""
    duration_s = max(time_range.duration.total_seconds(), 1.0)
    floor_s = duration_s / max(max_points - 1, 1)
    if requested is not None and requested.total_seconds() >= floor_s:
        return requested  # the caller's step already fits the cap: keep it exactly
    for nice in _NICE_STEPS_S:
        if nice >= floor_s:
            return timedelta(seconds=nice)
    return timedelta(seconds=math.ceil(floor_s / 86400) * 86400)


def _rfc3339(value: datetime) -> str:
    text = value.astimezone(UTC).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def _seconds(value: timedelta) -> str:
    return f"{value.total_seconds():g}"


def _epoch_ms(value: datetime) -> str:
    return str(int(value.timestamp() * 1000))


class PrometheusConnector:
    """One configured Prometheus connection (``ConnectionRef.connector_type == "prometheus"``)."""

    def __init__(
        self,
        *,
        base_url: str,
        transport: httpx.AsyncBaseTransport,
        headers: Mapping[str, str] | None = None,
        link_template: str | None = None,
        public_url: str | None = None,
        max_points: int = DEFAULT_MAX_POINTS,
        record_byte_cap: int = DEFAULT_RECORD_BYTE_CAP,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """``transport`` is the guarded transport (``ReadOnlyTransport``); ``headers`` carry the
        credentials; ``public_url`` is the browser-facing URL for default links (defaults to
        ``base_url``)."""
        if max_points < 2:
            msg = "max_points must be at least 2"
            raise ValueError(msg)
        self._base_url = base_url.rstrip("/")
        self._public_url = (public_url or base_url).rstrip("/")
        self._link_template = link_template
        self._max_points = max_points
        self._record_byte_cap = record_byte_cap
        self._clock = clock or (lambda: datetime.now(UTC))
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            transport=transport,
            headers=dict(headers or {}),
            follow_redirects=False,
            timeout=httpx.Timeout(30.0),
        )

    def __repr__(self) -> str:  # never shows headers (credentials)
        return f"PrometheusConnector({self._base_url!r})"

    @property
    def type(self) -> str:
        return "prometheus"

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset({Capability.METRICS_RANGE_QUERY, Capability.METRICS_INSTANT_QUERY})

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- health --------------------------------------------------------------------------------

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        now = self._clock()
        params = {
            "match[]": "up",
            "start": _rfc3339(now - timedelta(minutes=5)),
            "end": _rfc3339(now),
            "limit": "1",
        }
        try:
            async with asyncio.timeout(10):
                body = await self._send("GET", "/api/v1/series", params, timedelta(seconds=10))
        except TimeoutError:
            return HealthStatus(healthy=False, detail=f"{ref.name}: timed out", checked_at=now)
        except ConnectorError as exc:
            detail = f"{ref.name}: {type(exc).__name__}: {exc.message}"[:300]
            return HealthStatus(healthy=False, detail=detail, checked_at=now)
        data = body.get("data")
        count = len(cast("list[object]", data)) if isinstance(data, list) else 0
        detail = f"{ref.name}: Prometheus API reachable ({count} 'up' series sampled)"
        return HealthStatus(healthy=True, detail=detail[:300], checked_at=now)

    # -- execute -------------------------------------------------------------------------------

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        if not isinstance(query, MetricsRangeQuery | MetricsInstantQuery):
            msg = f"capability {query.capability} not served by the prometheus connector"
            raise QueryInvalid(msg)
        check_query_scope(query, ctx, self._clock())
        timeout = ctx.timeout
        if isinstance(query, MetricsRangeQuery):
            step = auto_step(query.range, query.step, self._max_points)
            path = "/api/v1/query_range"
            params = {
                "query": query.promql,
                "start": _rfc3339(query.range.start),
                "end": _rfc3339(query.range.end),
                "step": _seconds(step),
                "timeout": _seconds(timeout),
            }
        else:
            step = None
            path = "/api/v1/query"
            params = {
                "query": query.promql,
                "time": _rfc3339(query.time),
                "timeout": _seconds(timeout),
            }
        digest = _digest(path, params)
        offset = _decode_page_token(ctx.page_token, digest)
        executed = f"GET {path}?" + "&".join(f"{k}={v}" for k, v in params.items())
        try:
            async with asyncio.timeout(timeout.total_seconds()):
                body = await self._send("GET", path, params, timeout)
        except TimeoutError:
            raise SourceTimeout("prometheus: request exceeded the deadline") from None
        series = _parse_result(body)
        series.sort(key=lambda s: json.dumps(s.labels, sort_keys=True))
        if offset > len(series):
            raise QueryInvalid("invalid page token")
        page = [self._cap(s) for s in series[offset : offset + ctx.max_results]]
        end = offset + len(page)
        next_token = _encode_page_token(end, digest) if end < len(series) else None
        if not page:
            status = ResultStatus.EMPTY
        elif next_token is not None:
            status = ResultStatus.PARTIAL
        else:
            status = ResultStatus.OK
        metadata: dict[str, str] = {
            "series_total": str(len(series)),
            "result_type": str(_data(body).get("resultType", "")),
        }
        if step is not None:
            metadata["step_s"] = _seconds(step)
        for key in ("warnings", "infos"):
            notes = body.get(key)
            if isinstance(notes, list) and notes:
                metadata[key] = json.dumps([str(n)[:300] for n in cast("list[object]", notes)][:10])
        return ConnectorResult(
            status=status,
            executed_query=executed,
            range=query.range,
            records=tuple(page),
            next_page_token=next_token,
            source_link=self._link(query.promql, query.range, step),
            metadata=metadata,
        )

    # -- wire ----------------------------------------------------------------------------------

    async def _send(
        self, method: str, path: str, params: Mapping[str, str], deadline: timedelta
    ) -> _JSON:
        """One guarded request; every failure becomes a secret-free ``ConnectorError`` (C3, C9).
        ``asyncio.CancelledError`` propagates unchanged (httpx closes the response)."""
        error: ConnectorError
        try:
            response = await self._client.request(
                method, path, params=params, timeout=deadline.total_seconds()
            )
        except ConnectorError:
            raise  # ReadOnlyViolation from the guarded transport
        except httpx.TimeoutException:
            error = SourceTimeout("prometheus: request timed out")
        except httpx.HTTPError as exc:
            error = SourceUnavailable(f"prometheus: source unreachable ({type(exc).__name__})")
        else:
            return _decode_response(response)
        raise error  # outside the handler: no exception chain to the httpx error (C9)

    async def _raw_request(self, method: str, path: str) -> None:
        """Test hook for the C7 contract case: sends ``method path`` through the guarded
        transport exactly as a query would."""
        await self._send(method, path, {}, timedelta(seconds=5))

    # -- caps and links ------------------------------------------------------------------------

    def _cap(self, series: Series) -> Series:
        if _size(series) <= self._record_byte_cap:
            return series
        capped = series.model_copy(update={"truncated": True})
        while _size(capped) > self._record_byte_cap and len(capped.points) > 1:
            points = capped.points
            thinned = points[::2] if (len(points) - 1) % 2 == 0 else (*points[::2], points[-1])
            capped = capped.model_copy(update={"points": tuple(thinned)})
        if _size(capped) > self._record_byte_cap:
            labels = {k: v[:_MAX_LABEL_VALUE] for k, v in capped.labels.items()}
            capped = capped.model_copy(update={"labels": labels})
        if _size(capped) > self._record_byte_cap:
            name = capped.labels.get("__name__")
            capped = capped.model_copy(update={"labels": {"__name__": name} if name else {}})
        if _size(capped) > self._record_byte_cap:
            raise QueryInvalid("prometheus: a series cannot be capped below the byte cap")
        return capped

    def _link(self, promql: str, time_range: TimeRange, step: timedelta | None) -> AnyUrl:
        if self._link_template:
            values = {
                "expr": quote(promql, safe=""),
                "expr_json": quote(json.dumps(promql), safe=""),
                "start": quote(_rfc3339(time_range.start), safe=""),
                "end": quote(_rfc3339(time_range.end), safe=""),
                "start_ms": _epoch_ms(time_range.start),
                "end_ms": _epoch_ms(time_range.end),
                "step_s": _seconds(step) if step is not None else "",
            }
            link = self._link_template
            for key, value in values.items():
                link = link.replace("{" + key + "}", value)
            return AnyUrl(link)
        range_s = max(int(time_range.duration.total_seconds()), 1)
        return AnyUrl(
            f"{self._public_url}/graph?g0.expr={quote(promql, safe='')}&g0.tab=0"
            f"&g0.range_input={range_s}s&g0.end_input={quote(_rfc3339(time_range.end), safe='')}"
        )


# -- response parsing ----------------------------------------------------------------------------


def _decode_response(response: httpx.Response) -> _JSON:
    status = response.status_code
    if status in (401, 403, 407):
        raise SourceRejected(f"prometheus: request rejected (HTTP {status})")
    if 300 <= status < 400:
        raise SourceRejected(f"prometheus: unexpected redirect (HTTP {status})")
    if status >= 500 or status in (408, 429):
        raise SourceUnavailable(f"prometheus: source error (HTTP {status})")
    try:
        parsed: object = response.json()
    except ValueError:
        parsed = None
    body = cast("_JSON", parsed) if isinstance(parsed, dict) else None
    if status >= 400:
        # Only Prometheus' error classification is surfaced, never the body text (C9).
        error_type = body.get("errorType") if body is not None else None
        kind = error_type if isinstance(error_type, str) and error_type.isidentifier() else "?"
        raise QueryInvalid(f"prometheus: query rejected (HTTP {status}, {kind[:40]})")
    if body is None:
        raise SourceUnavailable("prometheus: malformed response")
    if body.get("status") != "success":
        raise QueryInvalid("prometheus: query failed")
    return body


def _data(body: _JSON) -> _JSON:
    data = body.get("data")
    return cast("_JSON", data) if isinstance(data, dict) else {}


def _point(raw: object) -> SamplePoint | None:
    if not isinstance(raw, list):
        return None
    pair = cast("list[object]", raw)
    if len(pair) != 2:
        return None
    ts, value = pair
    if not isinstance(ts, int | float) or not isinstance(value, str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number):
        # "NaN"/"+Inf"/"-Inf" (e.g. histogram_quantile over an idle window): Prometheus graphs
        # them as gaps; dropped, since evidence is hashed and stored as strict JSON.
        return None
    try:
        return SamplePoint(timestamp=datetime.fromtimestamp(float(ts), UTC), value=number)
    except ValueError:
        return None


def _labels(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in cast("dict[object, object]", raw).items()}


def _parse_result(body: _JSON) -> list[Series]:
    data = _data(body)
    result_type = data.get("resultType")
    result: object = data.get("result")
    try:
        match result_type:
            case "matrix":
                items = cast("Sequence[object]", result) if isinstance(result, list) else ()
                out: list[Series] = []
                for item in items:
                    entry = cast("_JSON", item) if isinstance(item, dict) else {}
                    raw_values = entry.get("values")
                    values = (
                        cast("list[object]", raw_values) if isinstance(raw_values, list) else []
                    )
                    points = tuple(p for p in (_point(v) for v in values) if p is not None)
                    out.append(Series(labels=_labels(entry.get("metric")), points=points))
                return out
            case "vector":
                items = cast("Sequence[object]", result) if isinstance(result, list) else ()
                out = []
                for item in items:
                    entry = cast("_JSON", item) if isinstance(item, dict) else {}
                    point = _point(entry.get("value"))
                    points = (point,) if point is not None else ()
                    out.append(Series(labels=_labels(entry.get("metric")), points=points))
                return out
            case "scalar":
                point = _point(result)
                return [Series(labels={}, points=(point,))] if point is not None else []
            case "string":
                raise QueryInvalid("prometheus: string results are not supported")
            case _:
                raise SourceUnavailable("prometheus: malformed response")
    except ConnectorError:
        raise
    except ValueError:
        pass  # raised below, outside the handler: no chain to the offending value (C9)
    raise SourceUnavailable("prometheus: malformed response")


# -- pagination ----------------------------------------------------------------------------------


def _digest(path: str, params: Mapping[str, str]) -> str:
    stable = {k: v for k, v in params.items() if k != "timeout"}
    raw = json.dumps([path, stable], sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _encode_page_token(offset: int, digest: str) -> str:
    raw = json.dumps({"o": offset, "h": digest}, separators=(",", ":")).encode()
    return _TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_page_token(token: str | None, digest: str) -> int:
    if token is None:
        return 0
    if not token.startswith(_TOKEN_PREFIX):
        raise QueryInvalid("invalid page token")
    encoded = token.removeprefix(_TOKEN_PREFIX)
    try:
        decoded: object = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (binascii.Error, ValueError):
        raise QueryInvalid("invalid page token") from None
    if not isinstance(decoded, dict):
        raise QueryInvalid("invalid page token")
    fields = cast("_JSON", decoded)
    offset = fields.get("o")
    if fields.get("h") != digest or not isinstance(offset, int) or offset < 0:
        raise QueryInvalid("invalid page token")
    return offset


def _size(record: Series) -> int:
    return len(record.model_dump_json().encode())
