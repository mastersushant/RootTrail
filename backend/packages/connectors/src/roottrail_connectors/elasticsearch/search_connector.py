"""``SearchConnector``: read-only log search over Elasticsearch (elasticsearch-py 8.x) and
OpenSearch (opensearch-py) behind one adapter (connector-spi.md, research R15).

* ``LOGS_SEARCH`` -> ``POST /{indexPattern}/_search`` (the only allow-listed data call; health is
  ``GET /_cat/indices``). The body is the shared DSL of ``dsl.build_search_body``: the query
  (Lucene string or JSON DSL subset) plus a time-window filter, newest first.
* Pagination (C5) uses ``search_after`` on ``[timestamp desc, _doc asc]``; the page token carries
  the sort values of the last hit, the number of hits served and a digest of the request, so it
  never applies to another query. ``LogsSearch.size`` caps the hits over all pages,
  ``ctx.max_results`` caps one page.
* Caps (C8): at most ``max_fields`` flattened source fields of at most ``max_field_chars`` each,
  then the record is shrunk below ``record_byte_cap`` bytes; capped lines are ``truncated``.
* Error-signature clusters of the page go to ``metadata["signature_clusters"]``.

The flavour is chosen per configured connection (the Elasticsearch client refuses OpenSearch
servers). The httpx transport is injected by ``roottrail_app.wiring`` (``ReadOnlyTransport``,
C7); credentials arrive as request headers and never reach errors or logs (C9).

``source_link`` comes from the connection's ``link_template`` (Kibana Discover, OpenSearch
Dashboards or Grafana Explore) with ``{index}``, ``{query}`` (URL-encoded),
``{start}``/``{end}`` (URL-encoded RFC 3339) and ``{start_ms}``/``{end_ms}``; without a template it
is the equivalent ``_search?q=`` URL of the API.
"""

import asyncio
import base64
import binascii
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Final, cast
from urllib.parse import quote

import httpx
from pydantic import AnyUrl

from roottrail_connectors.elasticsearch.backends import (
    ElasticsearchBackend,
    OpenSearchBackend,
    SearchBackend,
)
from roottrail_connectors.elasticsearch.dsl import build_search_body
from roottrail_connectors.elasticsearch.signatures import cluster_signatures
from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    LogLine,
    LogsSearch,
    QueryInvalid,
    ResultStatus,
    SourceTimeout,
    SourceUnavailable,
    TimeRange,
    check_query_scope,
)

__all__ = [
    "DEFAULT_MESSAGE_FIELDS",
    "DEFAULT_RECORD_BYTE_CAP",
    "SearchConnector",
    "SearchFlavour",
]

DEFAULT_RECORD_BYTE_CAP: Final = 16 * 1024
DEFAULT_MESSAGE_FIELDS: Final = ("message", "msg", "log", "event.original")
_TOKEN_PREFIX: Final = "es1."  # noqa: S105 - a page-token format tag, not a secret
_TRUNCATION_MARK: Final = "…[truncated]"
_MAX_SORT_VALUES: Final = 4

_JSON = dict[str, object]


class SearchFlavour(StrEnum):
    ELASTICSEARCH = "elasticsearch"
    OPENSEARCH = "opensearch"


class SearchConnector:
    """One configured Elasticsearch or OpenSearch connection."""

    def __init__(
        self,
        *,
        flavour: SearchFlavour,
        base_url: str,
        transport: httpx.AsyncBaseTransport,
        headers: Mapping[str, str] | None = None,
        timestamp_field: str = "@timestamp",
        message_fields: Sequence[str] = DEFAULT_MESSAGE_FIELDS,
        link_template: str | None = None,
        public_url: str | None = None,
        record_byte_cap: int = DEFAULT_RECORD_BYTE_CAP,
        max_fields: int = 32,
        max_field_chars: int = 512,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._flavour = flavour
        self._base_url = base_url.rstrip("/")
        self._public_url = (public_url or base_url).rstrip("/")
        self._timestamp_field = timestamp_field
        self._message_fields = tuple(message_fields)
        self._link_template = link_template
        self._record_byte_cap = record_byte_cap
        self._max_fields = max_fields
        self._max_field_chars = max_field_chars
        self._clock = clock or (lambda: datetime.now(UTC))
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            transport=transport,
            headers=dict(headers or {}),
            follow_redirects=False,
            timeout=httpx.Timeout(30.0),
        )
        self._backend: SearchBackend = (
            ElasticsearchBackend(self._base_url, self._http)
            if flavour is SearchFlavour.ELASTICSEARCH
            else OpenSearchBackend(self._base_url, self._http)
        )

    def __repr__(self) -> str:  # never shows headers (credentials)
        return f"SearchConnector({self._flavour.value}, {self._base_url!r})"

    @property
    def type(self) -> str:
        return self._flavour.value

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset({Capability.LOGS_SEARCH})

    async def aclose(self) -> None:
        await self._backend.close()
        await self._http.aclose()

    # -- health --------------------------------------------------------------------------------

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        now = self._clock()
        try:
            async with asyncio.timeout(10):
                count = await self._backend.count_indices(10.0)
        except TimeoutError:
            return HealthStatus(healthy=False, detail=f"{ref.name}: timed out", checked_at=now)
        except ConnectorError as exc:
            detail = f"{ref.name}: {type(exc).__name__}: {exc.message}"[:300]
            return HealthStatus(healthy=False, detail=detail, checked_at=now)
        detail = f"{ref.name}: {self._flavour.value} reachable ({count} indices visible)"
        return HealthStatus(healthy=True, detail=detail, checked_at=now)

    # -- execute -------------------------------------------------------------------------------

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        if not isinstance(query, LogsSearch):
            msg = f"capability {query.capability} not served by the {self._flavour} connector"
            raise QueryInvalid(msg)
        check_query_scope(query, ctx, self._clock())
        base_body = build_search_body(
            query,
            timestamp_field=self._timestamp_field,
            message_fields=self._message_fields,
            size=1,
            search_after=None,
        )
        digest = _digest(query.index_pattern, base_body)
        search_after, served = _decode_page_token(ctx.page_token, digest)
        page_size = min(ctx.max_results, query.size - served)
        if page_size <= 0:
            raise QueryInvalid("invalid page token")
        body = build_search_body(
            query,
            timestamp_field=self._timestamp_field,
            message_fields=self._message_fields,
            size=page_size + 1,  # one more hit tells whether another page exists
            search_after=search_after,
        )
        executed = (
            f"POST /{query.index_pattern}/_search?ignore_unavailable=true&allow_no_indices=true "
            + json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        )
        timeout_s = ctx.timeout.total_seconds()
        try:
            async with asyncio.timeout(timeout_s):
                response = await self._backend.search(query.index_pattern, body, timeout_s)
        except TimeoutError:
            raise SourceTimeout(f"{self._flavour}: request exceeded the deadline") from None
        hits = _hits(response)
        page_hits = hits[:page_size]
        records = [self._line(hit) for hit in page_hits]
        served_now = served + len(records)
        more = len(hits) > page_size and served_now < query.size
        next_token = None
        if more and page_hits:
            last_sort = page_hits[-1].get("sort")
            if isinstance(last_sort, list):
                next_token = _encode_page_token(cast("list[object]", last_sort), served_now, digest)
        metadata = self._metadata(response, records)
        if not records:
            status = ResultStatus.EMPTY
        elif (
            next_token is not None
            or metadata.get("shards_failed", "0") != "0"
            or metadata.get("timed_out") == "true"
        ):
            status = ResultStatus.PARTIAL
        else:
            status = ResultStatus.OK
        return ConnectorResult(
            status=status,
            executed_query=executed,
            range=query.range,
            records=tuple(records),
            next_page_token=next_token,
            source_link=self._link(query.index_pattern, query.query, query.range),
            metadata=metadata,
        )

    # -- records -------------------------------------------------------------------------------

    def _line(self, hit: _JSON) -> LogLine:
        raw_source = hit.get("_source")
        source = cast("_JSON", raw_source) if isinstance(raw_source, dict) else {}
        flat = _flatten(source)
        timestamp = _timestamp(flat.get(self._timestamp_field), hit.get("sort"))
        message_key = next((k for k in self._message_fields if isinstance(flat.get(k), str)), None)
        truncated = False
        if message_key is not None:
            message = cast("str", flat[message_key])
        else:
            message = json.dumps(source, ensure_ascii=False, default=str, sort_keys=True)
        fields: dict[str, str] = {}
        for key, value in flat.items():
            if key in (message_key, self._timestamp_field):
                continue
            if len(fields) >= self._max_fields:
                truncated = True
                break
            text = value if isinstance(value, str) else json.dumps(value, default=str)
            if len(text) > self._max_field_chars:
                text = text[: self._max_field_chars] + _TRUNCATION_MARK
                truncated = True
            fields[key[:255]] = text
        index = hit.get("_index")
        doc_id = hit.get("_id")
        line = LogLine(
            timestamp=timestamp,
            message=message,
            index=index if isinstance(index, str) else "",
            document_id=doc_id if isinstance(doc_id, str) else None,
            fields=fields,
            truncated=truncated,
        )
        return self._cap(line)

    def _cap(self, line: LogLine) -> LogLine:
        if _size(line) <= self._record_byte_cap:
            return line
        capped = line.model_copy(update={"fields": {}, "truncated": True})
        while _size(capped) > self._record_byte_cap and capped.message:
            text = capped.message.removesuffix(_TRUNCATION_MARK)
            excess = _size(capped) - self._record_byte_cap
            keep = min(max(len(text) - excess - 32, 0), len(text) - 1)
            clipped = text[:keep]
            capped = capped.model_copy(
                update={"message": clipped + _TRUNCATION_MARK if clipped else ""}
            )
        if _size(capped) > self._record_byte_cap:
            raise QueryInvalid(f"{self._flavour}: a log line cannot be capped below the byte cap")
        return capped

    def _metadata(self, response: _JSON, records: Sequence[LogLine]) -> dict[str, str]:
        metadata: dict[str, str] = {"flavour": self._flavour.value}
        hits_obj = response.get("hits")
        hits = cast("_JSON", hits_obj) if isinstance(hits_obj, dict) else {}
        total = hits.get("total")
        if isinstance(total, dict):
            total_map = cast("_JSON", total)
            metadata["total_hits"] = str(total_map.get("value", ""))
            metadata["total_hits_relation"] = str(total_map.get("relation", ""))
        elif isinstance(total, int):
            metadata["total_hits"] = str(total)
        metadata["timed_out"] = "true" if response.get("timed_out") is True else "false"
        shards = response.get("_shards")
        if isinstance(shards, dict):
            metadata["shards_failed"] = str(cast("_JSON", shards).get("failed", 0))
        if records:
            metadata["signature_clusters"] = cluster_signatures(records)
        return metadata

    def _link(self, index: str, text: str, time_range: TimeRange) -> AnyUrl:
        if self._link_template:
            values = {
                "index": quote(index, safe="*"),
                "query": quote(text, safe=""),
                "start": quote(time_range.start.isoformat(), safe=""),
                "end": quote(time_range.end.isoformat(), safe=""),
                "start_ms": str(int(time_range.start.timestamp() * 1000)),
                "end_ms": str(int(time_range.end.timestamp() * 1000)),
            }
            link = self._link_template
            for key, value in values.items():
                link = link.replace("{" + key + "}", value)
            return AnyUrl(link)
        lucene = text.strip() if text.strip() and not text.strip().startswith("{") else "*"
        window = (
            f"{self._timestamp_field}:[{time_range.start.isoformat()} TO "
            f"{time_range.end.isoformat()}]"
        )
        q = quote(f"({lucene}) AND {window}", safe="")
        return AnyUrl(f"{self._public_url}/{quote(index, safe='*')}/_search?q={q}")


# -- helpers -------------------------------------------------------------------------------------


def _hits(response: _JSON) -> list[_JSON]:
    hits_obj = response.get("hits")
    if not isinstance(hits_obj, dict):
        raise SourceUnavailable("search: malformed response")
    inner = cast("_JSON", hits_obj).get("hits")
    if not isinstance(inner, list):
        raise SourceUnavailable("search: malformed response")
    return [cast("_JSON", h) for h in cast("list[object]", inner) if isinstance(h, dict)]


def _flatten(source: Mapping[str, object], prefix: str = "") -> dict[str, object]:
    flat: dict[str, object] = {}
    for key, value in source.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(_flatten(cast("_JSON", value), f"{name}."))
        else:
            flat[name] = value
    return flat


def _timestamp(value: object, sort: object) -> datetime:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parsed = None
        if parsed is not None:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return datetime.fromtimestamp(value / 1000, UTC)
    if isinstance(sort, list) and sort:
        first = cast("list[object]", sort)[0]
        if isinstance(first, int | float) and not isinstance(first, bool):
            try:
                return datetime.fromtimestamp(first / 1000, UTC)
            except (OverflowError, OSError, ValueError):
                pass
    return datetime.fromtimestamp(0, UTC)


def _size(line: LogLine) -> int:
    return len(line.model_dump_json().encode())


def _digest(index: str, body: Mapping[str, object]) -> str:
    raw = json.dumps([index, body], sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _encode_page_token(search_after: list[object], served: int, digest: str) -> str:
    raw = json.dumps({"a": search_after, "n": served, "h": digest}, separators=(",", ":"))
    return _TOKEN_PREFIX + base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_page_token(token: str | None, digest: str) -> tuple[list[object] | None, int]:
    if token is None:
        return None, 0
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
    after = fields.get("a")
    served = fields.get("n")
    if (
        fields.get("h") != digest
        or not isinstance(served, int)
        or served < 1
        or not isinstance(after, list)
        or not 0 < len(cast("list[object]", after)) <= _MAX_SORT_VALUES
        or not all(
            isinstance(v, str | int | float) and not isinstance(v, bool)
            for v in cast("list[object]", after)
        )
    ):
        raise QueryInvalid("invalid page token")
    return cast("list[object]", after), served
