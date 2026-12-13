"""T166b/T175a against Postgres: a grade through `GradeService` writes the investigation's
`REPLAYABLE` `GRADED_INVESTIGATION` benchmark case in the grading transaction; re-grading updates
the label of the same case; an `UNVERIFIED - partial` investigation gets none. Needs Docker.
"""

import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.testing.grading import RecordingMemorySink, mattermost_caller, rows, seed
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import GradeChannel, GradeVerdict, RootCauseCategory
from roottrail_investigation.ack import AcknowledgementService
from roottrail_knowledge.benchmark.case_store import SqlGradedCaseStore
from roottrail_knowledge.benchmark.graded_case_builder import GradedCaseBuilder
from roottrail_knowledge.grading import GradeCommand, GradeService
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

pytestmark = pytest.mark.integration

REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))


def _service(app_engine: AsyncEngine, sink: RecordingMemorySink) -> GradeService:
    return GradeService(
        async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False),
        redactor=REDACTOR,
        audit=AuditEventStore(REDACTOR),
        access=GroupServiceAccessPolicy(app_engine, platform_operator_group="platform"),
        acknowledgements=AcknowledgementService(app_engine),
        memory=GradedCaseBuilder(sink, SqlGradedCaseStore(), SystemClock()),
        clock=SystemClock(),
    )


def _evidence(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> None:
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.evidence_item (id, investigation_id, label, source_kind, "
            "query, status, result_summary, result_body, result_sha256, created_at) "
            "VALUES (%s, %s, 'E1', 'METRICS', %s, 'OK', '5xx rate 12%%', '{}', %s, %s)",
            (
                uuid.uuid4(),
                investigation_id,
                json.dumps({"promql": "rate(http_errors[5m])"}),
                "0" * 64,
                datetime.now(UTC),
            ),
        )
        conn.execute(
            "INSERT INTO roottrail.hypothesis (id, investigation_id, rca_version, rank, claim, "
            "category, score_raw, score_adjusted, confidence_band, verifier_verdict) "
            "VALUES (%s, %s, 1, 1, 'Deploy 1.4.2 broke checkout', 'DEPLOY', 0.8, 0.8, 'HIGH', "
            "'SUPPORTED')",
            (uuid.uuid4(), investigation_id),
        )


def _cases(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> list[dict[str, object]]:
    return rows(
        postgres,
        "SELECT id, origin, replayability, label_root_cause, label_category, evidence_fixture, "
        "alert_fixture, active FROM roottrail.benchmark_case WHERE investigation_id = %s",
        investigation_id,
    )


async def test_grade_builds_and_regrade_relabels_one_case(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    _evidence(postgres, investigation_id)
    sink = RecordingMemorySink()
    service = _service(app_engine, sink)

    await service.grade(
        GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            verdict=GradeVerdict.CORRECT,
        ),
        mattermost_caller("carol"),
    )
    [case] = _cases(postgres, investigation_id)
    assert case["origin"] == "GRADED_INVESTIGATION"
    assert case["replayability"] == "REPLAYABLE"
    assert case["label_root_cause"] == "Deploy 1.4.2 broke checkout"
    assert case["label_category"] == "DEPLOY"
    fixture = case["evidence_fixture"]
    assert isinstance(fixture, dict)
    assert [item["label"] for item in fixture["items"]] == ["E1"]  # pyright: ignore[reportUnknownVariableType]
    assert len(sink.received) == 1  # the memory side ran too

    await service.grade(
        GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            verdict=GradeVerdict.WRONG,
            actual_cause="Connection pool exhausted",
            category=RootCauseCategory.CAPACITY,
        ),
        mattermost_caller("carol"),
    )
    [relabelled] = _cases(postgres, investigation_id)
    assert relabelled["id"] == case["id"]
    assert relabelled["label_root_cause"] == "Connection pool exhausted"
    assert relabelled["label_category"] == "CAPACITY"


async def test_unverified_partial_investigations_get_no_case(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    _evidence(postgres, investigation_id)
    with postgres.connect() as conn:
        conn.execute(
            "UPDATE roottrail.investigation SET verification_status = 'UNVERIFIED_DEADLINE', "
            "excluded_from_accuracy = true WHERE id = %s",
            (investigation_id,),
        )
    await _service(app_engine, RecordingMemorySink()).grade(
        GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            verdict=GradeVerdict.CORRECT,
        ),
        mattermost_caller("carol"),
    )
    assert _cases(postgres, investigation_id) == []
