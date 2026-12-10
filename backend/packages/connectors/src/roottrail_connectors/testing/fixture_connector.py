"""Recorded-evidence fixture connector (test/eval only, research R17).

``FixtureConnector`` replays recorded ``ConnectorResult``s (captured evidence items or an import
``evidenceSnapshot``) for the replay benchmark and tests. It honours the SPI guarantees that make
sense without a wire: scope (C6), pagination (C5), caps (C8), timeout and cancellation (C4) and
secret-free errors (C9). The ``roottrail_connectors.testing`` package is excluded from wheels, so
it never reaches the runtime image.
"""

import asyncio
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import AnyUrl, Field, TypeAdapter, model_validator

from roottrail_connectors.spi import (
    Capability,
    Commit,
    ConnectionRef,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    FrozenModel,
    HealthStatus,
    K8sEvent,
    LogLine,
    QueryInvalid,
    ReadOnlyViolation,
    ResultRecord,
    ResultStatus,
    Rollout,
    ScopeViolation,
    Series,
    SourceRejected,
    SourceTimeout,
    SourceUnavailable,
    WorkloadState,
    check_query_scope,
)

__all__ = [
    "DEFAULT_RECORD_BYTE_CAP",
    "FixtureConnector",
    "FixtureError",
    "FixtureErrorKind",
    "FixtureMiss",
    "FixtureRecording",
]

DEFAULT_RECORD_BYTE_CAP = 16 * 1024
"""Per-record cap on the serialised record size (C8)."""

_PAGE_PREFIX = "fx:"
_TRUNCATION_MARK = "…[truncated]"


class FixtureErrorKind(StrEnum):
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    SOURCE_TIMEOUT = "SOURCE_TIMEOUT"
    SOURCE_REJECTED = "SOURCE_REJECTED"
    QUERY_INVALID = "QUERY_INVALID"
    SCOPE_VIOLATION = "SCOPE_VIOLATION"
    READ_ONLY_VIOLATION = "READ_ONLY_VIOLATION"


_ERROR_TYPES = {
    FixtureErrorKind.SOURCE_UNAVAILABLE: SourceUnavailable,
    FixtureErrorKind.SOURCE_TIMEOUT: SourceTimeout,
    FixtureErrorKind.SOURCE_REJECTED: SourceRejected,
    FixtureErrorKind.QUERY_INVALID: QueryInvalid,
    FixtureErrorKind.SCOPE_VIOLATION: ScopeViolation,
    FixtureErrorKind.READ_ONLY_VIOLATION: ReadOnlyViolation,
}


class FixtureError(FrozenModel):
    """A recorded failure. ``message`` is a note for fixture authors and is never surfaced."""

    kind: FixtureErrorKind
    message: Annotated[str, Field(max_length=300)] = "recorded source failure"


class FixtureRecording(FrozenModel):
    """One recorded response: either a ``result`` or an ``error`` for ``query``."""

    query: ConnectorQuery
    result: ConnectorResult | None = None
    error: FixtureError | None = None
    delay: timedelta = timedelta(0)

    @model_validator(mode="after")
    def _one_outcome(self) -> Self:
        if (self.result is None) == (self.error is None):
            msg = "a recording has exactly one of result or error"
            raise ValueError(msg)
        return self


class FixtureMiss(StrEnum):
    """What an unrecorded query yields."""

    EMPTY = "EMPTY"
    ERROR = "ERROR"


_RECORDINGS = TypeAdapter(list[FixtureRecording])


def _query_key(query: ConnectorQuery, *, ignore_range: bool) -> str:
    data = query.model_dump(mode="json", exclude={"range"} if ignore_range else None)
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


class FixtureConnector:
    """A ``Connector`` that serves recorded results; see the module docstring."""

    def __init__(
        self,
        recordings: Iterable[FixtureRecording],
        *,
        connector_type: str = "fixture",
        capabilities: frozenset[Capability] | None = None,
        match_ignoring_range: bool = False,
        on_miss: FixtureMiss = FixtureMiss.EMPTY,
        record_byte_cap: int = DEFAULT_RECORD_BYTE_CAP,
        source_link: str = "https://fixture.invalid/replay",
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._recordings = tuple(recordings)
        self._type = connector_type
        self._capabilities = capabilities or frozenset(Capability)
        self._ignore_range = match_ignoring_range
        self._on_miss = on_miss
        self._record_byte_cap = record_byte_cap
        self._source_link = AnyUrl(source_link)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._exact: dict[str, FixtureRecording] = {}
        self._loose: dict[str, FixtureRecording] = {}
        for rec in self._recordings:
            self._exact.setdefault(_query_key(rec.query, ignore_range=False), rec)
            self._loose.setdefault(_query_key(rec.query, ignore_range=True), rec)
        self.executed: list[ConnectorQuery] = []
        """Every query that passed the scope check (test introspection)."""

    @classmethod
    def from_json(cls, data: str | bytes, **kwargs: Any) -> Self:
        return cls(_RECORDINGS.validate_json(data), **kwargs)

    @classmethod
    def from_file(cls, path: Path, **kwargs: Any) -> Self:
        return cls.from_json(path.read_bytes(), **kwargs)

    @staticmethod
    def dump_recordings(recordings: Sequence[FixtureRecording]) -> bytes:
        return _RECORDINGS.dump_json(list(recordings), indent=2)

    @property
    def type(self) -> str:
        return self._type

    @property
    def capabilities(self) -> frozenset[Capability]:
        return self._capabilities

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        return HealthStatus(healthy=True, detail=f"fixture {ref.name}", checked_at=self._clock())

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        if query.capability not in self._capabilities:
            raise QueryInvalid(f"capability {query.capability} not served by this connector")
        check_query_scope(query, ctx, self._clock())
        offset = self._decode_page_token(ctx.page_token)
        self.executed.append(query)
        recording = self._lookup(query)
        try:
            async with asyncio.timeout(ctx.timeout.total_seconds()):
                if recording is not None and recording.delay > timedelta(0):
                    await asyncio.sleep(recording.delay.total_seconds())
        except TimeoutError:
            raise SourceTimeout("fixture source timed out") from None
        if recording is None:
            if self._on_miss is FixtureMiss.ERROR:
                raise QueryInvalid("no recording for this query")
            return self._empty(query)
        if recording.error is not None:
            # The recorded message is a note for fixture authors; it is never echoed (C9).
            raise _ERROR_TYPES[recording.error.kind](
                f"recorded source failure ({recording.error.kind})"
            )
        assert recording.result is not None  # noqa: S101 - guaranteed by FixtureRecording
        return self._page(recording.result, offset, ctx.max_results)

    def _lookup(self, query: ConnectorQuery) -> FixtureRecording | None:
        found = self._exact.get(_query_key(query, ignore_range=False))
        if found is None and self._ignore_range:
            found = self._loose.get(_query_key(query, ignore_range=True))
        return found

    @staticmethod
    def _decode_page_token(token: str | None) -> int:
        if token is None:
            return 0
        raw = token.removeprefix(_PAGE_PREFIX)
        if raw == token or not raw.isdigit() or len(raw) > 9:
            raise QueryInvalid("invalid page token")
        return int(raw)

    def _empty(self, query: ConnectorQuery) -> ConnectorResult:
        return ConnectorResult(
            status=ResultStatus.EMPTY,
            executed_query=_query_key(query, ignore_range=False),
            range=query.range,
            records=(),
            next_page_token=None,
            source_link=self._source_link,
            metadata={"fixture_match": "none"},
        )

    def _page(self, recorded: ConnectorResult, offset: int, max_results: int) -> ConnectorResult:
        records = recorded.records
        if offset > len(records):
            raise QueryInvalid("invalid page token")
        page = tuple(self._cap(r) for r in records[offset : offset + max_results])
        end = offset + len(page)
        next_token = f"{_PAGE_PREFIX}{end}" if end < len(records) else None
        if not page:
            status = ResultStatus.EMPTY
        elif next_token is not None or recorded.status is ResultStatus.PARTIAL:
            status = ResultStatus.PARTIAL
        else:
            status = recorded.status
        metadata: Mapping[str, str] = {**recorded.metadata, "fixture_match": "recorded"}
        return recorded.model_copy(
            update={
                "status": status,
                "records": page,
                "next_page_token": next_token,
                "metadata": metadata,
            }
        )

    def _cap(self, record: ResultRecord) -> ResultRecord:
        if len(record.model_dump_json().encode()) <= self._record_byte_cap:
            return record
        return _truncate(record, self._record_byte_cap)


def _size(record: ResultRecord) -> int:
    return len(record.model_dump_json().encode())


def _truncate(record: ResultRecord, cap: int) -> ResultRecord:
    """Shrink the record's bulk content until it fits ``cap`` bytes; flag it ``truncated``."""
    shrunk: ResultRecord
    match record:
        case LogLine():
            shrunk, text_field = record.model_copy(update={"fields": {}}), "message"
        case K8sEvent():
            shrunk, text_field = record, "message"
        case Commit():
            shrunk, text_field = record, "title"
        case Rollout():
            shrunk, text_field = record, "change_cause"
        case Series():
            shrunk, text_field = record, None
        case WorkloadState():
            shrunk = record.model_copy(update={"conditions": (), "resources": {}})
            text_field = None
    shrunk = shrunk.model_copy(update={"truncated": True})
    for _ in range(64):
        if _size(shrunk) <= cap:
            return shrunk
        if isinstance(shrunk, Series) and shrunk.points:
            shrunk = shrunk.model_copy(update={"points": shrunk.points[: len(shrunk.points) // 2]})
        elif isinstance(shrunk, WorkloadState) and shrunk.images:
            shrunk = shrunk.model_copy(update={"images": shrunk.images[: len(shrunk.images) // 2]})
        elif text_field is not None and len(getattr(shrunk, text_field) or "") > 0:
            text: str = getattr(shrunk, text_field) or ""
            clipped = text[: len(text) // 2]
            shrunk = shrunk.model_copy(
                update={text_field: clipped + _TRUNCATION_MARK if clipped else ""}
            )
        else:
            break
    msg = "record cannot be capped below the byte cap"
    raise QueryInvalid(msg)
