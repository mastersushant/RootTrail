"""``RedactingConnector``: the single redaction choke point around every connector (research R3).

Every record, the executed query, the source link, the metadata and error messages are redacted
before anything leaves the decorator. Redaction runs off the event loop under a time limit; a
raising or timing-out redactor yields a placeholder result (``redaction.status=REDACTION_FAILED``,
no records, no query text, no link) and a trace step through the ``RedactionFailureSink``: the
content is withheld, never passed on (fail closed). Per-type redaction counts (counts only) travel
in ``ConnectorResult.metadata`` for ``EvidenceItem.redaction_counts``.

Typed fields of the SPI records are not free text and pass through unchanged, so a redacted result
always re-validates (T098): the ``kind`` discriminator, timestamps, numbers, booleans and the
hex-validated commit ``sha`` (``STRUCTURAL_RECORD_FIELDS``). Every ``str`` field, label/field map
(keys and values) and list of strings is free text and is redacted. Links the connectors build
(``ConnectorResult.source_link``, ``Commit.link``) are redacted part by part (``_redact_link``):
scheme, host and port come from the connection's configuration (``base-url``, ``public-url``,
``web-url``, the kubeconfig server, the git remote), not from the source, and are kept, so an IP
host (``http://127.0.0.1:9090``) stays a valid URL; user info is dropped; every path segment, query
key and value and the fragment is percent-decoded, redacted and re-encoded, so a value is found
even when the link carries it encoded (``user%40example.com``).

A ``ConnectorError`` from the wrapped connector is re-raised with its message redacted; any other
exception (from ``execute`` or ``health_check``) becomes ``SourceUnavailable("connector failed
(<ExceptionType>)")``, raised ``from None``, so its message and cause never cross the boundary.
"""

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Final, Protocol
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit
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
    "LINK_RECORD_FIELDS",
    "PLACEHOLDER_LINK",
    "REDACTION_COUNTS_KEY",
    "REDACTION_STATUS_KEY",
    "STRUCTURAL_RECORD_FIELDS",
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

STRUCTURAL_RECORD_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "series": frozenset({"kind", "points", "truncated"}),
    "log_line": frozenset({"kind", "timestamp", "truncated"}),
    "k8s_event": frozenset({"kind", "count", "first_timestamp", "last_timestamp", "truncated"}),
    "workload_state": frozenset(
        {"kind", "replicas_desired", "replicas_ready", "restarts", "truncated"}
    ),
    "rollout": frozenset({"kind", "revision", "created_at", "truncated"}),
    "commit": frozenset(
        {"kind", "sha", "committed_at", "files_changed", "insertions", "deletions", "truncated"}
    ),
}
"""Per record ``kind``: the typed fields kept verbatim (timestamps, numbers, flags,
``Series.points`` = timestamps and floats only, the hex-validated commit sha). The rest is text."""

LINK_RECORD_FIELDS: Final[Mapping[str, frozenset[str]]] = {"commit": frozenset({"link"})}
"""Per record ``kind``: links the connector builds, redacted like ``source_link``."""

# RFC 3986 sub-delims, ':' and '@' are legal in a path segment; '/' is not (it separates them).
_SEGMENT_SAFE: Final = "!$&'()*+,;=:@-._~"
_FRAGMENT_SAFE: Final = _SEGMENT_SAFE + "/?"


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


def _redact_link(link: str, text: Callable[[str], str]) -> str:
    """``link`` with its path, query and fragment redacted (decoded, redacted, re-encoded).

    Scheme, host and port are connection configuration and are kept; user info is dropped.
    """
    parts = urlsplit(link)
    netloc = parts.netloc.rpartition("@")[2]
    path = "/".join(
        quote(text(unquote(segment)), safe=_SEGMENT_SAFE) for segment in parts.path.split("/")
    )
    query = urlencode(
        [(text(k), text(v)) for k, v in parse_qsl(parts.query, keep_blank_values=True)],
        quote_via=quote,
        safe=_SEGMENT_SAFE.replace("&", "").replace("=", "").replace("+", ""),
    )
    fragment = quote(text(unquote(parts.fragment)), safe=_FRAGMENT_SAFE)
    return urlunsplit((parts.scheme, netloc, path, query, fragment))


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

        records = tuple(self._redact_record(r, scope, text, counts) for r in result.records)
        executed_query = text(result.executed_query)
        link = _redact_link(str(result.source_link), text)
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
            records=records,
            next_page_token=next_token,
            source_link=AnyUrl(link),
            metadata=metadata,
        )

    def _redact_record(
        self,
        record: ResultRecord,
        scope: str,
        text: Callable[[str], str],
        counts: dict[SensitiveKind, int],
    ) -> ResultRecord:
        """Free-text fields redacted, typed fields kept verbatim, then re-validated. A record that
        still fails validation raises ``ValidationError`` (the whole result is withheld)."""
        dumped = record.model_dump(mode="python")
        as_json: dict[str, JsonValue] = record.model_dump(mode="json")
        structural = STRUCTURAL_RECORD_FIELDS[record.kind]
        links = LINK_RECORD_FIELDS.get(record.kind, frozenset[str]())
        free: dict[str, JsonValue] = {
            key: value
            for key, value in as_json.items()
            if key not in structural and key not in links
        }
        redacted = self._redactor.redact_json(free, scope)
        for kind, n in redacted.counts.items():
            counts[kind] = counts.get(kind, 0) + n
        if not isinstance(redacted.value, dict) or redacted.value.keys() != free.keys():
            msg = "redaction changed the record's field names"
            raise RedactionError(msg)
        rebuilt: dict[str, object] = {key: dumped[key] for key in structural if key in dumped}
        rebuilt.update(redacted.value)
        for key in links:
            value = dumped.get(key)
            rebuilt[key] = _redact_link(value, text) if isinstance(value, str) else value
        return _RECORD.validate_python(rebuilt)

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
