"""Validates a historical-import bundle against historical-incident-import.v1 (R6, FR-033).

`jsonschema` (Draft 2020-12, with strict `date-time` and `uri` format checks) on the manifest and
on every `incidents.jsonl` line, then the rules the schema cannot express: one record per
(`sourceSystem`, `sourceId`) in a bundle, service and source system listed in the manifest,
`resolvedAt` not before `startedAt`, postmortem attachments present and UTF-8. A bad manifest
refuses the bundle; a bad line is skipped with a reason. Reasons and details never quote record
content: a detail is the JSON pointer and the failing schema keyword only.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any, Final, cast
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema import exceptions as schema_errors
from jsonschema.exceptions import ValidationError

from roottrail_knowledge.importer.bundle_reader import BundleError
from roottrail_knowledge.importer.records import (
    AttachmentError,
    IncidentRecord,
    Manifest,
    SkipReason,
    parse_timestamp,
)

__all__ = [
    "SCHEMA_PATH",
    "ImportValidator",
    "ManifestError",
    "SkippedLine",
    "ValidLine",
    "ValidationResult",
]

SCHEMA_PATH: Final = Path(
    str(
        resources.files("roottrail_knowledge.importer")
        / "historical-incident-import.v1.schema.json"
    )
)
"""Packaged copy of contracts/historical-incident-import.v1.schema.json (kept equal by a test)."""

DEFAULT_MAX_RECORDS: Final = 50_000


class ManifestError(Exception):
    """The manifest is missing, malformed or invalid; the bundle is refused."""

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(reason if detail is None else f"{reason} ({detail})")
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class SkippedLine:
    line: int
    reason: SkipReason
    source_id: str | None = None
    """Raw; the importer redacts it before it is stored in the report."""
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class ValidLine:
    line: int
    record: IncidentRecord


@dataclass(slots=True)
class ValidationResult:
    records: list[ValidLine] = field(default_factory=list[ValidLine])
    skipped: list[SkippedLine] = field(default_factory=list[SkippedLine])
    total: int = 0


_FORMATS: Final = FormatChecker(formats=())


@_FORMATS.checks("date-time", raises=ValueError)
def _date_time(value: object) -> bool:
    if not isinstance(value, str):
        return True
    if "T" not in value.upper():
        return False
    parse_timestamp(value)
    return True


@_FORMATS.checks("uri", raises=ValueError)
def _uri(value: object) -> bool:
    if not isinstance(value, str):
        return True
    parts = urlsplit(value)
    return bool(parts.scheme) and (bool(parts.netloc) or bool(parts.path)) and " " not in value


@cache
def _validators() -> tuple[Draft202012Validator, Draft202012Validator]:
    schema = cast("dict[str, Any]", json.loads(SCHEMA_PATH.read_text("utf-8")))
    defs = schema["$defs"]

    def of(name: str) -> Draft202012Validator:
        sub = {"$schema": schema["$schema"], "$defs": defs, "$ref": f"#/$defs/{name}"}
        Draft202012Validator.check_schema(sub)
        return Draft202012Validator(sub, format_checker=_FORMATS)

    return of("Manifest"), of("HistoricalIncident")


def _detail(error: ValidationError) -> str:
    pointer = "/" + "/".join(str(p) for p in error.absolute_path)
    return f"{pointer}: {error.validator}"


def _first_error(validator: Draft202012Validator, instance: Any) -> ValidationError | None:
    errors: list[ValidationError] = list(
        validator.iter_errors(instance)  # pyright: ignore[reportUnknownMemberType]
    )
    if not errors:
        return None
    found = schema_errors.best_match(errors)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    return cast("ValidationError", found)


class ImportValidator:
    def __init__(self, *, max_records: int = DEFAULT_MAX_RECORDS) -> None:
        self._max_records = max_records
        self._manifest_validator, self._incident_validator = _validators()

    def manifest(self, raw: bytes) -> Manifest:
        try:
            value: object = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ManifestError("MALFORMED_JSON") from exc
        error = _first_error(self._manifest_validator, value)
        if error is not None:
            raise ManifestError("SCHEMA_INVALID", _detail(error))
        return Manifest.from_json(cast("Mapping[str, Any]", value))

    def incidents(
        self, raw: bytes, manifest: Manifest, attachments: Mapping[str, bytes]
    ) -> ValidationResult:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise BundleError("NOT_UTF8") from exc
        result = ValidationResult()
        seen: set[tuple[str, str]] = set()
        for number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            result.total += 1
            if result.total > self._max_records:
                raise BundleError("TOO_MANY_RECORDS")
            outcome = self._line(number, line, manifest, attachments, seen)
            if isinstance(outcome, ValidLine):
                result.records.append(outcome)
            else:
                result.skipped.append(outcome)
        return result

    def _line(
        self,
        number: int,
        line: str,
        manifest: Manifest,
        attachments: Mapping[str, bytes],
        seen: set[tuple[str, str]],
    ) -> ValidLine | SkippedLine:
        try:
            value: object = json.loads(line)
        except json.JSONDecodeError:
            return SkippedLine(number, SkipReason.MALFORMED_JSON)
        error = _first_error(self._incident_validator, value)
        if error is not None:
            source_id = (
                cast("dict[str, Any]", value).get("sourceId") if isinstance(value, dict) else None
            )
            return SkippedLine(
                number,
                SkipReason.SCHEMA_INVALID,
                source_id if isinstance(source_id, str) else None,
                _detail(error),
            )
        raw = cast("Mapping[str, Any]", value)
        key = (str(raw["sourceSystem"]), str(raw["sourceId"]))
        source_id = key[1]
        if key in seen:
            return SkippedLine(number, SkipReason.DUPLICATE, source_id)
        seen.add(key)
        if key[0] not in manifest.source_systems:
            return SkippedLine(number, SkipReason.SOURCE_SYSTEM_NOT_IN_MANIFEST, source_id)
        if raw["service"] not in manifest.services:
            return SkippedLine(number, SkipReason.SERVICE_NOT_IN_MANIFEST, source_id)
        try:
            record = IncidentRecord.from_json(raw, attachments=attachments)
        except AttachmentError as exc:
            return SkippedLine(number, exc.reason, source_id)
        if _before(record.resolved_at, record.started_at):
            return SkippedLine(number, SkipReason.INVALID_TIME_RANGE, source_id)
        return ValidLine(number, record)


def _before(a: datetime, b: datetime) -> bool:
    return a < b
