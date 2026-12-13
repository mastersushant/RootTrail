"""Graded investigations become pilot benchmark cases (T175a; R17, plan risk 3, Principle IV).

On every verdict grade (create or change), inside the grading transaction, a graded investigation
whose evidence items are still stored becomes one `GRADED_INVESTIGATION` `REPLAYABLE`
`benchmark_case`:

- `evidence_fixture` = the investigation's recorded, already redacted connector responses
  (`evidence_item` rows; the redaction ran before they were stored, FR-009);
- `alert_fixture` = its alert group and the replay clock (first alert time);
- label = the latest grade: its actual cause and category, or, for a `CORRECT` verdict without an
  actual cause, the top-ranked hypothesis it confirmed.

Re-grading updates the label (one case per investigation, upserted). `UNVERIFIED - partial`
investigations (kill-switch or deadline unverified, FR-037) never label a case, and neither do
purged ones or ones without stored evidence. The copied fixture shares the evidence's 1-year
retention: the purge (T179) clears it and the case becomes `LABEL_ONLY` (FR-026, SC-011).

`GradedCaseBuilder` wraps the existing `GradedMemorySink` (`MemoryWriter`): the composition root
passes `GradedCaseBuilder(MemoryWriter(...), SqlGradedCaseStore(), clock)` as the grading
service's memory port, so the grade, its memory entry and its benchmark case commit or roll
back together.
"""

from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.clock import Clock
from roottrail_domain.model import (
    GradeVerdict,
    InvestigationStatus,
    RootCauseCategory,
    VerificationStatus,
)
from roottrail_knowledge.benchmark.graded_case import (
    EVIDENCE_FIXTURE_FORMAT,
    GradedCase,
    GradedCaseStore,
    GradedSource,
)
from roottrail_knowledge.grading.ports import GradedMemorySink, RedactedGrade

__all__ = ["GradedCaseBuilder", "SkipReason"]

_UNVERIFIED: Final = frozenset(
    {VerificationStatus.UNVERIFIED_KILL_SWITCH, VerificationStatus.UNVERIFIED_DEADLINE}
)


class SkipReason:
    UNKNOWN = "UNKNOWN_INVESTIGATION"
    PURGED = "PURGED"
    UNVERIFIED = "UNVERIFIED_PARTIAL"
    NO_EVIDENCE = "NO_STORED_EVIDENCE"
    NO_LABEL = "NO_LABEL"


class GradedCaseBuilder:
    """A `GradedMemorySink` decorator: the inner sink first, then the benchmark case."""

    def __init__(self, inner: GradedMemorySink, store: GradedCaseStore, clock: Clock) -> None:
        self._inner = inner
        self._store = store
        self._clock = clock

    @property
    def inner(self) -> GradedMemorySink:
        """The wrapped memory sink (`MemoryWriter`), which always runs first."""
        return self._inner

    async def grade_recorded(
        self, session: AsyncSession, investigation_id: UUID, grade: RedactedGrade
    ) -> None:
        await self._inner.grade_recorded(session, investigation_id, grade)
        if grade.verdict is None:  # usefulness-only rows say nothing about the cause
            return
        await self.build(session, investigation_id, grade)

    async def build(
        self, session: AsyncSession, investigation_id: UUID, grade: RedactedGrade
    ) -> UUID | str:
        """The case id written, or the `SkipReason` why none was."""
        source = await self._store.graded_source(session, investigation_id)
        if source is None:
            return SkipReason.UNKNOWN
        if source.status is InvestigationStatus.PURGED:
            return SkipReason.PURGED
        if source.verification_status in _UNVERIFIED:
            return SkipReason.UNVERIFIED
        if not source.evidence:
            return SkipReason.NO_EVIDENCE
        label_cause, label_category = _label(grade, source)
        if label_category is None and not label_cause:
            return SkipReason.NO_LABEL
        case = GradedCase(
            investigation_id=investigation_id,
            service_key=source.service_key,
            alert_fixture={
                "clock": source.first_alert_at.isoformat(),
                "alerts": [dict(a) for a in source.alerts],
            },
            evidence_fixture={
                "format": EVIDENCE_FIXTURE_FORMAT,
                "investigationId": str(investigation_id),
                "items": [dict(e) for e in source.evidence],
            },
            label_root_cause=label_cause,
            label_category=label_category,
            updated_at=self._clock.now(),
            grade_id=grade.id,
        )
        return await self._store.upsert_case(session, case)


def _label(
    grade: RedactedGrade, source: GradedSource
) -> tuple[str | None, RootCauseCategory | None]:
    if grade.verdict is GradeVerdict.CORRECT:
        cause = grade.actual_root_cause or source.top_claim
        return cause, grade.actual_category or source.top_category
    return grade.actual_root_cause, grade.actual_category
