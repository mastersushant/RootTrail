"""Typed values of a historical-import bundle (contracts/historical-incident-import.v1.schema.json).

Built only from JSON that already passed the schema; the raw texts here are NOT redacted yet
(`IncidentRedactor` does that before anything is persisted, FR-009).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum, unique
from typing import Any, cast

from roottrail_domain.model import RootCauseCategory

__all__ = [
    "AttachmentError",
    "ImportedAlert",
    "IncidentRecord",
    "Manifest",
    "SkipReason",
    "parse_timestamp",
]


@unique
class SkipReason(StrEnum):
    """Why a line of `incidents.jsonl` was not imported (`ImportRun.skipped[].reason`)."""

    MALFORMED_JSON = "MALFORMED_JSON"
    SCHEMA_INVALID = "SCHEMA_INVALID"
    DUPLICATE = "DUPLICATE"
    SOURCE_SYSTEM_NOT_IN_MANIFEST = "SOURCE_SYSTEM_NOT_IN_MANIFEST"
    SERVICE_NOT_IN_MANIFEST = "SERVICE_NOT_IN_MANIFEST"
    SERVICE_NOT_ONBOARDED = "SERVICE_NOT_ONBOARDED"
    INVALID_TIME_RANGE = "INVALID_TIME_RANGE"
    ATTACHMENT_MISSING = "ATTACHMENT_MISSING"
    ATTACHMENT_NOT_TEXT = "ATTACHMENT_NOT_TEXT"
    REDACTION_FAILED = "REDACTION_FAILED"


class AttachmentError(Exception):
    """A postmortem attachment is missing or not UTF-8 text."""

    def __init__(self, reason: SkipReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def parse_timestamp(value: str) -> datetime:
    """RFC 3339 date-time (`Z` or an offset); a naive value is refused."""
    parsed = datetime.fromisoformat(value.replace("z", "Z"))
    if parsed.tzinfo is None:
        msg = "timestamp without offset"
        raise ValueError(msg)
    return parsed


@dataclass(frozen=True, slots=True)
class Manifest:
    schema_version: str
    exported_at: datetime
    exported_by: str
    source_systems: tuple[str, ...]
    services: tuple[str, ...]
    raw: Mapping[str, Any]

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "Manifest":
        return cls(
            schema_version=str(raw["schemaVersion"]),
            exported_at=parse_timestamp(str(raw["exportedAt"])),
            exported_by=str(raw["exportedBy"]),
            source_systems=tuple(str(s) for s in raw["sourceSystems"]),
            services=tuple(str(s) for s in raw["services"]),
            raw=dict(raw),
        )


@dataclass(frozen=True, slots=True)
class ImportedAlert:
    name: str
    labels: Mapping[str, str] = field(default_factory=dict[str, str])
    fired_at: str | None = None


@dataclass(frozen=True, slots=True)
class IncidentRecord:
    """One valid `incidents.jsonl` line (raw, unredacted)."""

    source_system: str
    source_id: str
    service: str
    title: str
    started_at: datetime
    resolved_at: datetime
    root_cause: str
    root_cause_category: RootCauseCategory
    severity: str | None = None
    alerts: Sequence[ImportedAlert] = ()
    symptoms: str | None = None
    contributing_factors: Sequence[str] = ()
    resolution: str | None = None
    postmortem_markdown: str | None = None
    links: Sequence[Mapping[str, Any]] = ()
    evidence_snapshot: Mapping[str, Any] | None = None

    @property
    def source_key(self) -> str:
        """`IncidentMemoryEntry.source_ref`: `sourceSystem:sourceId`."""
        return f"{self.source_system}:{self.source_id}"

    @classmethod
    def from_json(
        cls, raw: Mapping[str, Any], *, attachments: Mapping[str, bytes]
    ) -> "IncidentRecord":
        """`raw` passed the schema; a postmortem attachment is read from `attachments`."""
        postmortem: str | None = None
        pm: Mapping[str, Any] | None = raw.get("postmortem")
        if pm is not None:
            if "markdown" in pm:
                postmortem = str(pm["markdown"])
            else:
                data = attachments.get(str(pm["attachment"]))
                if data is None:
                    raise AttachmentError(SkipReason.ATTACHMENT_MISSING)
                try:
                    postmortem = data.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise AttachmentError(SkipReason.ATTACHMENT_NOT_TEXT) from exc
                if "\x00" in postmortem:
                    raise AttachmentError(SkipReason.ATTACHMENT_NOT_TEXT)
        alerts: list[ImportedAlert] = []
        for a in cast("list[Mapping[str, Any]]", raw.get("alerts") or []):
            labels = cast("Mapping[str, Any]", a.get("labels") or {})
            fired = a.get("firedAt")
            alerts.append(
                ImportedAlert(
                    name=str(a["name"]),
                    labels={str(k): str(v) for k, v in labels.items()},
                    fired_at=str(fired) if fired is not None else None,
                )
            )
        factors = cast("list[Any]", raw.get("contributingFactors") or [])
        links = cast("list[Mapping[str, Any]]", raw.get("links") or [])
        snapshot = raw.get("evidenceSnapshot")
        return cls(
            source_system=str(raw["sourceSystem"]),
            source_id=str(raw["sourceId"]),
            service=str(raw["service"]),
            title=str(raw["title"]),
            started_at=parse_timestamp(str(raw["startedAt"])),
            resolved_at=parse_timestamp(str(raw["resolvedAt"])),
            root_cause=str(raw["rootCause"]),
            root_cause_category=RootCauseCategory(raw["rootCauseCategory"]),
            severity=raw.get("severity"),
            alerts=tuple(alerts),
            symptoms=raw.get("symptoms"),
            contributing_factors=tuple(str(f) for f in factors),
            resolution=raw.get("resolution"),
            postmortem_markdown=postmortem,
            links=tuple(dict(link) for link in links),
            evidence_snapshot=(
                dict(cast("Mapping[str, Any]", snapshot)) if snapshot is not None else None
            ),
        )
