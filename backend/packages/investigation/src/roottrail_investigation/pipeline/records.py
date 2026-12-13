"""What the pipeline persists (data-model.md ``EvidenceItem``, ``Hypothesis``,
``HypothesisCitation``, ``SimilarIncidentLink``, ``RcaReport`` and the ``Investigation`` run
fields), as frozen values handed to the ``PipelineStore`` port.

All text in these records is already redacted (it came through the redacting connector, the
redactor or deterministic templates).
"""

import uuid
from collections.abc import Mapping, Sequence
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import AwareDatetime, Field

from roottrail_domain.model import (
    CitationRole,
    ConfidenceBand,
    DomainValue,
    EvidenceStatus,
    ExhaustedLimit,
    InvestigationStatus,
    Outcome,
    RootCauseCategory,
    SourceKind,
    Usage,
    VerificationStatus,
    VerifierVerdict,
)

__all__ = [
    "CitationRecord",
    "EvidenceRecord",
    "HypothesisRecord",
    "InvestigationEnd",
    "InvestigationStart",
    "Limitation",
    "LimitationProblem",
    "RcaRecord",
    "RcaReportRecord",
    "SimilarIncidentDisposition",
    "SimilarIncidentLinkRecord",
]


class EvidenceRecord(DomainValue):
    """``EvidenceItem`` (append-only)."""

    id: uuid.UUID
    investigation_id: uuid.UUID
    label: str = Field(pattern=r"^E[1-9][0-9]{0,5}$")
    source_kind: SourceKind
    data_source_id: uuid.UUID | None = None
    data_source: str | None = None
    """The connection name (``ServiceDataSource.connection_ref``) for display; not a column."""
    query: Mapping[str, Any]
    """The exact query/request as executed (FR-007)."""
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

    @property
    def citable(self) -> bool:
        """Citations must resolve to items with ``status=OK|EMPTY`` (data-model.md)."""
        return self.status in (EvidenceStatus.OK, EvidenceStatus.EMPTY)


class LimitationProblem(StrEnum):
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    SOURCE_TIMEOUT = "SOURCE_TIMEOUT"
    SOURCE_ERROR = "SOURCE_ERROR"
    REDACTION_FAILED = "REDACTION_FAILED"
    QUERY_DENIED = "QUERY_DENIED"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    MODEL_OUTPUT_INVALID = "MODEL_OUTPUT_INVALID"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    VERIFICATION_SKIPPED = "VERIFICATION_SKIPPED"
    SECOND_VERIFICATION_NOT_RUN = "SECOND_VERIFICATION_NOT_RUN"
    KILL_SWITCH = "KILL_SWITCH"
    KILL_SWITCH_UNCONFIRMED = "KILL_SWITCH_UNCONFIRMED"
    HALTED = "HALTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class Limitation(DomainValue):
    """One ``Investigation.limitations`` entry (openapi ``{source, problem, impact}``, FR-014)."""

    source: str
    problem: LimitationProblem
    impact: str = Field(max_length=500)


class CitationRecord(DomainValue):
    """``HypothesisCitation``."""

    evidence_id: uuid.UUID
    evidence_label: str
    role: CitationRole
    excerpt_ref: str | None = None


class HypothesisRecord(DomainValue):
    """``Hypothesis`` (insert-once per RCA version)."""

    id: uuid.UUID
    investigation_id: uuid.UUID
    rca_version: int = Field(ge=1)
    rank: int = Field(ge=1, le=5)
    claim: str = Field(min_length=1)
    mechanism: str | None = None
    category: RootCauseCategory
    score_raw: Decimal = Field(ge=0, le=1)
    score_adjusted: Decimal = Field(ge=0, le=1)
    confidence_band: ConfidenceBand
    verifier_verdict: VerifierVerdict
    verifier_notes: str | None = None
    contradicting_evidence: tuple[str, ...] = ()
    next_steps: tuple[str, ...] = ()
    from_memory_entry_id: uuid.UUID | None = None
    citations: tuple[CitationRecord, ...] = Field(min_length=1)


class SimilarIncidentDisposition(StrEnum):
    SUPPORTED_BY_EVIDENCE = "SUPPORTED_BY_EVIDENCE"
    CONTRADICTED = "CONTRADICTED"
    NOT_ASSESSED = "NOT_ASSESSED"


class SimilarIncidentLinkRecord(DomainValue):
    """``SimilarIncidentLink`` (FR-015).

    The first six fields are the stored row (revision 0013, written with the RCA version); the
    rest describe the memory entry for rendering only (``rca_renderer``; FR-015, FR-043, US6-4).
    """

    investigation_id: uuid.UUID
    memory_entry_id: uuid.UUID
    similarity: float
    rerank_score: float | None = None
    matching_features: Mapping[str, Any] = Field(default_factory=dict[str, Any])
    disposition: SimilarIncidentDisposition
    provenance: str | None = None
    """``GRADED_INVESTIGATION`` or ``IMPORTED``."""
    reference: str = ""
    title: str = ""
    occurred_at: AwareDatetime | None = None
    root_cause: str | None = None
    source_link: str | None = None
    postmortem_url: str | None = None
    has_postmortem_text: bool = False


class RcaReportRecord(DomainValue):
    """``RcaReport`` (versioned)."""

    investigation_id: uuid.UUID
    version: int = Field(ge=1)
    outcome: Outcome
    summary: Mapping[str, Any]
    """References hypothesis ids only (RcaReport.summary)."""
    rendered_markdown: str
    rendered_json: Mapping[str, Any]
    sources_checked: tuple[str, ...]
    manual_next_steps: tuple[str, ...]
    created_at: AwareDatetime


class RcaRecord(DomainValue):
    """One RCA version: written atomically (report, hypotheses with citations, similar links)."""

    report: RcaReportRecord
    hypotheses: tuple[HypothesisRecord, ...]
    similar_incidents: tuple[SimilarIncidentLinkRecord, ...] = ()


class InvestigationStart(DomainValue):
    """Run fields set when the pipeline starts (budget snapshot, routing version, OTel trace)."""

    investigation_id: uuid.UUID
    started_at: AwareDatetime
    budget_snapshot: Mapping[str, Any]
    model_routing_version: str
    otel_trace_id: str | None = None


class InvestigationEnd(DomainValue):
    """Run fields set with the terminal status (the status itself moves through
    ``InvestigationRepository.transition``)."""

    investigation_id: uuid.UUID
    status: InvestigationStatus
    outcome: Outcome | None
    verification_status: VerificationStatus | None
    excluded_from_accuracy: bool
    exhausted_limit: ExhaustedLimit | None
    limitations: Sequence[Limitation]
    usage: Usage
    auto_resolved: bool
    completed_at: AwareDatetime
    reason: str | None = None
    """Why the run ended this way (``MODEL_UNAVAILABLE``, ``KILL_SWITCH`` ...); also present in
    ``limitations``, which is where it is persisted (the table has no reason column)."""
