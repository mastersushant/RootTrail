"""T166b: graded investigations become `REPLAYABLE` `GRADED_INVESTIGATION` benchmark cases (T175a).

- a graded investigation with stored evidence becomes one case, labelled from its latest grade;
- re-grading updates the label of the same case;
- `UNVERIFIED - partial` and purged investigations, and ones without stored evidence, are skipped;
- usefulness-only rows build nothing; the wrapped memory sink always runs first.

The store is an in-memory fake; the SQL store runs against Postgres in roottrail_app's
tests/integration/benchmark.
"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    GradeChannel,
    GradeVerdict,
    InvestigationStatus,
    RootCauseCategory,
    Usefulness,
    VerificationStatus,
)
from roottrail_knowledge.benchmark.graded_case import (
    EVIDENCE_FIXTURE_FORMAT,
    GradedCase,
    GradedSource,
)
from roottrail_knowledge.benchmark.graded_case_builder import GradedCaseBuilder, SkipReason
from roottrail_knowledge.grading.ports import RedactedGrade

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
INV = uuid.UUID("01938a00-0000-7000-8000-0000000000aa")
SESSION = cast("AsyncSession", object())

SOURCE = GradedSource(
    investigation_id=INV,
    service_key="checkout",
    status=InvestigationStatus.COMPLETED,
    verification_status=VerificationStatus.VERIFIED,
    first_alert_at=NOW,
    alerts=({"name": "HighErrorRate", "severity": "CRITICAL", "labels": {"app": "checkout"}},),
    evidence=({"label": "E1", "sourceKind": "METRICS", "resultSummary": "5xx up"},),
    top_claim="Deploy 1.4.2 broke the payment client",
    top_category=RootCauseCategory.DEPLOY,
)


class FakeStore:
    def __init__(self, source: GradedSource | None) -> None:
        self.source = source
        self.cases: dict[uuid.UUID, tuple[uuid.UUID, GradedCase]] = {}

    async def graded_source(
        self, session: AsyncSession, investigation_id: uuid.UUID
    ) -> GradedSource | None:
        del session
        return (
            self.source
            if self.source and self.source.investigation_id == investigation_id
            else None
        )

    async def upsert_case(self, session: AsyncSession, case: GradedCase) -> uuid.UUID:
        del session
        case_id = (
            self.cases[case.investigation_id][0]
            if case.investigation_id in self.cases
            else uuid.uuid4()
        )
        self.cases[case.investigation_id] = (case_id, case)
        return case_id


class RecordingSink:
    def __init__(self) -> None:
        self.calls: list[uuid.UUID] = []

    async def grade_recorded(
        self, session: AsyncSession, investigation_id: uuid.UUID, grade: RedactedGrade
    ) -> None:
        del session, investigation_id
        self.calls.append(grade.id)


def _grade(
    verdict: GradeVerdict | None,
    cause: str | None = None,
    category: RootCauseCategory | None = None,
) -> RedactedGrade:
    return RedactedGrade(
        id=uuid.uuid4(),
        investigation_id=INV,
        service_id=uuid.uuid4(),
        verdict=verdict,
        actual_root_cause=cause,
        actual_category=category,
        usefulness=None if verdict else Usefulness.USEFUL,
        grader="rita",
        channel=GradeChannel.WEB,
        created_at=NOW,
        supersedes_id=None,
        postmortem_url=None,
        postmortem_text=None,
    )


def _builder(
    source: GradedSource | None = SOURCE,
) -> tuple[GradedCaseBuilder, FakeStore, RecordingSink]:
    store = FakeStore(source)
    sink = RecordingSink()
    return GradedCaseBuilder(sink, store, FixedClock(NOW)), store, sink


async def test_graded_investigation_with_evidence_becomes_one_replayable_case() -> None:
    builder, store, sink = _builder()
    grade = _grade(GradeVerdict.WRONG, "Connection pool exhausted", RootCauseCategory.CAPACITY)
    await builder.grade_recorded(SESSION, INV, grade)
    assert sink.calls == [grade.id]
    (_, case) = store.cases[INV]
    assert case.label_root_cause == "Connection pool exhausted"
    assert case.label_category is RootCauseCategory.CAPACITY
    assert case.service_key == "checkout"
    assert case.evidence_fixture["format"] == EVIDENCE_FIXTURE_FORMAT
    assert case.evidence_fixture["items"] == [dict(SOURCE.evidence[0])]
    assert case.alert_fixture["clock"] == NOW.isoformat()
    assert case.alert_fixture["alerts"][0]["name"] == "HighErrorRate"


async def test_correct_verdict_without_cause_is_labelled_from_the_confirmed_hypothesis() -> None:
    builder, store, _ = _builder()
    await builder.grade_recorded(SESSION, INV, _grade(GradeVerdict.CORRECT))
    (_, case) = store.cases[INV]
    assert case.label_root_cause == SOURCE.top_claim
    assert case.label_category is RootCauseCategory.DEPLOY


async def test_regrading_updates_the_label_of_the_same_case() -> None:
    builder, store, _ = _builder()
    first = await builder.build(SESSION, INV, _grade(GradeVerdict.CORRECT))
    second = await builder.build(
        SESSION, INV, _grade(GradeVerdict.WRONG, "Expired TLS cert", RootCauseCategory.CONFIG)
    )
    assert first == second
    assert len(store.cases) == 1
    (_, case) = store.cases[INV]
    assert case.label_root_cause == "Expired TLS cert"
    assert case.label_category is RootCauseCategory.CONFIG


async def test_unverified_partial_investigations_are_skipped() -> None:
    for status in (
        VerificationStatus.UNVERIFIED_DEADLINE,
        VerificationStatus.UNVERIFIED_KILL_SWITCH,
    ):
        builder, store, sink = _builder(replace(SOURCE, verification_status=status))
        grade = _grade(GradeVerdict.CORRECT)
        await builder.grade_recorded(SESSION, INV, grade)
        assert store.cases == {}
        assert sink.calls == [grade.id]  # the memory side still runs
        assert await builder.build(SESSION, INV, grade) == SkipReason.UNVERIFIED


async def test_purged_and_evidence_less_investigations_are_skipped() -> None:
    purged, store, _ = _builder(replace(SOURCE, status=InvestigationStatus.PURGED, evidence=()))
    assert await purged.build(SESSION, INV, _grade(GradeVerdict.CORRECT)) == SkipReason.PURGED
    empty, store2, _ = _builder(replace(SOURCE, evidence=()))
    assert await empty.build(SESSION, INV, _grade(GradeVerdict.CORRECT)) == SkipReason.NO_EVIDENCE
    unknown, store3, _ = _builder(None)
    assert await unknown.build(SESSION, INV, _grade(GradeVerdict.CORRECT)) == SkipReason.UNKNOWN
    assert store.cases == store2.cases == store3.cases == {}


async def test_usefulness_only_rows_build_nothing() -> None:
    builder, store, sink = _builder()
    grade = _grade(None)
    await builder.grade_recorded(SESSION, INV, grade)
    assert store.cases == {}
    assert sink.calls == [grade.id]
