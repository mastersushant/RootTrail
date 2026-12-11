"""Append-only ``evidence_item`` store (research R10, R21 contract 4, FR-007).

Only ``roottrail_safety.trace`` writes the trace tables; the pipeline's ``PipelineStore`` (wired in
``roottrail_app``) hands its evidence rows to this store. Every text field is already redacted (it
came through the ``RedactingConnector`` or the pipeline's redactor); the store adds no content.

``(investigation_id, label)`` is unique per partition only (the table is partitioned on
``created_at``), so the append locks the investigation row and refuses a label that already exists
for the investigation in any partition.
"""

import json
import uuid
from collections.abc import Mapping
from typing import Any, Final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import EvidenceStatus, SourceKind
from roottrail_safety.trace.trace_step_store import TraceWriteError

__all__ = ["EvidenceItemRow", "EvidenceItemStore"]

_LOCK_INVESTIGATION: Final = text(
    "SELECT id FROM roottrail.investigation WHERE id = :id FOR UPDATE"
)
_LABEL_TAKEN: Final = text(
    "SELECT 1 FROM roottrail.evidence_item WHERE investigation_id = :id AND label = :label"
)
_INSERT: Final = text(
    "INSERT INTO roottrail.evidence_item (id, investigation_id, label, source_kind, "
    "data_source_id, query, time_from, time_to, status, result_summary, result_body, "
    "result_sha256, source_link, redaction_counts, injection_suspected, created_at) VALUES ("
    ":id, :investigation_id, :label, :source_kind, :data_source_id, CAST(:query AS jsonb), "
    ":time_from, :time_to, :status, :result_summary, :result_body, :result_sha256, "
    ":source_link, CAST(:redaction_counts AS jsonb), :injection_suspected, :created_at)"
)


class EvidenceItemRow(BaseModel):
    """One ``evidence_item`` row (data-model.md ``EvidenceItem``); all text already redacted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: uuid.UUID
    investigation_id: uuid.UUID
    label: str = Field(pattern=r"^E[1-9][0-9]{0,5}$")
    source_kind: SourceKind
    data_source_id: uuid.UUID | None = None
    query: Mapping[str, Any]
    time_from: AwareDatetime | None = None
    time_to: AwareDatetime | None = None
    status: EvidenceStatus
    result_summary: str = Field(default="", max_length=16_384)
    result_body: str | None = None
    result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    source_link: str | None = None
    redaction_counts: Mapping[str, int] = Field(default_factory=dict[str, int])
    injection_suspected: bool = False
    created_at: AwareDatetime


class EvidenceItemStore:
    async def append(self, session: AsyncSession, row: EvidenceItemRow) -> None:
        """Insert ``row`` inside the caller's open transaction on ``session``."""
        if not session.in_transaction():
            msg = "evidence items are appended inside an explicit transaction"
            raise TraceWriteError(msg)
        locked = await session.execute(_LOCK_INVESTIGATION, {"id": row.investigation_id})
        if locked.first() is None:
            msg = "unknown investigation"
            raise TraceWriteError(msg)
        taken = await session.execute(
            _LABEL_TAKEN, {"id": row.investigation_id, "label": row.label}
        )
        if taken.first() is not None:
            msg = f"evidence label {row.label} already exists for the investigation"
            raise TraceWriteError(msg)
        await session.execute(
            _INSERT,
            {
                "id": row.id,
                "investigation_id": row.investigation_id,
                "label": row.label,
                "source_kind": row.source_kind.value,
                "data_source_id": row.data_source_id,
                "query": json.dumps(
                    dict(row.query), sort_keys=True, ensure_ascii=False, default=str
                ),
                "time_from": row.time_from,
                "time_to": row.time_to,
                "status": row.status.value,
                "result_summary": row.result_summary,
                "result_body": row.result_body,
                "result_sha256": row.result_sha256,
                "source_link": row.source_link,
                "redaction_counts": json.dumps(dict(row.redaction_counts), sort_keys=True),
                "injection_suspected": row.injection_suspected,
                "created_at": row.created_at,
            },
        )
