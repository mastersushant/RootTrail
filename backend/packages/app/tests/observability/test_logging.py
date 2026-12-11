"""Structured JSON logging with redaction (T008, FR-009): secrets and PII never reach a log line,
unknown free-text fields are dropped, stdlib and structlog records share one JSON format."""

import io
import json
import logging
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import structlog

from roottrail_app.observability.logging import (
    DROPPED_KEY,
    WITHHELD,
    RedactingProcessor,
    configure_logging,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor, RedactionError

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"  # GitHub token shape
EMAIL = "alice@example.com"


@pytest.fixture
def stream() -> Iterator[io.StringIO]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    out = io.StringIO()
    configure_logging(
        logging.DEBUG, redactor=PipelineRedactor(HmacPseudonymiser(b"l" * 32)), stream=out
    )
    yield out
    for handler in list(root.handlers):
        root.removeHandler(handler)
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(level)
    structlog.reset_defaults()


def _lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_structlog_event_is_json_and_redacted(stream: io.StringIO) -> None:
    investigation_id = uuid.uuid4()
    structlog.get_logger("roottrail.test").warning(
        f"call failed with token {SECRET}",
        investigation_id=investigation_id,
        attempt_no=3,
        error=f"401 for {EMAIL}",
        body=f"raw response {SECRET}",
    )
    (line,) = _lines(stream)
    text = json.dumps(line)
    assert SECRET not in text
    assert EMAIL not in text
    assert line["level"] == "warning"
    assert line["logger"] == "roottrail.test"
    assert line["timestamp"].endswith("Z")
    assert line["investigation_id"] == str(investigation_id)
    assert line["attempt_no"] == 3
    assert "<SECRET:" in line["event"]
    assert "<EMAIL:" in line["error"]
    assert "body" not in line
    assert line["dropped_fields"] == ["body"]


def test_stdlib_records_and_extra_fields_are_bridged(stream: io.StringIO) -> None:
    logging.getLogger("roottrail_delivery.delivery_service").warning(
        "RCA delivery failed for %s",
        EMAIL,
        extra={"status": "FAILED", "error": f"Bearer {SECRET}", "payload": "free text"},
    )
    (line,) = _lines(stream)
    assert line["logger"] == "roottrail_delivery.delivery_service"
    assert line["level"] == "warning"
    assert line["status"] == "FAILED"
    assert EMAIL not in line["event"]
    assert SECRET not in line["error"]
    assert line["dropped_fields"] == ["payload"]


def test_exceptions_are_redacted(stream: io.StringIO) -> None:
    try:
        raise ValueError(f"connection to https://u:{SECRET}@db.example failed")
    except ValueError:
        logging.getLogger("roottrail.test").exception("unexpected")
    (line,) = _lines(stream)
    assert "ValueError" in line["exception"]
    assert SECRET not in line["exception"]


def test_unknown_scalars_pass_and_unknown_structures_drop(stream: io.StringIO) -> None:
    structlog.get_logger().info("tick", rows=5, ratio=0.5, ok=True, missing=None, labels={"a": 1})
    (line,) = _lines(stream)
    assert (line["rows"], line["ratio"], line["ok"], line["missing"]) == (5, 0.5, True, None)
    assert line["dropped_fields"] == ["labels"]


class _FailingRedactor:
    def find(self, text: str) -> list[Any]:
        del text
        return []

    def redact_text(self, text: str, scope: str) -> Any:
        raise RedactionError("cannot")

    def redact_json(self, value: Any, scope: str) -> Any:
        raise RedactionError("cannot")


def test_redaction_failure_withholds_the_value() -> None:
    processor = RedactingProcessor(_FailingRedactor())
    out = processor(None, "info", {"event": "secret stuff", "error": ["x"], "level": "info"})
    assert out == {"event": WITHHELD, "error": WITHHELD, "level": "info"}


def test_configure_logging_is_idempotent(stream: io.StringIO) -> None:
    configure_logging(stream=stream)
    configure_logging(stream=stream)
    assert len(logging.getLogger().handlers) == 1


def test_http_client_request_urls_are_not_logged(stream: io.StringIO) -> None:
    """T098: httpx/elastic_transport log every request URL (PromQL, search terms) at INFO."""
    for name in ("httpx", "httpx2", "elastic_transport.transport"):
        logging.getLogger(name).info("HTTP Request: GET http://prom:9090/api/v1/query?query=up")
    logging.getLogger("httpx").warning("connection pool full")
    assert [line["event"] for line in _lines(stream)] == ["connection pool full"]


def test_phase_events_keep_ids_phase_status_and_timing(stream: io.StringIO) -> None:
    investigation_id = uuid.uuid4()
    logging.getLogger("roottrail_investigation.pipeline").info(
        "investigation phase ended",
        extra={
            "investigation_id": investigation_id,
            "phase": "PLAN",
            "status": "ok",
            "error": None,
            "duration_ms": 18_500,
        },
    )
    (line,) = _lines(stream)
    assert line["investigation_id"] == str(investigation_id)
    assert (line["phase"], line["status"], line["duration_ms"]) == ("PLAN", "ok", 18_500)
    assert DROPPED_KEY not in line
