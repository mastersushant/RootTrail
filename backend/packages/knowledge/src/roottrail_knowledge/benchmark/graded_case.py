"""The graded-case values and the store port of `GradedCaseBuilder` (T175a)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import InvestigationStatus, RootCauseCategory, VerificationStatus

__all__ = ["EVIDENCE_FIXTURE_FORMAT", "GradedCase", "GradedCaseStore", "GradedSource"]

EVIDENCE_FIXTURE_FORMAT: Final = "roottrail.evidence-fixture.v1"
"""`BenchmarkCase.evidence_fixture` = `{format, investigationId?, items: [recorded responses]}`."""


@dataclass(frozen=True, slots=True)
class GradedSource:
    """What the builder reads about a graded investigation (redacted rows only)."""

    investigation_id: UUID
    service_key: str
    status: InvestigationStatus
    verification_status: VerificationStatus | None
    first_alert_at: datetime
    alerts: Sequence[Mapping[str, Any]] = ()
    evidence: Sequence[Mapping[str, Any]] = ()
    top_claim: str | None = None
    top_category: RootCauseCategory | None = None


@dataclass(frozen=True, slots=True)
class GradedCase:
    """The `benchmark_case` row written for a graded investigation."""

    investigation_id: UUID
    service_key: str
    alert_fixture: Mapping[str, Any]
    evidence_fixture: Mapping[str, Any]
    label_root_cause: str | None
    label_category: RootCauseCategory | None
    updated_at: datetime
    grade_id: UUID = field(compare=False)


class GradedCaseStore(Protocol):
    async def graded_source(
        self, session: AsyncSession, investigation_id: UUID
    ) -> GradedSource | None: ...

    async def upsert_case(self, session: AsyncSession, case: GradedCase) -> UUID:
        """Insert the investigation's case or update its fixtures and label; returns its id."""
        ...
