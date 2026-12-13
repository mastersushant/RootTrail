"""SQL access of the incident-memory write path (revision 0009 `incident_memory_entry`).

Every method runs on the caller's connection, inside the caller's transaction: `MemoryWriter`
opens its own for an ended investigation and reuses the grading transaction for a grade. An insert
also sends `NOTIFY roottrail_memory_entry`, delivered at commit, which wakes the worker's
memory-embedding task. The store never updates entry content (the database grants `roottrail_app`
UPDATE on the status, promotion and embedding columns only).
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from roottrail_domain.model import (
    InvestigationStatus,
    MemoryEntryStatus,
    Outcome,
    RootCauseCategory,
    VerificationStatus,
)
from roottrail_knowledge.memory.memory_entry import (
    MEMORY_ENTRY_CHANNEL,
    AlertRow,
    EvidenceRow,
    HypothesisRow,
    InvestigationContext,
    MemoryProvenance,
    NewMemoryEntry,
    PendingEmbedding,
    PreviousEntry,
)

__all__ = ["MemoryStore", "NoOpenBatchError", "SqlMemoryStore", "SqlRunner"]

SqlRunner = AsyncConnection | AsyncSession
"""A connection or session of the caller's transaction."""

MAX_ALERTS: Final = 200
MAX_EVIDENCE: Final = 50

_OPEN_BATCH: Final = text(
    "SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN' FOR SHARE"
)
_LOCK: Final = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
_INVESTIGATION: Final = text(
    "SELECT i.id, i.service_id, s.key, i.status, i.outcome, i.verification_status, "
    "i.first_alert_at FROM roottrail.investigation i "
    "JOIN roottrail.service s ON s.id = i.service_id WHERE i.id = :id"
)
_ALERTS: Final = text(
    "SELECT name, labels, annotations, membership FROM roottrail.alert "
    "WHERE investigation_id = :id ORDER BY first_received_at, id LIMIT :limit"
)
# Both read the investigation's latest RCA version only.
_HYPOTHESES: Final = text(
    "SELECT h.rank, h.claim, h.category, h.score_adjusted, h.verifier_verdict, "
    "coalesce(array_agg(DISTINCT e.label) FILTER (WHERE e.label IS NOT NULL), '{}') AS labels "
    "FROM roottrail.hypothesis h "
    "LEFT JOIN roottrail.hypothesis_citation c "
    "ON c.hypothesis_id = h.id AND c.role = 'SUPPORTS' "
    "LEFT JOIN roottrail.evidence_item e "
    "ON e.id = c.evidence_id AND e.investigation_id = h.investigation_id "
    "WHERE h.investigation_id = :id AND h.rca_version = "
    "(SELECT max(rca_version) FROM roottrail.hypothesis WHERE investigation_id = :id) "
    "GROUP BY h.id ORDER BY h.rank"
)
_EVIDENCE: Final = text(
    "SELECT DISTINCT e.label, e.source_kind, e.result_summary FROM roottrail.evidence_item e "
    "JOIN roottrail.hypothesis_citation c ON c.evidence_id = e.id "
    "JOIN roottrail.hypothesis h ON h.id = c.hypothesis_id "
    "WHERE h.investigation_id = :id AND h.rca_version = "
    "(SELECT max(rca_version) FROM roottrail.hypothesis WHERE investigation_id = :id) "
    "AND e.investigation_id = :id AND e.status = 'OK' AND NOT e.injection_suspected "
    "AND e.result_summary IS NOT NULL LIMIT :limit"
)
_LIVE_ENTRIES: Final = text(
    "SELECT id, provenance, status, postmortem_url, postmortem_text "
    "FROM roottrail.incident_memory_entry "
    "WHERE investigation_id = :id AND status IN ('PENDING', 'ACTIVE') "
    "ORDER BY created_at DESC, (provenance = 'GRADED_INVESTIGATION') DESC, id DESC"
)
_INSERT: Final = text(
    "INSERT INTO roottrail.incident_memory_entry (id, provenance, investigation_status, outcome, "
    "verification_status, investigation_id, service_id, occurred_at, alert_pattern, symptoms, "
    "root_cause, root_cause_category, evidence_summary, source_ref, signature_text, "
    "postmortem_url, postmortem_text, hypotheses, grade_verdict, status, promotion_batch_id, "
    "supersedes_entry_id, created_at, updated_at) VALUES (:id, :provenance, "
    ":investigation_status, :outcome, :verification_status, :investigation_id, :service_id, "
    ":occurred_at, CAST(:alert_pattern AS jsonb), :symptoms, :root_cause, :root_cause_category, "
    ":evidence_summary, :source_ref, :signature_text, :postmortem_url, :postmortem_text, "
    "CAST(:hypotheses AS jsonb), :grade_verdict, :status, :promotion_batch_id, "
    ":supersedes_entry_id, :created_at, :created_at)"
)
_NOTIFY: Final = text("SELECT pg_notify(:channel, :payload)")
_UNEMBEDDED: Final = text(
    "SELECT id, service_id, signature_text FROM roottrail.incident_memory_entry "
    "WHERE status = 'PENDING' AND provenance = 'GRADED_INVESTIGATION' AND embedding IS NULL "
    "AND signature_text IS NOT NULL ORDER BY created_at, id LIMIT :limit"
)
_SET_EMBEDDING: Final = text(
    "UPDATE roottrail.incident_memory_entry SET embedding = CAST(:embedding AS vector), "
    "embedding_model = :model, updated_at = :now "
    "WHERE id = :id AND status = 'PENDING' AND embedding IS NULL"
)


class NoOpenBatchError(Exception):
    """No `OPEN` memory promotion batch exists (the schema guarantees one; fail loudly)."""


class MemoryStore(Protocol):
    """What `MemoryWriter` needs from the database."""

    async def open_batch_id(self, db: SqlRunner) -> UUID: ...

    async def lock_investigation(self, db: SqlRunner, investigation_id: UUID) -> None: ...

    async def investigation_context(
        self, db: SqlRunner, investigation_id: UUID
    ) -> InvestigationContext | None: ...

    async def live_entries(self, db: SqlRunner, investigation_id: UUID) -> Sequence[PreviousEntry]:
        """`PENDING` and `ACTIVE` entries of the investigation, newest first."""
        ...

    async def insert_entry(self, db: SqlRunner, entry: NewMemoryEntry) -> None: ...


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _str_map(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    items: Mapping[Any, Any] = value  # pyright: ignore[reportUnknownVariableType]
    return {str(k): str(v) for k, v in items.items() if v is not None}


def _vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


class SqlMemoryStore:
    """`MemoryStore` over `incident_memory_entry` and the investigation tables."""

    async def open_batch_id(self, db: SqlRunner) -> UUID:
        batch = (await db.execute(_OPEN_BATCH)).scalar_one_or_none()
        if batch is None:
            # The promotion run (T175b) may have closed the batch while this statement waited for
            # its row lock; its new OPEN batch is visible to the next statement's snapshot.
            batch = (await db.execute(_OPEN_BATCH)).scalar_one_or_none()
        if batch is None:
            msg = "no OPEN memory promotion batch"
            raise NoOpenBatchError(msg)
        return batch

    async def lock_investigation(self, db: SqlRunner, investigation_id: UUID) -> None:
        """Serialise memory writes per investigation until the transaction ends."""
        await db.execute(_LOCK, {"key": f"memory:{investigation_id}"})

    async def investigation_context(
        self, db: SqlRunner, investigation_id: UUID
    ) -> InvestigationContext | None:
        params = {"id": investigation_id}
        row = (await db.execute(_INVESTIGATION, params)).one_or_none()
        if row is None:
            return None
        alerts = [
            AlertRow(
                name=str(r.name),
                labels=_str_map(r.labels),
                annotations=_str_map(r.annotations),
                primary=r.membership == "PRIMARY",
            )
            for r in await db.execute(_ALERTS, {**params, "limit": MAX_ALERTS})
        ]
        hypotheses = [
            HypothesisRow(
                rank=int(r.rank),
                claim=str(r.claim),
                category=RootCauseCategory(r.category),
                score=Decimal(r.score_adjusted),
                verifier_verdict=str(r.verifier_verdict),
                cited_labels=tuple(str(label) for label in r.labels),
            )
            for r in await db.execute(_HYPOTHESES, params)
        ]
        evidence = [
            EvidenceRow(label=str(r.label), source_kind=str(r.source_kind), summary=str(r[2]))
            for r in await db.execute(_EVIDENCE, {**params, "limit": MAX_EVIDENCE})
        ]
        return InvestigationContext(
            investigation_id=row.id,
            service_id=row.service_id,
            service_key=str(row.key),
            status=InvestigationStatus(row.status),
            outcome=Outcome(row.outcome) if row.outcome is not None else None,
            verification_status=(
                VerificationStatus(row.verification_status)
                if row.verification_status is not None
                else None
            ),
            occurred_at=row.first_alert_at,
            alerts=alerts,
            hypotheses=hypotheses,
            evidence=evidence,
        )

    async def live_entries(self, db: SqlRunner, investigation_id: UUID) -> Sequence[PreviousEntry]:
        return [
            PreviousEntry(
                id=r.id,
                provenance=MemoryProvenance(r.provenance),
                status=MemoryEntryStatus(r.status),
                postmortem_url=r.postmortem_url,
                postmortem_text=r.postmortem_text,
            )
            for r in await db.execute(_LIVE_ENTRIES, {"id": investigation_id})
        ]

    async def insert_entry(self, db: SqlRunner, entry: NewMemoryEntry) -> None:
        await db.execute(
            _INSERT,
            {
                "id": entry.id,
                "provenance": entry.provenance.value,
                "investigation_status": entry.investigation_status.value,
                "outcome": entry.outcome.value if entry.outcome is not None else None,
                "verification_status": (
                    entry.verification_status.value
                    if entry.verification_status is not None
                    else None
                ),
                "investigation_id": entry.investigation_id,
                "service_id": entry.service_id,
                "occurred_at": entry.occurred_at,
                "alert_pattern": _json(dict(entry.alert_pattern)),
                "symptoms": entry.symptoms,
                "root_cause": entry.root_cause,
                "root_cause_category": (
                    entry.root_cause_category.value
                    if entry.root_cause_category is not None
                    else None
                ),
                "evidence_summary": entry.evidence_summary,
                "source_ref": entry.source_ref,
                "signature_text": entry.signature_text,
                "postmortem_url": entry.postmortem_url,
                "postmortem_text": entry.postmortem_text,
                "hypotheses": _json(list(entry.hypotheses)),
                "grade_verdict": (
                    entry.grade_verdict.value if entry.grade_verdict is not None else None
                ),
                "status": entry.status.value,
                "promotion_batch_id": entry.promotion_batch_id,
                "supersedes_entry_id": entry.supersedes_entry_id,
                "created_at": entry.created_at,
            },
        )
        await db.execute(_NOTIFY, {"channel": MEMORY_ENTRY_CHANNEL, "payload": str(entry.id)})

    # -- memory-embedding task -----------------------------------------------------------------

    async def unembedded(self, db: SqlRunner, limit: int) -> Sequence[PendingEmbedding]:
        """`PENDING` `GRADED_INVESTIGATION` entries without an embedding, oldest first."""
        return [
            PendingEmbedding(id=r.id, service_id=r.service_id, signature_text=r.signature_text)
            for r in await db.execute(_UNEMBEDDED, {"limit": limit})
        ]

    async def set_embedding(
        self, db: SqlRunner, entry_id: UUID, vector: Sequence[float], model: str, now: datetime
    ) -> bool:
        """Store the vector unless the entry left `PENDING` or was embedded meanwhile."""
        result = await db.execute(
            _SET_EMBEDDING,
            {"id": entry_id, "embedding": _vector_literal(vector), "model": model, "now": now},
        )
        return bool(getattr(result, "rowcount", 0))
