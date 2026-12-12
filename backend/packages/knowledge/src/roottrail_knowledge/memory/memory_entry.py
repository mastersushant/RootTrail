"""Values of the incident-memory write path (data-model.md `IncidentMemoryEntry`, FR-032, FR-042).

`InvestigationContext` is what the store reads about one investigation (raw, as stored; the
builder redacts every text before it reaches an entry). `NewMemoryEntry` is one row to insert:
always `PENDING`, in the `OPEN` batch, without an embedding.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum, unique
from typing import Any, Final
from uuid import UUID

from roottrail_domain.model import (
    GradeVerdict,
    InvestigationStatus,
    MemoryEntryStatus,
    Outcome,
    RootCauseCategory,
    VerificationStatus,
)

MEMORY_ENTRY_CHANNEL: Final = "roottrail_memory_entry"
"""`NOTIFY` channel of a new memory entry; wakes the worker's memory-embedding task."""


@unique
class MemoryProvenance(StrEnum):
    """`IncidentMemoryEntry.provenance` (Principle V)."""

    INVESTIGATION_OUTCOME = "INVESTIGATION_OUTCOME"
    GRADED_INVESTIGATION = "GRADED_INVESTIGATION"
    IMPORTED = "IMPORTED"


@dataclass(frozen=True, slots=True)
class AlertRow:
    """One alert of the investigation (raw labels and annotations)."""

    name: str
    labels: Mapping[str, str] = field(default_factory=dict[str, str])
    annotations: Mapping[str, str] = field(default_factory=dict[str, str])
    primary: bool = False


@dataclass(frozen=True, slots=True)
class HypothesisRow:
    """One hypothesis of the investigation's latest RCA version."""

    rank: int
    claim: str
    category: RootCauseCategory
    score: Decimal
    verifier_verdict: str
    cited_labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EvidenceRow:
    """One evidence item cited by the latest RCA (status `OK`, no suspected injection)."""

    label: str
    source_kind: str
    summary: str


@dataclass(frozen=True, slots=True)
class InvestigationContext:
    """What a memory entry is built from (read in the writing transaction)."""

    investigation_id: UUID
    service_id: UUID
    service_key: str
    status: InvestigationStatus
    outcome: Outcome | None
    verification_status: VerificationStatus | None
    occurred_at: datetime
    alerts: Sequence[AlertRow] = ()
    hypotheses: Sequence[HypothesisRow] = ()
    evidence: Sequence[EvidenceRow] = ()


@dataclass(frozen=True, slots=True)
class PreviousEntry:
    """The newest live (`PENDING` or `ACTIVE`) entry of an investigation."""

    id: UUID
    provenance: MemoryProvenance
    status: MemoryEntryStatus
    postmortem_url: str | None = None
    postmortem_text: str | None = None


@dataclass(frozen=True, slots=True)
class GradedMemoryInput:
    """A recorded verdict grade, texts already redacted by the grading service (FR-028, FR-043)."""

    investigation_id: UUID
    grade_id: UUID
    verdict: GradeVerdict
    actual_root_cause: str | None = None
    actual_category: RootCauseCategory | None = None
    postmortem_url: str | None = None
    postmortem_text: str | None = None


@dataclass(frozen=True, slots=True)
class NewMemoryEntry:
    """One `incident_memory_entry` row to insert (`PENDING`, no embedding)."""

    id: UUID
    provenance: MemoryProvenance
    investigation_id: UUID
    service_id: UUID
    occurred_at: datetime
    investigation_status: InvestigationStatus
    outcome: Outcome | None
    verification_status: VerificationStatus | None
    alert_pattern: Mapping[str, Any]
    symptoms: str | None
    evidence_summary: str | None
    hypotheses: Sequence[Any]
    signature_text: str
    source_ref: str
    promotion_batch_id: UUID
    created_at: datetime
    root_cause: str | None = None
    root_cause_category: RootCauseCategory | None = None
    grade_verdict: GradeVerdict | None = None
    postmortem_url: str | None = None
    postmortem_text: str | None = None
    supersedes_entry_id: UUID | None = None
    status: MemoryEntryStatus = MemoryEntryStatus.PENDING

    def __post_init__(self) -> None:
        if self.status is not MemoryEntryStatus.PENDING:
            msg = "a memory entry is always created PENDING (FR-042)"
            raise ValueError(msg)
        if self.provenance is MemoryProvenance.INVESTIGATION_OUTCOME and (
            self.root_cause is not None
            or self.postmortem_url is not None
            or self.postmortem_text is not None
        ):
            msg = "an INVESTIGATION_OUTCOME entry has no root cause and no postmortem"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class PendingEmbedding:
    """A `PENDING` `GRADED_INVESTIGATION` entry still without an embedding."""

    id: UUID
    service_id: UUID
    signature_text: str
