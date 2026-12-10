"""Redaction pipeline (research R3, FR-009): the single choke point before anything is persisted,
sent to a model, logged or put on a span. Fails closed."""

from roottrail_safety.redaction.delimiter_escaper import escape_delimiters, has_delimiter
from roottrail_safety.redaction.detection import (
    TOKEN_PATTERN,
    Detector,
    Finding,
    Replacement,
    SensitiveKind,
)
from roottrail_safety.redaction.hmac_pseudonymiser import MIN_KEY_BYTES, HmacPseudonymiser
from roottrail_safety.redaction.redacting_connector import (
    DEFAULT_REDACTION_TIMEOUT,
    PLACEHOLDER_LINK,
    REDACTION_COUNTS_KEY,
    REDACTION_STATUS_KEY,
    WITHHELD_QUERY,
    RedactingConnector,
    RedactionFailureSink,
    redaction_counts,
    redaction_status,
)
from roottrail_safety.redaction.redaction_profile import IpMode, RedactionProfile
from roottrail_safety.redaction.redactor import (
    MAX_INPUT_CHARS,
    PipelineRedactor,
    Redacted,
    RedactionError,
    Redactor,
)
from roottrail_safety.redaction.structural_field_rules import FIELD_TOKEN, JsonValue

__all__ = [
    "DEFAULT_REDACTION_TIMEOUT",
    "FIELD_TOKEN",
    "MAX_INPUT_CHARS",
    "MIN_KEY_BYTES",
    "PLACEHOLDER_LINK",
    "REDACTION_COUNTS_KEY",
    "REDACTION_STATUS_KEY",
    "TOKEN_PATTERN",
    "WITHHELD_QUERY",
    "Detector",
    "Finding",
    "HmacPseudonymiser",
    "IpMode",
    "JsonValue",
    "PipelineRedactor",
    "Redacted",
    "RedactingConnector",
    "RedactionError",
    "RedactionFailureSink",
    "RedactionProfile",
    "Redactor",
    "Replacement",
    "SensitiveKind",
    "escape_delimiters",
    "has_delimiter",
    "redaction_counts",
    "redaction_status",
]
