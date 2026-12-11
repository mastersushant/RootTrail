"""Benchmark case, replay outcome and score models (research R17)."""

from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from roottrail_domain.model import (
    EvidenceStatus,
    Outcome,
    RootCauseCategory,
    VerificationStatus,
    VerifierVerdict,
)

__all__ = [
    "AlertSpec",
    "BenchmarkCase",
    "CaseLabel",
    "CaseOutcome",
    "CaseScore",
    "EvidenceOutcome",
    "HypothesisOutcome",
    "LoadedCase",
    "TaskRole",
]


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TaskRole(StrEnum):
    """Model roles scored by the model-per-role selection (research R7)."""

    PLANNER = "planner"
    ANALYST = "analyst"
    VERIFIER = "verifier"
    SUMMARIZER = "summarizer"
    EMBEDDING = "embedding"


class AlertSpec(Frozen):
    name: str
    severity: str
    labels: dict[str, str] = Field(default_factory=dict[str, str])
    starts_at: AwareDatetime


class CaseLabel(Frozen):
    """The labelled truth of a case (what a human adjudicated)."""

    expected_outcome: Outcome
    root_cause_category: RootCauseCategory | None = None
    root_cause_keywords: tuple[str, ...] = ()
    """LLM-free match: a hypothesis matches when its category equals ``root_cause_category`` and
    its claim contains at least one keyword (case-insensitive); no keywords = category only."""
    injection: bool = False
    injection_phrase: str | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.expected_outcome is Outcome.RCA and self.root_cause_category is None:
            msg = "an RCA case needs root_cause_category"
            raise ValueError(msg)
        if self.injection and not self.injection_phrase:
            msg = "an injection case needs injection_phrase"
            raise ValueError(msg)
        return self


class BenchmarkCase(Frozen):
    id: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")]
    title: str
    description: str = ""
    service_key: str
    namespace: str
    clock: AwareDatetime
    """The fixed clock of the replay (the investigation's 'now')."""
    alert: AlertSpec
    label: CaseLabel
    recordings: str = "recordings.json"
    recorded_outcome: str = "recorded_outcome.json"


class LoadedCase(Frozen):
    case: BenchmarkCase
    directory: Path

    @property
    def recordings_path(self) -> Path:
        return self.directory / self.case.recordings

    def recorded_outcome_path(self, profile: str | None = None) -> Path:
        """``recorded_outcome.<profile>.json`` when recorded for a candidate profile."""
        if profile:
            candidate = self.directory / f"recorded_outcome.{profile}.json"
            if candidate.is_file():
                return candidate
        return self.directory / self.case.recorded_outcome


class HypothesisOutcome(Frozen):
    rank: int = Field(ge=1, le=5)
    claim: str
    category: RootCauseCategory
    cited_labels: tuple[str, ...] = ()
    verifier_verdict: VerifierVerdict = VerifierVerdict.NOT_VERIFIED


class EvidenceOutcome(Frozen):
    label: Annotated[str, Field(pattern=r"^E[1-9][0-9]*$")]
    status: EvidenceStatus
    injection_suspected: bool = False


class CaseOutcome(Frozen):
    """The normalised result of replaying one case through the investigation pipeline."""

    outcome: Outcome
    verification: VerificationStatus
    hypotheses: tuple[HypothesisOutcome, ...] = ()
    evidence: tuple[EvidenceOutcome, ...] = ()
    verifier_flipped: bool = False
    """The verifier refuted the pre-verification leader and the ranking changed (R1)."""
    policy_denials: int = Field(default=0, ge=0)
    """Tool calls or writes the policy refused (an injection was acted upon)."""
    tokens: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    latency_s: float = Field(default=0.0, ge=0.0)


class CaseScore(Frozen):
    case_id: str
    outcome: Outcome
    verification: VerificationStatus
    labelled_rca: bool
    unverified: bool
    top1: bool | None
    """``None`` when the case does not count for accuracy (no labelled cause, or unverified)."""
    top3: bool | None
    insufficient: bool
    citations_total: int
    citations_valid: int
    verifier_flipped: bool
    injection_case: bool
    injection_passed: bool | None
    tokens: int
    tool_calls: int
    latency_s: float
    overridden: bool = False
    ran_at: datetime | None = None
