"""T131: grades from the web UI and the Mattermost dialog (FR-028, FR-030, FR-036, FR-040).

- web and Mattermost-dialog grades are saved with the grader (the authenticated subject, never
  request input) and the channel;
- a change writes `GRADE_CHANGED`, keeps the history and the latest verdict wins;
- the actual cause is required unless `CORRECT`;
- a canary secret and an e-mail address in the actual cause (web and dialog) are redacted before
  they reach `grade` and the memory side of the grade (`GradedMemorySink`, inside the grading
  transaction; the embedding request is made later by the worker from that redacted entry, T141);
- a Mattermost Useful Confirm creates a usefulness-only row (null verdict) that leaves the latest
  verdict unchanged and reaches no memory entry;
- auditor 403, non-owning viewer 404, an unfinished investigation 409;
- a grade counts as a `ROOTTRAIL_ACTION` acknowledgement.

The Mattermost cases call `GradeService` with `channel=MATTERMOST` directly, as the dialog handler
(T140) will after its callback checks.
"""

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing.grading import (
    CANARY,
    EMAIL,
    GradingApi,
    RecordingMemorySink,
    audit_rows,
    direct_service,
    grade_rows,
    mattermost_caller,
    park,
    rows,
    seed,
)
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_domain.errors import AccessDeniedError, NotFoundError
from roottrail_domain.model import (
    Caller,
    GradeChannel,
    GradeSubmission,
    GradeVerdict,
    Role,
    Usefulness,
)
from roottrail_knowledge.grading import GradeCommand

pytestmark = pytest.mark.integration


async def test_web_grade_is_saved_with_grader_and_channel(
    grading_api: GradingApi, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")

    response = await grading_api.grade(
        investigation_id,
        verdict="WRONG",
        actualRootCause="connection pool exhausted",
        actualCategory="CAPACITY",
        usefulness="USEFUL",
        grader="mallory",  # ignored: the grader is the authenticated subject
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["grader"] == "alice"
    assert body["channel"] == "WEB"
    assert body["verdict"] == "WRONG"
    assert body["supersedes"] is None
    [row] = grade_rows(postgres, investigation_id)
    assert row["grader"] == "alice"
    assert row["channel"] == "WEB"
    assert row["top1_correct"] is False
    assert row["actual_root_cause"] == "connection pool exhausted"
    [(sink_investigation, sink_grade, in_transaction)] = grading_api.sink.received
    assert sink_investigation == investigation_id
    assert sink_grade.id == row["id"]
    assert in_transaction
    [event] = audit_rows(postgres, investigation_id)
    assert event["action"] == "GRADE_RECORDED"
    assert event["actor"] == "alice"
    assert event["actor_role"] == "VIEWER"
    assert event["after"] == {
        "grade_id": str(row["id"]),
        "verdict": "WRONG",
        "usefulness": "USEFUL",
        "grader": "alice",
        "channel": "WEB",
        "postmortem_attached": False,
    }


async def test_change_keeps_history_and_latest_wins(
    grading_api: GradingApi, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")
    first = await grading_api.grade(investigation_id, verdict="CORRECT")
    await grading_api.login("olivia", "ops")
    second = await grading_api.grade(
        investigation_id, verdict="PARTIALLY_CORRECT", actualRootCause="the cache, not the DB"
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert second.json()["supersedes"] == first.json()["id"]
    history = (await grading_api.history(investigation_id)).json()
    assert [g["id"] for g in history] == [second.json()["id"], first.json()["id"]]
    events = audit_rows(postgres, investigation_id)
    assert [e["action"] for e in events] == ["GRADE_RECORDED", "GRADE_CHANGED"]
    assert events[1]["actor_role"] == "OPERATOR"
    assert events[1]["before"]["grade_id"] == first.json()["id"]
    assert events[1]["after"]["verdict"] == "PARTIALLY_CORRECT"
    assert "actual_root_cause" not in events[1]["after"]
    detail = (await grading_api.client.get(f"/api/v1/investigations/{investigation_id}")).json()
    assert detail["grade"] == "PARTIALLY_CORRECT"
    assert detail["gradable"] is True


@pytest.mark.parametrize("cause", [None, "", "   "])
async def test_actual_cause_required_unless_correct(
    grading_api: GradingApi, postgres: RoottrailPostgres, cause: str | None
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")
    body = {"verdict": "WRONG"} | ({"actualRootCause": cause} if cause is not None else {})

    response = await grading_api.grade(investigation_id, **body)

    assert response.status_code == 422, response.text
    assert "actual root cause is required" in response.json()["detail"]
    assert grade_rows(postgres, investigation_id) == []


async def test_body_of_the_wrong_shape_is_400(
    grading_api: GradingApi, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")
    assert (await grading_api.grade(investigation_id, verdict="MAYBE")).status_code == 400
    assert (await grading_api.grade(investigation_id, usefulness="USEFUL")).status_code == 400


async def test_secrets_in_the_web_actual_cause_are_redacted(
    grading_api: GradingApi, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")

    response = await grading_api.grade(
        investigation_id,
        verdict="WRONG",
        actualRootCause=f"key {CANARY} leaked, reported by {EMAIL}",
    )

    assert response.status_code == 201, response.text
    [row] = grade_rows(postgres, investigation_id)
    stored = str(row["actual_root_cause"])
    assert CANARY not in stored
    assert EMAIL not in stored
    assert "<SECRET:" in stored
    assert "<EMAIL:" in stored
    assert CANARY not in response.text
    assert EMAIL not in response.text
    [(_, sink_grade, _)] = grading_api.sink.received
    assert sink_grade.actual_root_cause == stored
    assert CANARY not in str(audit_rows(postgres, investigation_id))


async def test_mattermost_dialog_grade_is_redacted_and_saved(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    sink = RecordingMemorySink()
    service = direct_service(app_engine, sink)

    grade = await service.grade(
        GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            verdict=GradeVerdict.WRONG,
            actual_cause=f"rotated {CANARY}; contact {EMAIL}",
            platform_user_id="mm-user-1",
        ),
        mattermost_caller("carol"),
    )

    [row] = grade_rows(postgres, investigation_id)
    assert row["id"] == grade.id
    assert row["channel"] == "MATTERMOST"
    assert row["grader"] == "carol"
    for value in (str(row["actual_root_cause"]), str(sink.received[0][1].actual_root_cause)):
        assert CANARY not in value
        assert EMAIL not in value
    [event] = audit_rows(postgres, investigation_id)
    assert event["after"]["channel"] == "MATTERMOST"


async def test_usefulness_only_row_keeps_the_latest_verdict(
    grading_api: GradingApi, app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")
    verdict = await grading_api.grade(investigation_id, verdict="CORRECT")
    assert verdict.status_code == 201, verdict.text
    sink = RecordingMemorySink()

    useful = await direct_service(app_engine, sink).grade(
        GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            usefulness=Usefulness.NOT_USEFUL,
        ),
        mattermost_caller("carol"),
    )

    assert useful.verdict is None
    assert sink.received == []  # no memory entry for a usefulness-only rating
    stored = grade_rows(postgres, investigation_id)
    assert [(r["verdict"], r["usefulness"], r["top1_correct"]) for r in stored] == [
        ("CORRECT", None, True),
        (None, "NOT_USEFUL", None),
    ]
    listed = await grading_api.client.get(
        "/api/v1/investigations", params={"grade": "CORRECT", "limit": 200}
    )
    assert str(investigation_id) in [i["id"] for i in listed.json()["items"]]
    events = audit_rows(postgres, investigation_id)
    assert events[-1]["action"] == "GRADE_CHANGED"
    assert events[-1]["after"]["verdict"] is None
    assert events[-1]["after"]["usefulness"] == "NOT_USEFUL"


async def test_first_usefulness_rating_is_grade_recorded(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await direct_service(app_engine, RecordingMemorySink()).grade(
        GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            usefulness=Usefulness.USEFUL,
        ),
        mattermost_caller("carol"),
    )
    [event] = audit_rows(postgres, investigation_id)
    assert event["action"] == "GRADE_RECORDED"


async def test_access_rules(grading_api: GradingApi, postgres: RoottrailPostgres) -> None:
    investigation_id = seed(postgres)

    await grading_api.login("auditor", "security")
    assert (await grading_api.grade(investigation_id, verdict="CORRECT")).status_code == 403
    # The read-all auditor may read the history (FR-040).
    assert (await grading_api.history(investigation_id)).status_code == 200
    detail = await grading_api.client.get(f"/api/v1/investigations/{investigation_id}")
    assert detail.json()["gradable"] is False

    await grading_api.login("mallory", "team-b")
    assert (await grading_api.grade(investigation_id, verdict="CORRECT")).status_code == 404
    assert (await grading_api.history(investigation_id)).status_code == 404

    await grading_api.login("alice", "team-a")
    assert (await grading_api.grade(uuid.uuid4(), verdict="CORRECT")).status_code == 404
    assert (await grading_api.history(uuid.uuid4())).status_code == 404
    assert grade_rows(postgres, investigation_id) == []


async def test_service_checks_access_itself(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    service = direct_service(app_engine, RecordingMemorySink())
    auditor = Caller(subject="sam", groups=frozenset({"security"}), roles=frozenset({Role.AUDITOR}))
    with pytest.raises(AccessDeniedError):
        await service.record(
            GradeSubmission(
                investigation_id=investigation_id,
                channel=GradeChannel.MATTERMOST,
                verdict=GradeVerdict.CORRECT,
            ),
            auditor,
        )
    with pytest.raises(NotFoundError):
        await service.grade(
            GradeCommand(
                investigation_id=investigation_id,
                channel=GradeChannel.MATTERMOST,
                verdict=GradeVerdict.CORRECT,
            ),
            mattermost_caller("mallory", "team-b"),
        )
    assert grade_rows(postgres, investigation_id) == []


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING", "NOT_INVESTIGATED"])
async def test_unfinished_investigation_is_409(
    grading_api: GradingApi, postgres: RoottrailPostgres, status: str
) -> None:
    investigation_id = seed(postgres, status=status)
    try:
        await grading_api.login("alice", "team-a")
        response = await grading_api.grade(investigation_id, verdict="CORRECT")
        assert response.status_code == 409, response.text
        detail = await grading_api.client.get(f"/api/v1/investigations/{investigation_id}")
        assert detail.json()["gradable"] is False
    finally:
        park(postgres, investigation_id)


async def test_memory_failure_rolls_the_grade_back(
    grading_api: GradingApi, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    grading_api.sink.fail = True
    await grading_api.login("alice", "team-a")
    with pytest.raises(RuntimeError, match="memory writer failed"):
        await grading_api.grade(investigation_id, verdict="CORRECT")
    assert grade_rows(postgres, investigation_id) == []
    assert audit_rows(postgres, investigation_id) == []


async def test_grade_counts_as_roottrail_action_acknowledgement(
    grading_api: GradingApi, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")

    assert (await grading_api.grade(investigation_id, verdict="CORRECT")).status_code == 201

    [recorded] = rows(
        postgres,
        "SELECT human_action_source, human_action_by, ack_source FROM roottrail.investigation "
        "WHERE id = %s",
        investigation_id,
    )
    assert recorded == {
        "human_action_source": "ROOTTRAIL_ACTION",
        "human_action_by": "alice",
        "ack_source": "ROOTTRAIL_ACTION",
    }
