"""Channel-agnostic RCA message and receipts (contracts/chat-delivery-spi.md, FR-021).

All text fields are already redacted by the investigation pipeline; adapters render them as
untrusted text (mentions neutralised, length capped).
"""

import uuid
from enum import StrEnum
from typing import Annotated

from pydantic import AnyUrl, BaseModel, ConfigDict, Field

from roottrail_domain.model import (
    ConfidenceBand,
    ExhaustedLimit,
    Outcome,
    PostingMode,
    VerificationStatus,
    VerifierVerdict,
)

__all__ = [
    "AlertLine",
    "ChannelRef",
    "DeliveryReceipt",
    "EvidenceLink",
    "FrozenModel",
    "HypothesisLine",
    "InteractiveAction",
    "RcaMessage",
    "SimilarIncidentLine",
    "UserRef",
]


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ChannelRef(FrozenModel):
    """A platform channel, tied to the service (and investigation) the write is for.

    The service id lets the adapter's write guard check the channel against the service's
    configured channels and the kill switch (FR-006)."""

    id: str = Field(min_length=1, max_length=200)
    service_id: uuid.UUID
    investigation_id: uuid.UUID | None = None


class UserRef(FrozenModel):
    """A platform user (the investigation's resolver, for grade reminders, FR-029)."""

    id: str = Field(min_length=1, max_length=200)
    service_id: uuid.UUID
    investigation_id: uuid.UUID | None = None


class DeliveryReceipt(FrozenModel):
    """Where a message was posted; ``update`` and ``reply`` address it (D2)."""

    platform: str
    channel: ChannelRef
    post_id: str = Field(min_length=1)
    root_id: str | None = None
    """Thread root, for replies."""


class InteractiveAction(StrEnum):
    ACKNOWLEDGE = "ACKNOWLEDGE"
    GRADE_CORRECT = "GRADE_CORRECT"
    GRADE_PARTIAL = "GRADE_PARTIAL"
    GRADE_WRONG = "GRADE_WRONG"
    USEFUL = "USEFUL"
    NOT_USEFUL = "NOT_USEFUL"


class AlertLine(FrozenModel):
    name: str = Field(min_length=1)
    severity: str = Field(min_length=1)


class HypothesisLine(FrozenModel):
    rank: int = Field(ge=1, le=5)
    claim: str = Field(min_length=1)
    confidence_band: ConfidenceBand
    score: float = Field(ge=0.0, le=1.0)
    verifier_verdict: VerifierVerdict
    evidence_labels: tuple[str, ...] = ()


class EvidenceLink(FrozenModel):
    label: str = Field(pattern=r"^E[1-9][0-9]*$")
    title: str = Field(min_length=1)
    url: AnyUrl | None = None


class SimilarIncidentLine(FrozenModel):
    reference: str = Field(min_length=1)
    """``INC-1234`` or the investigation's short id."""
    provenance: str
    """``imported`` or ``graded``."""
    occurred: str
    """Month of occurrence, ``2026-03``."""
    matched: tuple[str, ...] = ()
    postmortem_url: AnyUrl | None = None
    url: AnyUrl | None = None
    """The original record (import) or the past investigation; stored, never fetched."""
    contradicted: bool = False
    """Current evidence contradicts the past cause (US6-2: the mismatch is noted)."""


class RcaMessage(FrozenModel):
    investigation_id: uuid.UUID
    service_key: str
    mode: PostingMode
    alerts: tuple[AlertLine, ...] = Field(min_length=1)
    outcome: Outcome
    top_hypotheses: Annotated[tuple[HypothesisLine, ...], Field(max_length=3)] = ()
    key_evidence: tuple[EvidenceLink, ...] = ()
    next_steps: tuple[str, ...] = ()
    similar: tuple[SimilarIncidentLine, ...] = ()
    limitations: tuple[str, ...] = ()
    verification: VerificationStatus
    investigation_url: AnyUrl
    actions: tuple[InteractiveAction, ...] = ()
    exhausted_limit: ExhaustedLimit | None = None
    """The budget limit a ``PARTIAL_BUDGET`` outcome ran into."""
