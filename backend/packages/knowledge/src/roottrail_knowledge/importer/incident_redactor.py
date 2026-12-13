"""Redacts an imported incident before anything of it is persisted or embedded (R3, FR-009, FR-033).

Every text field and attachment goes through the redaction pipeline: title, severity, alerts
(names and labels), symptoms, root cause, contributing factors, resolution, postmortem (inline or
attachment), links and the evidence snapshot; the source key too, since it is stored and shown in
the report. The pseudonymisation scope is the record's source key, so a re-run of the same record
yields the same redacted content and the same `content_sha256` (an unchanged record writes
nothing; data-model.md `HistoricalIncident.content_sha256`).
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, cast

from roottrail_domain.model import RootCauseCategory
from roottrail_knowledge.importer.records import IncidentRecord
from roottrail_knowledge.memory.entry_builder import KEY_LABELS
from roottrail_knowledge.memory.signature import (
    SIGNATURE_MAX_CHARS,
    SignatureParts,
    canonical_signature,
)
from roottrail_safety.redaction import JsonValue, Redactor, SensitiveKind

__all__ = ["IncidentRedactor", "RedactedIncident", "import_scope"]

_URL_SCHEMES: Final = ("http://", "https://")


def import_scope(source_system: str, source_id: str) -> str:
    """Pseudonymisation scope of one imported record (stable across runs)."""
    return f"import:{source_system}:{source_id}"


@dataclass(frozen=True, slots=True)
class RedactedIncident:
    """An incident ready to persist: every text redacted."""

    source_system: str
    source_id: str
    service: str
    title: str
    started_at: datetime
    resolved_at: datetime
    severity: str | None
    alerts: Sequence[Mapping[str, Any]]
    symptoms: str | None
    root_cause: str
    root_cause_category: RootCauseCategory
    contributing_factors: str | None
    resolution: str | None
    postmortem: str | None
    links: Sequence[Mapping[str, Any]]
    evidence_snapshot: Mapping[str, Any] | None
    redactions: Mapping[str, int]
    content_sha256: str
    signature_text: str
    alert_pattern: Mapping[str, Any]

    @property
    def source_ref(self) -> str:
        """`IncidentMemoryEntry.source_ref` = `sourceSystem:sourceId` (redacted)."""
        return f"{self.source_system}:{self.source_id}"

    @property
    def source_id_display(self) -> str:
        return self.source_id

    @property
    def postmortem_url(self) -> str | None:
        """The http(s) link labelled "postmortem" (the imported postmortem link, FR-043)."""
        for link in self.links:
            url, label = link.get("url"), link.get("label")
            if (
                isinstance(url, str)
                and url.startswith(_URL_SCHEMES)
                and isinstance(label, str)
                and label.strip().lower() == "postmortem"
            ):
                return url
        return None

    def persisted_fields(self) -> dict[str, Any]:
        """The content columns of `historical_incident` (hashed into `content_sha256`)."""
        return _content({name: getattr(self, name) for name in _CONTENT_FIELDS})


_CONTENT_FIELDS: Final = (
    "source_system",
    "source_id",
    "service",
    "title",
    "started_at",
    "resolved_at",
    "severity",
    "alerts",
    "symptoms",
    "root_cause",
    "root_cause_category",
    "contributing_factors",
    "resolution",
    "postmortem",
    "links",
    "evidence_snapshot",
)


def _content(r: dict[str, Any]) -> dict[str, Any]:
    get = r.get
    return {
        "source_system": get("source_system"),
        "source_id": get("source_id"),
        "service": get("service"),
        "title": get("title"),
        "started_at": r["started_at"].isoformat(),
        "resolved_at": r["resolved_at"].isoformat(),
        "severity": get("severity"),
        "alerts": get("alerts"),
        "symptoms": get("symptoms"),
        "root_cause": get("root_cause"),
        "root_cause_category": str(get("root_cause_category")),
        "contributing_factors": get("contributing_factors"),
        "resolution": get("resolution"),
        "postmortem": get("postmortem"),
        "links": get("links"),
        "evidence_snapshot": get("evidence_snapshot"),
    }


class IncidentRedactor:
    def __init__(self, redactor: Redactor, *, max_signature_chars: int = SIGNATURE_MAX_CHARS):
        self._redactor = redactor
        self._max_chars = max_signature_chars

    def redact(self, record: IncidentRecord) -> RedactedIncident:
        """Raises `roottrail_safety.redaction.RedactionError` when an item cannot be redacted."""
        scope = import_scope(record.source_system, record.source_id)
        counts: dict[SensitiveKind, int] = {}

        def text(value: str | None) -> str | None:
            if value is None:
                return None
            out = self._redactor.redact_text(value, scope)
            for kind, n in out.counts.items():
                counts[kind] = counts.get(kind, 0) + n
            return out.value

        def js(value: JsonValue) -> Any:
            out = self._redactor.redact_json(value, scope)
            for kind, n in out.counts.items():
                counts[kind] = counts.get(kind, 0) + n
            return out.value

        alerts_raw: list[JsonValue] = [
            {
                "name": a.name,
                "labels": cast("dict[str, JsonValue]", dict(a.labels)),
                **({"firedAt": a.fired_at} if a.fired_at is not None else {}),
            }
            for a in record.alerts
        ]
        alerts = cast("list[dict[str, Any]]", js(alerts_raw))
        links = cast("list[dict[str, Any]]", js(cast("JsonValue", [dict(x) for x in record.links])))
        snapshot = (
            cast("dict[str, Any]", js(cast("JsonValue", dict(record.evidence_snapshot))))
            if record.evidence_snapshot is not None
            else None
        )
        factors = "\n".join(record.contributing_factors) if record.contributing_factors else None
        fields: dict[str, Any] = {
            "source_system": text(record.source_system) or "",
            "source_id": text(record.source_id) or "",
            "service": record.service,  # schema pattern ^[a-z0-9-]{2,63}$, a catalog key
            "title": text(record.title) or "",
            "started_at": record.started_at,
            "resolved_at": record.resolved_at,
            "severity": text(record.severity),
            "alerts": alerts,
            "symptoms": text(record.symptoms),
            "root_cause": text(record.root_cause) or "",
            "root_cause_category": record.root_cause_category,
            "contributing_factors": text(factors),
            "resolution": text(record.resolution),
            "postmortem": text(record.postmortem_markdown),
            "links": links,
            "evidence_snapshot": snapshot,
        }
        digest = hashlib.sha256(
            json.dumps(_content(fields), sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        pattern = _alert_pattern(alerts)
        signature = canonical_signature(
            SignatureParts(
                service=record.service,
                alert_names=pattern["alert_names"],
                labels=pattern["labels"],
                category=record.root_cause_category.value,
                symptoms=fields["symptoms"],
                root_cause=fields["root_cause"],
                postmortem=fields["postmortem"],
            ),
            self._max_chars,
        )
        return RedactedIncident(
            **fields,
            redactions={kind.value: n for kind, n in sorted(counts.items()) if n},
            content_sha256=digest,
            signature_text=signature,
            alert_pattern=pattern,
        )


def _alert_pattern(alerts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Alert names and the key labels every alert shares (as `MemoryEntryBuilder` does, R8)."""
    names = sorted({str(a["name"]) for a in alerts if a.get("name")})
    label_sets = [cast("Mapping[str, Any]", a.get("labels") or {}) for a in alerts]
    shared: dict[str, str] = {}
    if label_sets:
        first = label_sets[0]
        for key in sorted(first):
            value = first[key]
            if key in KEY_LABELS and value and all(s.get(key) == value for s in label_sets):
                shared[key] = str(value)
    return {"alert_names": names, "labels": shared}
