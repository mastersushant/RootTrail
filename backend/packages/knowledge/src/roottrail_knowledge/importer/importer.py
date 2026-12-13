"""The historical importer, run by `roottrail-worker` for a claimed `ImportRun` (T171, FR-033, R6).

1. VALIDATING: read the bundle (size and entry limits), validate the manifest and every line
   (`jsonschema`); a bad bundle or manifest fails the run, a bad line is skipped with a reason.
   Records of services that are not onboarded are skipped too.
2. Redact every text field and attachment (R3) before anything is persisted.
3. IMPORTING (real runs only; a dry run computes the same report and writes no content): per
   record, in its own transaction, upsert by (`sourceSystem`, `sourceId`):
   - new: a `historical_incident`, an `IMPORTED` memory entry `PENDING` in the `OPEN` batch
     (`source_ref` = `sourceSystem:sourceId`) and a `REPLAYABLE` (with an evidence snapshot) or
     `LABEL_ONLY` benchmark case;
   - changed content: the incident and its case are updated and a new `PENDING` entry superseding
     the `ACTIVE` one is inserted (an older never-promoted `PENDING` entry becomes `SUPERSEDED`);
   - unchanged content: nothing is written.
   Then the new entries are embedded through the `EmbeddingGateway`; the kill switch is checked
   before every record and every embedding call, and an active switch stops the run (`FAILED`,
   `KILL_SWITCH_ACTIVE`; what was imported stays, a re-run continues idempotently). An embedding
   failure is logged and leaves the entry for the promotion run (T175b) to embed.
4. Finish: `COMPLETED` or `FAILED` with the report (counts incl. redaction counts per type,
   skipped lines with redacted source ids, the promotion batch id), the bundle cleared, and one
   `IMPORT_RUN` audit event (run id, manifest name and hash, counts; never content), in the same
   transaction.
"""

import hashlib
import logging
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.clock import Clock
from roottrail_domain.model import ImportRunStatus, Replayability
from roottrail_knowledge.importer.bundle_reader import BundleError, BundleLimits, read_bundle
from roottrail_knowledge.importer.case_fixture import alert_fixture, evidence_fixture
from roottrail_knowledge.importer.import_store import (
    ClaimedImportRun,
    ExistingIncident,
    ImportStore,
)
from roottrail_knowledge.importer.import_validator import (
    ImportValidator,
    ManifestError,
    SkippedLine,
)
from roottrail_knowledge.importer.incident_redactor import IncidentRedactor, RedactedIncident
from roottrail_knowledge.importer.records import Manifest, SkipReason
from roottrail_knowledge.memory.bounded_embedding import bounded_embed
from roottrail_knowledge.memory.memory_store import SqlMemoryStore
from roottrail_llm.messages import EmbeddingReply
from roottrail_safety.redaction import JsonValue, RedactionError, Redactor
from roottrail_safety.trace import AuditEventStore
from roottrail_safety.trace.audit_events import AuditEvents, ImportRunAudit

__all__ = ["HistoricalImporter", "ImportOutcome", "ImportStoppedError"]

KILL_SWITCH_REASON: Final = "KILL_SWITCH_ACTIVE"
EMBED_BATCH: Final = 16
_NO_ID: Final = uuid.UUID(int=0)
_log: Final = logging.getLogger(__name__)


class Embedder(Protocol):
    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply: ...


class KillSwitchView(Protocol):
    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool: ...


class ImportStoppedError(Exception):
    """The kill switch stopped the run."""


@dataclass(slots=True)
class ImportOutcome:
    status: ImportRunStatus
    counts: dict[str, Any]
    skipped: list[dict[str, Any]]
    batch_id: uuid.UUID | None = None
    failure_reason: str | None = None


@dataclass(slots=True)
class _Report:
    total: int = 0
    imported: int = 0
    updated: int = 0
    unchanged: int = 0
    replayable: int = 0
    label_only: int = 0
    redactions: Counter[str] = field(default_factory=Counter[str])
    skipped: list[dict[str, Any]] = field(default_factory=list[dict[str, Any]])
    batch_id: uuid.UUID | None = None

    def counts(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "imported": self.imported,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "skipped": len(self.skipped),
            "benchmarkReplayable": self.replayable,
            "benchmarkLabelOnly": self.label_only,
            "redactions": dict(sorted(self.redactions.items())),
        }


class HistoricalImporter:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        redactor: Redactor,
        clock: Clock,
        *,
        embedder: Embedder | None,
        kill_switch: KillSwitchView,
        audit: AuditEventStore,
        store: ImportStore | None = None,
        limits: BundleLimits | None = None,
        validator: ImportValidator | None = None,
        new_id: Callable[[], uuid.UUID] = uuid.uuid4,
    ) -> None:
        self._sessions = sessions
        self._redactor = redactor
        self._incidents = IncidentRedactor(redactor)
        self._clock = clock
        self._embedder = embedder
        self._kill_switch = kill_switch
        self._audit = audit
        self._store = store or ImportStore()
        self._memory = SqlMemoryStore()
        self._limits = limits or BundleLimits()
        self._validator = validator or ImportValidator()
        self._new_id = new_id

    async def process(self, run: ClaimedImportRun, *, owner: str) -> ImportOutcome:
        """Run the import for a claimed run and finish it (never raises for a bad bundle)."""
        report = _Report()
        manifest: Manifest | None = None
        manifest_sha = hashlib.sha256(b"").hexdigest()
        try:
            bundle = read_bundle(run.bundle, self._limits)
            manifest_sha = hashlib.sha256(bundle.manifest).hexdigest()
            manifest = self._validator.manifest(bundle.manifest)
            result = self._validator.incidents(bundle.incidents, manifest, bundle.attachments)
        except (BundleError, ManifestError) as exc:
            outcome = ImportOutcome(
                ImportRunStatus.FAILED, report.counts(), [], failure_reason=exc.reason
            )
            await self._finish(run, owner, outcome, manifest, manifest_sha)
            return outcome
        report.total = result.total
        for skipped in result.skipped:
            report.skipped.append(self._skip(skipped))
        redacted = await self._prepare(result.records, report)
        # The manifest is stored redacted too (`notes`, `exportedBy` are free text).
        stored_manifest = self._redactor.redact_json(
            cast("JsonValue", dict(manifest.raw)), "import:manifest"
        ).value
        async with self._sessions.begin() as db:
            await self._store.set_status(
                db,
                run.id,
                owner=owner,
                status=ImportRunStatus.VALIDATING if run.dry_run else ImportRunStatus.IMPORTING,
                manifest=cast("dict[str, Any]", stored_manifest),
                now=self._clock.now(),
            )
        failure: str | None = None
        try:
            await self._import(run, redacted, report)
        except ImportStoppedError:
            failure = KILL_SWITCH_REASON
        report.skipped.sort(key=lambda s: int(s["line"]))
        outcome = ImportOutcome(
            ImportRunStatus.FAILED if failure else ImportRunStatus.COMPLETED,
            report.counts(),
            report.skipped,
            batch_id=report.batch_id,
            failure_reason=failure,
        )
        await self._finish(run, owner, outcome, manifest, manifest_sha)
        return outcome

    # -- steps --------------------------------------------------------------------------------

    def _skip(self, skipped: SkippedLine) -> dict[str, Any]:
        out: dict[str, Any] = {"line": skipped.line, "reason": skipped.reason.value}
        if skipped.source_id is not None:
            try:
                out["sourceId"] = self._redactor.redact_text(
                    skipped.source_id[:256], "import:skipped"
                ).value
            except RedactionError:
                out["sourceId"] = "<withheld>"
        if skipped.detail is not None:
            out["detail"] = skipped.detail
        return out

    async def _prepare(
        self, records: Sequence[Any], report: _Report
    ) -> list[tuple[int, RedactedIncident, uuid.UUID]]:
        async with self._sessions() as db:
            services = await self._store.service_ids(
                db, sorted({line.record.service for line in records})
            )
        prepared: list[tuple[int, RedactedIncident, uuid.UUID]] = []
        for line in records:
            service_id = services.get(line.record.service)
            if service_id is None:
                report.skipped.append(
                    self._skip(
                        SkippedLine(
                            line.line, SkipReason.SERVICE_NOT_ONBOARDED, line.record.source_id
                        )
                    )
                )
                continue
            try:
                incident = self._incidents.redact(line.record)
            except RedactionError:
                report.skipped.append(
                    self._skip(
                        SkippedLine(line.line, SkipReason.REDACTION_FAILED, line.record.source_id)
                    )
                )
                continue
            report.redactions.update(incident.redactions)
            prepared.append((line.line, incident, service_id))
        return prepared

    async def _import(
        self,
        run: ClaimedImportRun,
        records: Sequence[tuple[int, RedactedIncident, uuid.UUID]],
        report: _Report,
    ) -> None:
        to_embed: list[tuple[uuid.UUID, uuid.UUID, str]] = []
        for _line, incident, service_id in records:
            if not run.dry_run and self._kill_switch.is_blocked(service_id):
                raise ImportStoppedError
            entry = await self._upsert(run, incident, service_id, report)
            if entry is not None:
                to_embed.append((entry, service_id, incident.signature_text))
        for start in range(0, len(to_embed), EMBED_BATCH):
            await self._embed(to_embed[start : start + EMBED_BATCH])

    async def _upsert(
        self,
        run: ClaimedImportRun,
        incident: RedactedIncident,
        service_id: uuid.UUID,
        report: _Report,
    ) -> uuid.UUID | None:
        # Replayability does not depend on the incident id (only the fixture's reference does).
        replayability, _ = evidence_fixture(incident, _NO_ID)
        now = self._clock.now()
        if run.dry_run:
            async with self._sessions() as db:
                existing = await self._store.find_incident(
                    db, incident.source_system, incident.source_id
                )
            self._count(report, existing, incident, replayability)
            return None
        async with self._sessions.begin() as db:
            await self._store.lock_source(db, incident.source_ref)
            existing = await self._store.find_incident(
                db, incident.source_system, incident.source_id
            )
            self._count(report, existing, incident, replayability)
            if existing is not None and existing.content_sha256 == incident.content_sha256:
                return None
            batch_id = await self._store.open_batch_id(db)
            if batch_id is None:
                msg = "no OPEN memory promotion batch"
                raise RuntimeError(msg)
            incident_id = existing.id if existing is not None else self._new_id()
            await self._store.write_incident(
                db,
                incident,
                incident_id=incident_id,
                insert=existing is None,
                run_id=run.id,
                service_id=service_id,
                now=now,
            )
            supersedes: uuid.UUID | None = None
            if existing is not None:
                live = await self._store.live_entries(db, incident_id)
                supersedes = next((i for i, s in live if s == "ACTIVE"), None)
                await self._store.supersede_pending(db, [i for i, s in live if s == "PENDING"], now)
            entry_id = self._new_id()
            await self._store.insert_entry(
                db,
                incident,
                entry_id=entry_id,
                incident_id=incident_id,
                service_id=service_id,
                batch_id=batch_id,
                supersedes=supersedes,
                now=now,
            )
            replayability, fixture = evidence_fixture(incident, incident_id)
            await self._store.upsert_case(
                db,
                incident,
                case_id=self._new_id(),
                incident_id=incident_id,
                replayability=replayability,
                alert_fixture=alert_fixture(incident),
                evidence_fixture=fixture,
                now=now,
            )
        report.batch_id = batch_id
        return entry_id

    @staticmethod
    def _count(
        report: _Report,
        existing: ExistingIncident | None,
        incident: RedactedIncident,
        replayability: Replayability,
    ) -> None:
        if existing is None:
            report.imported += 1
        elif existing.content_sha256 == incident.content_sha256:
            report.unchanged += 1
            return
        else:
            report.updated += 1
        if replayability is Replayability.REPLAYABLE:
            report.replayable += 1
        else:
            report.label_only += 1

    async def _embed(self, entries: Sequence[tuple[uuid.UUID, uuid.UUID, str]]) -> None:
        if self._embedder is None:
            return
        sendable: list[tuple[uuid.UUID, str]] = []
        for entry_id, service_id, signature in entries:
            if self._kill_switch.is_blocked(service_id):
                raise ImportStoppedError
            if self._redactor.find(signature):  # re-scan before the text leaves the process
                _log.error(
                    "imported memory entry not embedded: unredacted content in its signature",
                    extra={"memory_entry_id": str(entry_id)},
                )
                continue
            sendable.append((entry_id, signature))
        if not sendable:
            return
        try:
            reply = await bounded_embed(self._embedder, [s for _, s in sendable])
        except Exception as exc:  # noqa: BLE001 - the promotion run embeds what is left
            _log.warning("import embedding failed", extra={"error": type(exc).__name__})
            return
        if len(reply.vectors) != len(sendable):
            _log.warning("import embedding returned a wrong number of vectors")
            return
        now = self._clock.now()
        async with self._sessions.begin() as db:
            for (entry_id, _), vector in zip(sendable, reply.vectors, strict=True):
                await self._memory.set_embedding(db, entry_id, vector, reply.model_name, now)

    async def _finish(
        self,
        run: ClaimedImportRun,
        owner: str,
        outcome: ImportOutcome,
        manifest: Manifest | None,
        manifest_sha: str,
    ) -> None:
        counts: Mapping[str, Any] = outcome.counts
        flat: dict[str, int] = {
            k: int(v) for k, v in counts.items() if isinstance(v, int) and not isinstance(v, bool)
        }
        for kind, n in dict(counts.get("redactions") or {}).items():
            flat[f"redactions.{kind}"] = int(n)
        name = (
            f"{manifest.exported_by} {manifest.exported_at.isoformat()}"[:256]
            if manifest is not None
            else "-"
        )
        async with self._sessions.begin() as db:
            await self._store.finish(
                db,
                run.id,
                owner=owner,
                status=outcome.status,
                counts=counts,
                skipped=outcome.skipped,
                batch_id=outcome.batch_id,
                failure_reason=outcome.failure_reason,
                now=self._clock.now(),
            )
            await self._audit.append(
                db,
                AuditEvents.import_run(
                    run.started_by,
                    run.started_role,
                    ImportRunAudit(
                        run_id=run.id,
                        dry_run=run.dry_run,
                        manifest_name=name.strip() or "-",
                        manifest_sha256=manifest_sha,
                        schema_version=manifest.schema_version if manifest else "-",
                        counts=flat,
                    ),
                ),
            )
