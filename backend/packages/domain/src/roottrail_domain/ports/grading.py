"""Grading and accuracy ports (`roottrail_knowledge.grading` and `.kpi`)."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from roottrail_domain.model import Caller, GradeSubmission, ShadowAccuracy


class GradeRecorder(Protocol):
    """Records a grade or usefulness rating (FR-028, FR-030, FR-040, FR-043).

    Raises `AccessDeniedError` unless the caller may grade the investigation's service, and
    `NotFoundError` for an unknown investigation. Returns the new `Grade.id`.
    """

    async def record(self, submission: GradeSubmission, caller: Caller) -> UUID: ...


class ShadowAccuracySource(Protocol):
    """Top-1 accuracy of a service's graded shadow-mode RCAs for the assist gate (FR-044, T144a).

    Same definition as the published KPI (FR-031): latest verdict per investigation, RCAs
    delivered in `SHADOW` within the look-back, `excluded_from_accuracy` rows skipped.
    """

    async def shadow_accuracy(
        self, service_id: UUID, lookback_days: int, as_of: datetime
    ) -> ShadowAccuracy: ...
