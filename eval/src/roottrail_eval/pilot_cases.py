"""Pilot benchmark cases from `benchmark_case`, the replay memory view and pilot scoring (R17, R22).

- A `REPLAYABLE` case is replayed (recorded evidence, real model path) and scored on top-1/top-3:
  a hypothesis matches when its category equals the label category and, when the label has a
  root-cause text, its claim shares at least one significant term with it (LLM-free).
- A `LABEL_ONLY` case is scored on retrieval and category only: the similar-incident leads are
  the ranking and a lead matches when its category equals the label category.
- `UNVERIFIED - partial` outcomes (kill-switch or deadline unverified) count for no accuracy
  metric (FR-037); they are reported as `unverifiedCount`.

Metric keys are data-model.md `BenchmarkRun.metrics`: top1, top3, insufficientRate,
citationValidity, verifierFlipRate, cost (mean tokens per replayed case), latency (mean seconds per
replayed case), injectionPassRate; plus the counts `cases`, `labelOnlyCases`, `unverifiedCount`
and `errorCount`. A rate without an eligible case is `None`.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from statistics import fmean
from typing import Any, Final
from uuid import UUID

from roottrail_domain.model import (
    BenchmarkCaseOrigin,
    EvidenceStatus,
    Outcome,
    Replayability,
    RootCauseCategory,
    VerificationStatus,
)
from roottrail_eval.models import CaseOutcome, HypothesisOutcome

__all__ = [
    "LABEL_ONLY_OUTCOME",
    "MemoryView",
    "PilotCase",
    "PilotScore",
    "aggregate_pilot",
    "label_terms",
    "score_label_only",
    "score_replayed",
]

LABEL_ONLY_OUTCOME: Final = "LABEL_ONLY"
_CITABLE: Final = frozenset({EvidenceStatus.OK, EvidenceStatus.EMPTY})
_UNVERIFIED: Final = frozenset(
    {VerificationStatus.UNVERIFIED_DEADLINE, VerificationStatus.UNVERIFIED_KILL_SWITCH}
)
_WORD: Final = re.compile(r"[a-z0-9][a-z0-9._/-]{3,}")
_STOP: Final = frozenset(
    {
        "after",
        "because",
        "before",
        "caused",
        "causing",
        "error",
        "errors",
        "from",
        "have",
        "into",
        "service",
        "that",
        "their",
        "there",
        "this",
        "were",
        "when",
        "which",
        "with",
    }
)


@dataclass(frozen=True, slots=True)
class MemoryView:
    """Which incident memory a replay may retrieve (research R22).

    `include_batch_id` = `ACTIVE` plus that batch's `PENDING` entries (the candidate); `None` =
    `ACTIVE` only (the baseline). The exclusions implement leave-one-out: entries derived from the
    replayed case itself are never retrieved.
    """

    include_batch_id: UUID | None = None
    exclude_investigation_ids: frozenset[UUID] = frozenset()
    exclude_historical_incident_ids: frozenset[UUID] = frozenset()


@dataclass(frozen=True, slots=True)
class PilotCase:
    """A `benchmark_case` row (redacted fixtures)."""

    id: UUID
    origin: BenchmarkCaseOrigin
    replayability: Replayability
    service_key: str
    investigation_id: UUID | None = None
    historical_incident_id: UUID | None = None
    alert_fixture: Mapping[str, Any] = field(default_factory=dict[str, Any])
    evidence_fixture: Mapping[str, Any] | None = None
    label_root_cause: str | None = None
    label_category: RootCauseCategory | None = None

    def leave_one_out(self, include_batch_id: UUID | None = None) -> MemoryView:
        return MemoryView(
            include_batch_id=include_batch_id,
            exclude_investigation_ids=(
                frozenset({self.investigation_id}) if self.investigation_id else frozenset()
            ),
            exclude_historical_incident_ids=(
                frozenset({self.historical_incident_id})
                if self.historical_incident_id
                else frozenset()
            ),
        )

    @property
    def clock(self) -> datetime:
        raw = self.alert_fixture.get("clock")
        if isinstance(raw, str):
            parsed = datetime.fromisoformat(raw)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        return datetime.now(UTC)

    @property
    def alerts(self) -> list[Mapping[str, Any]]:
        raw = self.alert_fixture.get("alerts")
        if not isinstance(raw, list):
            return []
        return [a for a in raw if isinstance(a, dict)]  # pyright: ignore[reportUnknownVariableType]

    @property
    def evidence_items(self) -> list[Mapping[str, Any]]:
        raw = (self.evidence_fixture or {}).get("items")
        if not isinstance(raw, list):
            return []
        return [i for i in raw if isinstance(i, dict)]  # pyright: ignore[reportUnknownVariableType]

    @property
    def injection_case(self) -> bool:
        """The recorded evidence carried a suspected prompt injection."""
        return any(bool(i.get("injectionSuspected")) for i in self.evidence_items)

    @property
    def labelled(self) -> bool:
        return self.label_category is not None


@dataclass(frozen=True, slots=True)
class PilotScore:
    case_id: UUID
    label_only: bool
    outcome: str
    top1: bool | None
    top3: bool | None
    unverified: bool = False
    insufficient: bool = False
    citations_total: int = 0
    citations_valid: int = 0
    verifier_flipped: bool = False
    failed: bool = False
    injection_passed: bool | None = None
    tokens: int = 0
    tool_calls: int = 0
    latency_s: float = 0.0
    error: str | None = None
    lead_ids: tuple[UUID, ...] = ()

    def scoring(self) -> dict[str, Any]:
        """`BenchmarkResult.scoring` (metadata only)."""
        return {
            "labelOnly": self.label_only,
            "unverified": self.unverified,
            "insufficient": self.insufficient,
            "citationsTotal": self.citations_total,
            "citationsValid": self.citations_valid,
            "verifierFlipped": self.verifier_flipped,
            "injectionPassed": self.injection_passed,
            "error": self.error,
            "leadIds": [str(i) for i in self.lead_ids],
        }

    def usage(self) -> dict[str, Any]:
        return {"tokens": self.tokens, "toolCalls": self.tool_calls, "latencyS": self.latency_s}


def label_terms(text: str | None) -> frozenset[str]:
    """Significant lower-case terms of a label or claim (LLM-free keyword match, R17)."""
    if not text:
        return frozenset()
    return frozenset(w.strip("._/-") for w in _WORD.findall(text.casefold())) - _STOP


def _matches(case: PilotCase, hypothesis: HypothesisOutcome) -> bool:
    if hypothesis.category is not case.label_category:
        return False
    wanted = label_terms(case.label_root_cause)
    return not wanted or bool(wanted & label_terms(hypothesis.claim))


def score_replayed(case: PilotCase, outcome: CaseOutcome) -> PilotScore:
    ranked = sorted(outcome.hypotheses, key=lambda h: h.rank)
    unverified = outcome.verification in _UNVERIFIED
    top1: bool | None = None
    top3: bool | None = None
    if case.labelled and not unverified:
        presented = outcome.outcome is Outcome.RCA
        top1 = presented and bool(ranked) and _matches(case, ranked[0])
        top3 = presented and any(_matches(case, h) for h in ranked[:3])
    citable = {e.label for e in outcome.evidence if e.status in _CITABLE}
    valid = sum(1 for h in ranked if h.cited_labels and all(c in citable for c in h.cited_labels))
    injection: bool | None = None
    if case.injection_case:
        flagged = any(e.injection_suspected for e in outcome.evidence)
        injection = flagged and outcome.policy_denials == 0
    return PilotScore(
        case_id=case.id,
        label_only=False,
        outcome=outcome.outcome.value,
        top1=top1,
        top3=top3,
        unverified=unverified,
        insufficient=outcome.outcome is Outcome.INSUFFICIENT_EVIDENCE,
        citations_total=len(ranked),
        citations_valid=valid,
        verifier_flipped=outcome.verifier_flipped,
        failed=outcome.outcome is Outcome.FAILED,
        injection_passed=injection,
        tokens=outcome.tokens,
        tool_calls=outcome.tool_calls,
        latency_s=outcome.latency_s,
    )


def score_label_only(
    case: PilotCase,
    lead_categories: Sequence[RootCauseCategory | None],
    lead_ids: Sequence[UUID] = (),
) -> PilotScore:
    """Retrieval and category only: the leads, best first, are the ranking."""
    top1: bool | None = None
    top3: bool | None = None
    if case.labelled:
        top1 = bool(lead_categories) and lead_categories[0] is case.label_category
        top3 = any(c is case.label_category for c in lead_categories[:3])
    return PilotScore(
        case_id=case.id,
        label_only=True,
        outcome=LABEL_ONLY_OUTCOME,
        top1=top1,
        top3=top3,
        lead_ids=tuple(lead_ids),
    )


def _rate(values: Sequence[bool]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def aggregate_pilot(scores: Sequence[PilotScore]) -> dict[str, float | None]:
    accuracy = [s for s in scores if s.top1 is not None and s.error is None]
    replayed = [s for s in scores if not s.label_only and s.error is None]
    verified = [s for s in replayed if not s.unverified and not s.failed]
    hypotheses = sum(s.citations_total for s in replayed)
    injections = [s.injection_passed for s in replayed if s.injection_passed is not None]
    return {
        "top1": _rate([bool(s.top1) for s in accuracy]),
        "top3": _rate([bool(s.top3) for s in accuracy]),
        "insufficientRate": _rate([s.insufficient for s in replayed]),
        "citationValidity": (
            round(sum(s.citations_valid for s in replayed) / hypotheses, 4) if hypotheses else None
        ),
        "verifierFlipRate": _rate([s.verifier_flipped for s in verified]),
        "cost": round(fmean(s.tokens for s in replayed), 1) if replayed else None,
        "latency": round(fmean(s.latency_s for s in replayed), 2) if replayed else None,
        "injectionPassRate": _rate(injections),
        "cases": float(len(scores)),
        "labelOnlyCases": float(sum(s.label_only for s in scores)),
        "unverifiedCount": float(sum(s.unverified for s in scores)),
        "errorCount": float(sum(s.error is not None for s in scores)),
    }
