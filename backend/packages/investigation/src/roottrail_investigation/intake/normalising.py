"""Helpers shared by the source normalisers: timestamps, fingerprint fallback, intake redaction."""

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final
from urllib.parse import urlsplit

from pydantic import ValidationError

from roottrail_investigation.correlation.alert_key import VolatileLabels, label_fingerprint
from roottrail_safety.redaction import Redactor

ZERO_TIME_YEAR: Final = 1
"""Alertmanager and Grafana send `0001-01-01T00:00:00Z` for "no time"."""
UNNAMED_ALERT: Final = "(no alertname)"
MAX_URL_CHARS: Final = 2048
PAYLOAD_FINGERPRINT: Final = re.compile(r"[0-9a-f]{1,64}")
"""A payload fingerprint is used only in this form (Alertmanager and Grafana send 16 hex)."""


def payload_fingerprint(value: str | None) -> str | None:
    """The payload's fingerprint if it is 1-64 lower-case hex characters, else `None` (computed
    from the labels instead): it is part of the dedup key and stored, so nothing else is trusted."""
    if value is None or not PAYLOAD_FINGERPRINT.fullmatch(value):
        return None
    return value


def intake_scope(source_instance: str) -> str:
    """Pseudonymisation scope of intake redaction: one per configured alert source."""
    return f"alert-source:{source_instance}"


def optional_time(value: datetime | None) -> datetime | None:
    """A source timestamp in UTC, or `None` for a missing or zero (`0001-01-01`) time."""
    if value is None or value.year <= ZERO_TIME_YEAR:
        return None
    if value.tzinfo is None:
        # The sources always send RFC 3339 with an offset; a naive value is read as UTC.
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def computed_fingerprint(labels: Mapping[str, str], volatile: VolatileLabels | None = None) -> str:
    """Fallback fingerprint when the payload has none: SHA-256 (16 hex) of the sorted label set
    without the volatile labels (`correlation.alert_key.label_fingerprint`, T157)."""
    return label_fingerprint(labels, volatile or VolatileLabels())


def http_url(value: str | None) -> str | None:
    """`value` if it is an absolute http(s) URL of sane length (links are shown in the UI)."""
    if not value or len(value) > MAX_URL_CHARS:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return None
    return value


def redact_mapping(redactor: Redactor, values: Mapping[str, str], scope: str) -> dict[str, str]:
    """Labels or annotations redacted as untrusted data (fails closed with `RedactionError`)."""
    if not values:
        return {}
    redacted = redactor.redact_json(dict(values), scope).value
    if not isinstance(redacted, dict):  # pragma: no cover - a dict stays a dict
        msg = "redaction changed the shape of a mapping"
        raise TypeError(msg)
    return {
        key: item if isinstance(item, str) else json.dumps(item) for key, item in redacted.items()
    }


def redact_text(redactor: Redactor, value: str, scope: str) -> str:
    return redactor.redact_text(value, scope).value


def payload_problem(exc: ValidationError) -> str:
    """Location (at most three levels deep, so no label key is echoed) and error type of the first
    problems; never the input."""
    parts = [
        f"{'.'.join(str(p) for p in error['loc'][:3]) or 'body'}: {error['type']}"
        for error in exc.errors()[:5]
    ]
    return "malformed payload (" + "; ".join(parts) + ")"
