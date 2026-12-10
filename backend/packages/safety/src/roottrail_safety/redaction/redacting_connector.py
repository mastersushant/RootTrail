"""``RedactingConnector``: the single redaction choke point around every connector (research R3).

Every record, the executed query, the source link, the metadata and error messages are redacted
before anything leaves the decorator. Redaction runs off the event loop under a time limit; a
raising or timing-out redactor yields a placeholder result (``redaction.status=REDACTION_FAILED``,
no records, no query text, no link) and a trace step through the ``RedactionFailureSink``: the
content is withheld, never passed on (fail closed). Per-type redaction counts (counts only) travel
in ``ConnectorResult.metadata`` for ``EvidenceItem.redaction_counts``.

A ``ConnectorError`` from the wrapped connector is re-raised with its message redacted; any other
exception (from ``execute`` or ``health_check``) becomes ``SourceUnavailable("connector failed
(<ExceptionType>)")``, raised ``from None``, so its message and cause never cross the boundary.
"""

import asyncio
import json
import logging
from collections.abc import Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Final, Protocol
from uuid import UUID

from pydantic import AnyUrl, TypeAdapter, ValidationError

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    Connector,
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    ResultRecord,
    ResultStatus,
    SourceUnavailable,
)
from roottrail_domain.model import EvidenceStatus
from roottrail_safety.redaction.detection import SensitiveKind
from roottrail_safety.redaction.redactor import RedactionError, Redactor

if TYPE_CHECKING:
    from roottrail_safety.redaction.structural_field_rules import JsonValue

__all__ = [
    "DEFAULT_REDACTION_TIMEOUT",
    "PLACEHOLDER_LINK",
    "REDACTION_COUNTS_KEY",
    "REDACTION_STATUS_KEY",
    "WITHHELD_QUERY",
    "RedactingConnector",
    "RedactionFailureSink",
    "redaction_counts",
    "redaction_status",
]

_log = logging.getLogger(__name__)

REDACTION_STATUS_KEY: Final = "redaction.status"
REDACTION_COUNTS_KEY: Final = "redaction.counts"
WITHHELD_QUERY: Final = "[withheld: redaction failed]"
PLACEHOLDER_LINK: Final = "https://redaction-failed.invalid/withheld"
DEFAULT_REDACTION_TIMEOUT = timedelta(seconds=5)

_RECORD: TypeAdapter[ResultRecord] = TypeAdapter(ResultRecord)


class RedactionFailureSink(Protocol):
    """Records the trace step for a withheld item (implemented in ``roottrail_safety.trace``)."""

    async def redaction_failed(
        self, investigation_id: UUID, capability: Capability, reason: str
    ) -> None: ...


def redaction_status(result: ConnectorResult) -> EvidenceStatus:
    """``REDACTION_FAILED`` for a placeholder; otherwise the status for ``EvidenceItem.status``."""
    if result.metadata.get(REDACTION_STATUS_KEY) != "OK":
        return EvidenceStatus.REDACTION_FAILED
    return EvidenceStatus.EMPTY if result.status is ResultStatus.EMPTY else EvidenceStatus.OK


def redaction_counts(result: ConnectorResult) -> dict[str, int]:
    """Per-type counts for ``EvidenceItem.redaction_counts`` (no values)."""
    raw = result.metadata.get(REDACTION_COUNTS_KEY, "{}")
    try:
        parsed: object = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        key: value
        for key, value in parsed.items()  # pyright: ignore[reportUnknownVariableType]
        if isinstance(key, str) and isinstance(value, int)
    }


def _opaque_failure(exc: Exception) -> SourceUnavailable:
    """A connector bug or an unmapped library error: only the exception type crosses the
    boundary, never its message or chained cause (which may carry source content)."""
    return SourceUnavailable(f"connector failed ({type(exc).__name__})")


def _counts_json(counts: Mapping[SensitiveKind, int]) -> str:
    return json.dumps({k.value: v for k, v in sorted(counts.items()) if v}, sort_keys=True)


class RedactingConnector:
    """Decorator: ``Connector`` → redacted ``Connector`` (fail closed)."""

    def __init__(
        self,
        inner: Connector,
        redactor: Redactor,
        failure_sink: RedactionFailureSink,
        *,
        timeout: timedelta = DEFAULT_REDACTION_TIMEOUT,
    ) -> None:
        self._inner = inner
        self._redactor = redactor
        self._sink = failure_sink
        self._timeout = timeout

    @property
    def type(self) -> str:
        return self._inner.type

    @property
    def capabilities(self) -> frozenset[Capability]:
        return self._inner.capabilities

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        try:
            status = await self._inner.health_check(ref)
        except ConnectorError as exc:
            raise self._redacted_error(exc, f"health:{ref.name}") from None
        except Exception as exc:  # noqa: BLE001 - never pass on an unvetted message
            raise _opaque_failure(exc) from None
        try:
            detail = self._redactor.redact_text(status.detail, f"health:{ref.name}").value
        except Exception:  # noqa: BLE001 - fail closed: any redactor failure withholds the text
            detail = "[withheld: redaction failed]"
        return status.model_copy(update={"detail": detail[:300]})

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        scope = str(ctx.investigation_id)
        try:
            result = await self._inner.execute(query, ctx)
        except ConnectorError as exc:
            raise self._redacted_error(exc, scope) from None
        except Exception as exc:  # noqa: BLE001 - never pass on an unvetted message
            raise _opaque_failure(exc) from None
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._redact_result, result, scope),
                timeout=self._timeout.total_seconds(),
            )
        except TimeoutError:
            reason = "timeout"
        except RedactionError:
            reason = "redaction_error"
        except ValidationError:
            reason = "invalid_after_redaction"
        except Exception as exc:  # noqa: BLE001 - fail closed on any redactor failure
            reason = type(exc).__name__
        # Only the reason (no content) is logged and traced.
        _log.warning("redaction failed; content withheld", extra={"reason": reason})
        await self._sink.redaction_failed(ctx.investigation_id, query.capability, reason)
        return self._placeholder(query)

    def _redacted_error(self, exc: ConnectorError, scope: str) -> ConnectorError:
        try:
            message = self._redactor.redact_text(exc.message, scope).value
        except Exception:  # noqa: BLE001 - fail closed: withhold the message
            message = "connector error (message withheld)"
        error = type(exc)(message)
        error.__dict__.update({k: v for k, v in exc.__dict__.items() if k != "message"})
        error.message = message
        return error

    def _redact_result(self, result: ConnectorResult, scope: str) -> ConnectorResult:
        counts: dict[SensitiveKind, int] = {}

        def text(value: str) -> str:
            redacted = self._redactor.redact_text(value, scope)
            for kind, n in redacted.counts.items():
                counts[kind] = counts.get(kind, 0) + n
            return redacted.value

        records: list[ResultRecord] = []
        for record in result.records:
            raw: JsonValue = record.model_dump(mode="json")
            redacted = self._redactor.redact_json(raw, scope)
            for kind, n in redacted.counts.items():
                counts[kind] = counts.get(kind, 0) + n
            records.append(_RECORD.validate_python(redacted.value))

        executed_query = text(result.executed_query)
        link = text(str(result.source_link))
        metadata = {text(k): text(v) for k, v in result.metadata.items()}
        next_token = result.next_page_token
        status = result.status
        if next_token is not None and self._redactor.find(next_token):
            # A page token carrying sensitive values is dropped: lose pagination, never leak.
            next_token = None
            status = ResultStatus.PARTIAL if records else status
        metadata[REDACTION_STATUS_KEY] = "OK"
        metadata[REDACTION_COUNTS_KEY] = _counts_json(counts)
        return ConnectorResult(
            status=status,
            executed_query=executed_query,
            range=result.range,
            records=tuple(records),
            next_page_token=next_token,
            source_link=AnyUrl(link),
            metadata=metadata,
        )

    @staticmethod
    def _placeholder(query: ConnectorQuery) -> ConnectorResult:
        return ConnectorResult(
            status=ResultStatus.EMPTY,
            executed_query=WITHHELD_QUERY,
            range=query.range,
            records=(),
            next_page_token=None,
            source_link=AnyUrl(PLACEHOLDER_LINK),
            metadata={REDACTION_STATUS_KEY: "REDACTION_FAILED", REDACTION_COUNTS_KEY: "{}"},
        )
