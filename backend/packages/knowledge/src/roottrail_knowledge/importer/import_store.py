"""SQL of the historical import (revision 0014: `import_run`, `historical_incident`,
`benchmark_case`; revision 0009: `incident_memory_entry`, `memory_promotion_batch`).

Every method runs inside the caller's transaction. Entry content is never updated: a re-run with
changed content inserts a new `PENDING` entry (`MemoryProvenance.IMPORTED`) in the `OPEN` batch;
the only update of an entry is the status of an older, never-promoted `PENDING` entry of the same
incident (`SUPERSEDED`), so one batch never holds two versions of an incident.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import ImportRunStatus, Replayability, Role
from roottrail_knowledge.importer.incident_redactor import RedactedIncident
from roottrail_knowledge.memory.memory_entry import MEMORY_ENTRY_CHANNEL, MemoryProvenance

__all__ = [
    "ClaimedImportRun",
    "ExistingIncident",
    "ImportRunRow",
    "ImportStore",
]


@dataclass(frozen=True, slots=True)
class ClaimedImportRun:
    id: UUID
    dry_run: bool
    started_by: str
    started_role: Role | None
    bundle: bytes
    bundle_sha256: str


@dataclass(frozen=True, slots=True)
class ExistingIncident:
    id: UUID
    content_sha256: str


@dataclass(frozen=True, slots=True)
class ImportRunRow:
    """`GET /api/v1/admin/imports/{id}` (contracts/openapi.yaml `ImportRun`)."""

    id: UUID
    dry_run: bool
    status: ImportRunStatus
    promotion_batch_id: UUID | None
    started_by: str
    started_at: datetime
    finished_at: datetime | None
    counts: Mapping[str, Any]
    skipped: Sequence[Mapping[str, Any]]
    failure_reason: str | None


_INSERT_RUN: Final = text(
    "INSERT INTO roottrail.import_run (id, started_by, started_role, started_at, dry_run, "
    "status, bundle, bundle_sha256) VALUES (:id, :started_by, :started_role, :started_at, "
    ":dry_run, 'VALIDATING', :bundle, :bundle_sha256)"
)
_GET_RUN: Final = text(
    "SELECT id, dry_run, status, promotion_batch_id, started_by, started_at, finished_at, "
    "counts, skipped, failure_reason FROM roottrail.import_run WHERE id = :id"
)
# A queued run: VALIDATING and unclaimed, or claimed by a replica that died (stale claim).
_CLAIM: Final = text(
    "UPDATE roottrail.import_run SET claimed_at = :now, claimed_by = :owner "
    "WHERE id = (SELECT id FROM roottrail.import_run "
    "WHERE status IN ('VALIDATING', 'IMPORTING') AND bundle IS NOT NULL "
    "AND (claimed_at IS NULL OR claimed_at < :stale_before) "
    "ORDER BY started_at, id LIMIT 1 FOR UPDATE SKIP LOCKED) "
    "RETURNING id, dry_run, started_by, started_role, bundle, bundle_sha256"
)
_SET_STATUS: Final = text(
    "UPDATE roottrail.import_run SET status = :status, manifest = CAST(:manifest AS jsonb), "
    "claimed_at = :now WHERE id = :id AND claimed_by = :owner"
)
_FINISH: Final = text(
    "UPDATE roottrail.import_run SET status = :status, finished_at = :now, bundle = NULL, "
    "counts = CAST(:counts AS jsonb), skipped = CAST(:skipped AS jsonb), "
    "promotion_batch_id = :batch_id, failure_reason = :failure_reason "
    "WHERE id = :id AND claimed_by = :owner AND status IN ('VALIDATING', 'IMPORTING')"
)
_SERVICES: Final = text("SELECT key, id FROM roottrail.service WHERE key = ANY(:keys)")
_OPEN_BATCH: Final = text(
    "SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN' FOR SHARE"
)
_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
_FIND: Final = text(
    "SELECT id, content_sha256 FROM roottrail.historical_incident "
    "WHERE source_system = :source_system AND source_id = :source_id"
)
_INCIDENT_COLUMNS: Final = (
    "service_id = :service_id, title = :title, started_at = :started_at, "
    "resolved_at = :resolved_at, severity = :severity, alerts = CAST(:alerts AS jsonb), "
    "symptoms = :symptoms, root_cause = :root_cause, root_cause_category = :category, "
    "contributing_factors = :factors, resolution = :resolution, postmortem = :postmortem, "
    "links = CAST(:links AS jsonb), evidence_snapshot = CAST(:snapshot AS jsonb), "
    "evidence_snapshot_ref = :snapshot_ref, content_sha256 = :sha, import_run_id = :run_id, "
    "updated_at = :now"
)
_INSERT_INCIDENT: Final = text(
    "INSERT INTO roottrail.historical_incident (id, import_run_id, source_system, source_id, "
    "service_id, title, started_at, resolved_at, severity, alerts, symptoms, root_cause, "
    "root_cause_category, contributing_factors, resolution, postmortem, links, "
    "evidence_snapshot, evidence_snapshot_ref, content_sha256, created_at, updated_at) VALUES "
    "(:id, :run_id, :source_system, :source_id, :service_id, :title, :started_at, "
    ":resolved_at, :severity, CAST(:alerts AS jsonb), :symptoms, :root_cause, :category, "
    ":factors, :resolution, :postmortem, CAST(:links AS jsonb), CAST(:snapshot AS jsonb), "
    ":snapshot_ref, :sha, :now, :now)"
)
_UPDATE_INCIDENT: Final = text(
    f"UPDATE roottrail.historical_incident SET {_INCIDENT_COLUMNS} WHERE id = :id"  # noqa: S608
)
_LIVE_ENTRIES: Final = text(
    "SELECT id, status FROM roottrail.incident_memory_entry "
    "WHERE historical_incident_id = :id AND status IN ('PENDING', 'ACTIVE') "
    "ORDER BY created_at DESC, id DESC"
)
_SUPERSEDE_PENDING: Final = text(
    "UPDATE roottrail.incident_memory_entry SET status = 'SUPERSEDED', updated_at = :now "
    "WHERE id = ANY(:ids) AND status = 'PENDING'"
)
_INSERT_ENTRY: Final = text(
    "INSERT INTO roottrail.incident_memory_entry (id, provenance, historical_incident_id, "
    "service_id, occurred_at, alert_pattern, symptoms, root_cause, root_cause_category, "
    "resolution, source_ref, signature_text, postmortem_url, postmortem_text, status, "
    "promotion_batch_id, supersedes_entry_id, created_at, updated_at) VALUES (:id, "
    ":provenance, :incident_id, :service_id, :occurred_at, CAST(:alert_pattern AS jsonb), "
    ":symptoms, :root_cause, :category, :resolution, :source_ref, :signature, "
    ":postmortem_url, :postmortem_text, 'PENDING', :batch_id, :supersedes, :now, :now)"
)
_NOTIFY: Final = text("SELECT pg_notify(:channel, :payload)")
_UPSERT_CASE: Final = text(
    "INSERT INTO roottrail.benchmark_case (id, origin, historical_incident_id, service_key, "
    "alert_fixture, evidence_fixture, replayability, label_root_cause, label_category, active, "
    "created_at, updated_at) VALUES (:id, 'IMPORTED', :incident_id, :service_key, "
    "CAST(:alert_fixture AS jsonb), CAST(:evidence_fixture AS jsonb), :replayability, "
    ":label_root_cause, :label_category, true, :now, :now) "
    "ON CONFLICT (historical_incident_id) WHERE historical_incident_id IS NOT NULL DO UPDATE SET "
    "service_key = EXCLUDED.service_key, alert_fixture = EXCLUDED.alert_fixture, "
    "evidence_fixture = EXCLUDED.evidence_fixture, replayability = EXCLUDED.replayability, "
    "label_root_cause = EXCLUDED.label_root_cause, label_category = EXCLUDED.label_category, "
    "updated_at = EXCLUDED.updated_at"
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _json_or_null(value: Any) -> str | None:
    return None if value is None else _json(value)


class ImportStore:
    """SQL access of the API (queue a run, read it) and of the worker's importer."""

    # -- API ----------------------------------------------------------------------------------

    async def queue_run(
        self,
        db: AsyncSession,
        *,
        run_id: UUID,
        started_by: str,
        started_role: Role | None,
        dry_run: bool,
        bundle: bytes,
        bundle_sha256: str,
        now: datetime,
    ) -> None:
        await db.execute(
            _INSERT_RUN,
            {
                "id": run_id,
                "started_by": started_by,
                "started_role": started_role.value if started_role is not None else None,
                "started_at": now,
                "dry_run": dry_run,
                "bundle": bundle,
                "bundle_sha256": bundle_sha256,
            },
        )

    async def get_run(self, db: AsyncSession, run_id: UUID) -> ImportRunRow | None:
        row = (await db.execute(_GET_RUN, {"id": run_id})).one_or_none()
        if row is None:
            return None
        return ImportRunRow(
            id=row.id,
            dry_run=bool(row.dry_run),
            status=ImportRunStatus(row.status),
            promotion_batch_id=row.promotion_batch_id,
            started_by=str(row.started_by),
            started_at=row.started_at,
            finished_at=row.finished_at,
            counts=dict(row.counts or {}),
            skipped=list(row.skipped or []),
            failure_reason=row.failure_reason,
        )

    # -- worker: run lifecycle ----------------------------------------------------------------

    async def claim(
        self, db: AsyncSession, *, owner: str, now: datetime, stale_before: datetime
    ) -> ClaimedImportRun | None:
        row = (
            await db.execute(_CLAIM, {"owner": owner, "now": now, "stale_before": stale_before})
        ).one_or_none()
        if row is None:
            return None
        return ClaimedImportRun(
            id=row.id,
            dry_run=bool(row.dry_run),
            started_by=str(row.started_by),
            started_role=Role(row.started_role) if row.started_role is not None else None,
            bundle=bytes(row.bundle),
            bundle_sha256=str(row.bundle_sha256),
        )

    async def set_status(
        self,
        db: AsyncSession,
        run_id: UUID,
        *,
        owner: str,
        status: ImportRunStatus,
        manifest: Mapping[str, Any] | None,
        now: datetime,
    ) -> None:
        """Also renews the claim (`claimed_at`)."""
        await db.execute(
            _SET_STATUS,
            {
                "id": run_id,
                "owner": owner,
                "status": status.value,
                "manifest": _json_or_null(manifest),
                "now": now,
            },
        )

    async def finish(
        self,
        db: AsyncSession,
        run_id: UUID,
        *,
        owner: str,
        status: ImportRunStatus,
        counts: Mapping[str, Any],
        skipped: Sequence[Mapping[str, Any]],
        batch_id: UUID | None,
        failure_reason: str | None,
        now: datetime,
    ) -> bool:
        result = await db.execute(
            _FINISH,
            {
                "id": run_id,
                "owner": owner,
                "status": status.value,
                "counts": _json(counts),
                "skipped": _json(list(skipped)),
                "batch_id": batch_id,
                "failure_reason": failure_reason[:1000] if failure_reason else None,
                "now": now,
            },
        )
        return bool(getattr(result, "rowcount", 0))

    # -- worker: content ----------------------------------------------------------------------

    async def service_ids(self, db: AsyncSession, keys: Sequence[str]) -> dict[str, UUID]:
        rows = await db.execute(_SERVICES, {"keys": list(keys)})
        return {str(r.key): r.id for r in rows}

    async def open_batch_id(self, db: AsyncSession) -> UUID | None:
        return (await db.execute(_OPEN_BATCH)).scalar_one_or_none()

    async def lock_source(self, db: AsyncSession, source_ref: str) -> None:
        await db.execute(_LOCK, {"key": f"import:{source_ref}"})

    async def find_incident(
        self, db: AsyncSession, source_system: str, source_id: str
    ) -> ExistingIncident | None:
        row = (
            await db.execute(_FIND, {"source_system": source_system, "source_id": source_id})
        ).one_or_none()
        return ExistingIncident(row.id, str(row.content_sha256)) if row is not None else None

    async def write_incident(
        self,
        db: AsyncSession,
        incident: RedactedIncident,
        *,
        incident_id: UUID,
        insert: bool,
        run_id: UUID,
        service_id: UUID,
        now: datetime,
    ) -> None:
        await db.execute(
            _INSERT_INCIDENT if insert else _UPDATE_INCIDENT,
            {
                "id": incident_id,
                "run_id": run_id,
                "source_system": incident.source_system,
                "source_id": incident.source_id,
                "service_id": service_id,
                "title": incident.title,
                "started_at": incident.started_at,
                "resolved_at": incident.resolved_at,
                "severity": incident.severity,
                "alerts": _json(list(incident.alerts)),
                "symptoms": incident.symptoms,
                "root_cause": incident.root_cause,
                "category": incident.root_cause_category.value,
                "factors": incident.contributing_factors,
                "resolution": incident.resolution,
                "postmortem": incident.postmortem,
                "links": _json(list(incident.links)),
                "snapshot": _json_or_null(incident.evidence_snapshot),
                "snapshot_ref": (
                    f"historical_incident:{incident_id}"
                    if incident.evidence_snapshot is not None
                    else None
                ),
                "sha": incident.content_sha256,
                "now": now,
            },
        )

    async def live_entries(self, db: AsyncSession, incident_id: UUID) -> list[tuple[UUID, str]]:
        return [(r.id, str(r.status)) for r in await db.execute(_LIVE_ENTRIES, {"id": incident_id})]

    async def supersede_pending(self, db: AsyncSession, ids: Sequence[UUID], now: datetime) -> None:
        if ids:
            await db.execute(_SUPERSEDE_PENDING, {"ids": list(ids), "now": now})

    async def insert_entry(
        self,
        db: AsyncSession,
        incident: RedactedIncident,
        *,
        entry_id: UUID,
        incident_id: UUID,
        service_id: UUID,
        batch_id: UUID,
        supersedes: UUID | None,
        now: datetime,
    ) -> None:
        await db.execute(
            _INSERT_ENTRY,
            {
                "id": entry_id,
                "provenance": MemoryProvenance.IMPORTED.value,
                "incident_id": incident_id,
                "service_id": service_id,
                "occurred_at": incident.started_at,
                "alert_pattern": _json(dict(incident.alert_pattern)),
                "symptoms": incident.symptoms,
                "root_cause": incident.root_cause,
                "category": incident.root_cause_category.value,
                "resolution": incident.resolution,
                "source_ref": incident.source_ref,
                "signature": incident.signature_text,
                "postmortem_url": incident.postmortem_url,
                "postmortem_text": incident.postmortem,
                "batch_id": batch_id,
                "supersedes": supersedes,
                "now": now,
            },
        )
        await db.execute(_NOTIFY, {"channel": MEMORY_ENTRY_CHANNEL, "payload": str(entry_id)})

    async def upsert_case(
        self,
        db: AsyncSession,
        incident: RedactedIncident,
        *,
        case_id: UUID,
        incident_id: UUID,
        replayability: Replayability,
        alert_fixture: Mapping[str, Any],
        evidence_fixture: Mapping[str, Any] | None,
        now: datetime,
    ) -> None:
        await db.execute(
            _UPSERT_CASE,
            {
                "id": case_id,
                "incident_id": incident_id,
                "service_key": incident.service,
                "alert_fixture": _json(dict(alert_fixture)),
                "evidence_fixture": _json_or_null(
                    dict(evidence_fixture) if evidence_fixture is not None else None
                ),
                "replayability": replayability.value,
                "label_root_cause": incident.root_cause,
                "label_category": incident.root_cause_category.value,
                "now": now,
            },
        )
