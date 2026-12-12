"""The memory side of a grade (FR-032, FR-042, FR-043).

`GradeService` calls a `GradedMemorySink` inside the grading transaction for every new grade row
that carries a verdict (usefulness-only rows are not passed: they say nothing about the cause).
`roottrail_knowledge.memory.memory_writer.MemoryWriter` implements it (T141): it writes a
superseding `PENDING` `GRADED_INVESTIGATION` memory entry, without an embedding (the API has no
model access, plan P15), on the same `session`, so the grade and its memory entry commit or roll
back together.

Every text field of `RedactedGrade` already passed the redaction pipeline (FR-009); the postmortem
link is stored, never fetched (FR-043).
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import GradeChannel, GradeVerdict, RootCauseCategory, Usefulness

__all__ = ["GradedMemorySink", "NoOpGradedMemorySink", "RedactedGrade"]


@dataclass(frozen=True, slots=True)
class RedactedGrade:
    """A stored `grade` row (data-model.md Grade); text fields are redacted."""

    id: UUID
    investigation_id: UUID
    service_id: UUID
    verdict: GradeVerdict | None
    """Null only on a usefulness-only row (never passed to `GradedMemorySink`)."""
    actual_root_cause: str | None
    actual_category: RootCauseCategory | None
    usefulness: Usefulness | None
    grader: str
    """The authenticated SSO subject of the grader."""
    channel: GradeChannel
    created_at: datetime
    supersedes_id: UUID | None
    postmortem_url: str | None
    postmortem_text: str | None

    @property
    def postmortem_attached(self) -> bool:
        return self.postmortem_url is not None or self.postmortem_text is not None


class GradedMemorySink(Protocol):
    """Receives each new verdict-carrying grade inside the grading transaction."""

    async def grade_recorded(
        self, session: AsyncSession, investigation_id: UUID, grade: RedactedGrade
    ) -> None:
        """Write the memory side of `grade` on `session` (the open grading transaction).

        `grade.verdict` is never `None` here. Raising rolls the grade back.
        """
        ...


class NoOpGradedMemorySink:
    """Default until `MemoryWriter` is wired: writes nothing."""

    async def grade_recorded(
        self, session: AsyncSession, investigation_id: UUID, grade: RedactedGrade
    ) -> None:
        del session, investigation_id, grade
