"""Structured JSON logging with a redaction processor (T008, research R3, FR-009).

One JSON object per line on stdout, for ``structlog`` loggers and for stdlib ``logging`` (bridged
through ``structlog.stdlib.ProcessorFormatter``, so ``extra={...}`` fields are kept). Before
rendering, ``RedactingProcessor`` applies the ``roottrail_safety.redaction`` detectors:

* the message (``event``), a formatted exception and the values of known metadata fields
  (``LOG_FIELDS``) are redacted (secrets and PII become ``<KIND:...>`` tokens; a value the pipeline
  cannot redact is withheld);
* numbers, booleans, ``None`` and UUIDs of any field pass unchanged;
* free text (strings, lists, mappings, objects) in any **unknown** field is dropped and only the
  field name is listed under ``dropped_fields``: a log line never carries arbitrary content.

The pseudonymisation key of the log redactor is random per process, so log tokens cannot be joined
with the tokens stored in evidence or traces.
"""

import logging
import secrets
import sys
import uuid
from collections.abc import Iterable, Mapping
from typing import Any, Final, TextIO, cast

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from roottrail_safety.redaction import (
    HmacPseudonymiser,
    JsonValue,
    PipelineRedactor,
    RedactionError,
    Redactor,
)

__all__ = [
    "DROPPED_KEY",
    "LOG_FIELDS",
    "PASSTHROUGH_FIELDS",
    "QUIET_LOGGERS",
    "WITHHELD",
    "RedactingProcessor",
    "configure_logging",
]

LOG_SCOPE: Final = "log"
WITHHELD: Final = "[withheld]"
DROPPED_KEY: Final = "dropped_fields"

QUIET_LOGGERS: Final = ("httpx", "httpx2", "httpcore", "elastic_transport", "kubernetes_asyncio")
"""Libraries whose INFO records carry request URLs; raised to WARNING."""

PASSTHROUGH_FIELDS: Final = frozenset({"level", "timestamp", "logger", DROPPED_KEY})
"""Fields set by the logging chain itself; never redacted."""

LOG_FIELDS: Final = frozenset(
    {
        "event",
        "exception",
        "exception_type",
        "error",
        "reason",
        "check",
        "path",
        "method",
        "status",
        "status_code",
        "operation",
        "connector",
        "phase",
        "action",
        "job",
        "command",
        "investigation_id",
        "service_id",
        "alert_id",
        "worker_call_id",
        "attempt_no",
        "duration_ms",
        "count",
        "decision",
        "trace_id",
        "span_id",
    }
)
"""Known metadata fields whose string values are kept after redaction."""


class RedactingProcessor:
    """structlog processor: redact known fields, drop unknown free text (see module docstring)."""

    def __init__(self, redactor: Redactor, known_fields: Iterable[str] = LOG_FIELDS) -> None:
        self._redactor = redactor
        self._known = frozenset(known_fields)

    def __call__(self, logger: WrappedLogger, method_name: str, event_dict: EventDict) -> EventDict:
        del logger, method_name
        out: dict[str, Any] = {}
        dropped: list[str] = []
        for key, value in event_dict.items():
            if key in PASSTHROUGH_FIELDS or _is_plain_scalar(value):
                out[key] = value
            elif isinstance(value, uuid.UUID):
                out[key] = str(value)
            elif key in self._known:
                out[key] = self._redact(value)
            else:
                dropped.append(str(key))
        if dropped:
            out[DROPPED_KEY] = sorted(dropped)
        return out

    def _redact(self, value: object) -> object:
        try:
            if isinstance(value, str):
                return self._redactor.redact_text(value, LOG_SCOPE).value
            return self._redactor.redact_json(_as_json(value), LOG_SCOPE).value
        except RedactionError:
            return WITHHELD


def _is_plain_scalar(value: object) -> bool:
    return value is None or isinstance(value, bool | int | float)


def _as_json(value: object) -> JsonValue:
    """A JSON form of a log value; anything that is not JSON-shaped becomes its ``str``."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Mapping):
        mapping = cast("Mapping[object, object]", value)
        return {str(k): _as_json(v) for k, v in mapping.items()}
    if isinstance(value, list | tuple | set | frozenset):
        members = cast("Iterable[object]", value)
        return [_as_json(v) for v in members]
    return str(value)


def _drop_color_message(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    # Uvicorn adds a duplicate, ANSI-coloured copy of its access-log message.
    event_dict.pop("color_message", None)
    return event_dict


def configure_logging(
    level: int | str = logging.INFO,
    *,
    redactor: Redactor | None = None,
    stream: TextIO | None = None,
) -> RedactingProcessor:
    """Route structlog and stdlib logging through the redaction processor to JSON on ``stream``
    (default stdout). Idempotent: replaces the root handlers each call. Returns the processor."""
    processor = RedactingProcessor(
        redactor
        if redactor is not None
        else PipelineRedactor(HmacPseudonymiser(secrets.token_bytes(32)))
    )
    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)
    shared: list[Processor] = [
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        timestamper,
    ]
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            *shared,
            structlog.processors.format_exc_info,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            *shared,
            structlog.stdlib.ExtraAdder(),
            _drop_color_message,
            structlog.processors.format_exc_info,
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            processor,
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    # Uvicorn installs its own handlers unless told otherwise; let its records reach the root.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    # HTTP client libraries log every request URL (PromQL, index patterns, search terms) at INFO:
    # content, not operational metadata. Only their warnings are kept.
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(logging.WARNING, root.level))
    return processor
