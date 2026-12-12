"""T131a: postmortems attached to grades (FR-043, FR-042, FR-035, FR-009).

- a web grade with `postmortemUrl` and a 20,000-character `postmortemText`, and a Mattermost
  dialog grade with `postmortem_url` and a 3,000-character `postmortem_text`, are stored on the
  grade row;
- a canary secret, an e-mail address and a token in the URL query string are redacted before they
  reach `grade` and the memory side of the grade (`GradedMemorySink`, from which `MemoryWriter`
  builds the entry and the worker the embedding request, T141);
- a non-`http(s)` link or an over-length text is 422 (web) or refused by `GradeCommand` (dialog);
- the link is never fetched: a pytest-httpserver endpoint serving it receives no request;
- re-grading with a postmortem adds a grade row and hands the memory side a new grade carrying it
  (the superseding `PENDING` entry is `MemoryWriter`'s, T141a);
- `GRADE_RECORDED`/`GRADE_CHANGED` carry `postmortem_attached=true` and no postmortem content.
"""

import uuid

import pytest
from pydantic import ValidationError
from pytest_httpserver import HTTPServer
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
    seed,
)
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_domain.model import GradeChannel, GradeVerdict
from roottrail_knowledge.grading import GradeCommand

pytestmark = pytest.mark.integration

URL_TOKEN = "s3cr3tT0kenValue42"  # noqa: S105 - test-only token


def postmortem(length: int) -> str:
    head = f"Postmortem. Key {CANARY} was in the config; ask {EMAIL}. "
    return head + "x" * (length - len(head))


def assert_clean(value: object) -> None:
    for secret in (CANARY, EMAIL, URL_TOKEN):
        assert secret not in str(value)


async def test_web_postmortem_is_redacted_stored_and_never_fetched(
    grading_api: GradingApi, postgres: RoottrailPostgres, httpserver: HTTPServer
) -> None:
    investigation_id = seed(postgres)
    httpserver.expect_request("/pm/42").respond_with_data("postmortem page")
    link = httpserver.url_for(f"/pm/42?token={URL_TOKEN}&by={EMAIL}#impact")
    text = postmortem(20_000)
    await grading_api.login("alice", "team-a")

    response = await grading_api.grade(
        investigation_id, verdict="CORRECT", postmortemUrl=link, postmortemText=text
    )

    assert response.status_code == 201, response.text
    [row] = grade_rows(postgres, investigation_id)
    assert str(row["postmortem_url"]).startswith(httpserver.url_for("/pm/42?token="))
    assert len(str(row["postmortem_text"])) >= 19_000
    assert_clean(row["postmortem_url"])
    assert_clean(row["postmortem_text"])
    assert_clean(response.text)
    [(_, sink_grade, _)] = grading_api.sink.received
    assert sink_grade.postmortem_url == row["postmortem_url"]
    assert sink_grade.postmortem_text == row["postmortem_text"]
    [event] = audit_rows(postgres, investigation_id)
    assert event["after"]["postmortem_attached"] is True
    assert_clean(event)
    assert "pm/42" not in str(event)
    assert "Postmortem" not in str(event)
    assert httpserver.log == []  # the link was stored, never fetched


async def test_mattermost_dialog_postmortem_is_redacted_and_stored(
    app_engine: AsyncEngine, postgres: RoottrailPostgres, httpserver: HTTPServer
) -> None:
    investigation_id = seed(postgres)
    sink = RecordingMemorySink()
    link = httpserver.url_for(f"/pm/7?access_token={URL_TOKEN}")

    await direct_service(app_engine, sink).grade(
        GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.MATTERMOST,
            verdict=GradeVerdict.WRONG,
            actual_cause="a bad feature flag",
            postmortem_url=link,
            postmortem_text=postmortem(3_000),
            platform_user_id="mm-user-1",
        ),
        mattermost_caller("carol"),
    )

    [row] = grade_rows(postgres, investigation_id)
    assert row["channel"] == "MATTERMOST"
    assert row["postmortem_url"] is not None
    assert row["postmortem_text"] is not None
    assert_clean(row)
    assert_clean(sink.received[0][1])
    assert httpserver.log == []


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"postmortemUrl": "ftp://wiki.example/pm"}, id="ftp-link"),
        pytest.param({"postmortemUrl": "javascript:alert(1)"}, id="javascript-link"),
        pytest.param({"postmortemUrl": "https://wiki.example/" + "x" * 2048}, id="long-link"),
        pytest.param({"postmortemText": "x" * 20_001}, id="long-text"),
    ],
)
async def test_invalid_web_postmortem_is_422(
    grading_api: GradingApi, postgres: RoottrailPostgres, body: dict[str, str]
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")

    response = await grading_api.grade(investigation_id, verdict="CORRECT", **body)

    assert response.status_code == 422, response.text
    assert grade_rows(postgres, investigation_id) == []


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"postmortem_url": "file:///etc/passwd"}, id="file-link"),
        pytest.param({"postmortem_text": "x" * 3_001}, id="text-over-dialog-limit"),
    ],
)
def test_invalid_dialog_postmortem_is_refused(values: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="postmortem"):
        GradeCommand(
            investigation_id=uuid.uuid4(),
            channel=GradeChannel.MATTERMOST,
            verdict=GradeVerdict.CORRECT,
            **values,  # pyright: ignore[reportArgumentType]
        )


async def test_regrading_with_a_postmortem_adds_a_row_and_a_memory_grade(
    grading_api: GradingApi, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await grading_api.login("alice", "team-a")
    first = await grading_api.grade(investigation_id, verdict="CORRECT")
    second = await grading_api.grade(
        investigation_id,
        verdict="CORRECT",
        postmortemUrl="https://wiki.example/pm/9",
        postmortemText="Root cause confirmed in the review.",
    )

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    rows = grade_rows(postgres, investigation_id)
    assert [r["postmortem_url"] for r in rows] == [None, "https://wiki.example/pm/9"]
    assert rows[1]["supersedes_id"] == rows[0]["id"]
    received = [grade for _, grade, _ in grading_api.sink.received]
    assert [g.postmortem_attached for g in received] == [False, True]
    assert received[1].supersedes_id == received[0].id
    events = audit_rows(postgres, investigation_id)
    assert [e["action"] for e in events] == ["GRADE_RECORDED", "GRADE_CHANGED"]
    assert events[1]["before"]["postmortem_attached"] is False
    assert events[1]["after"]["postmortem_attached"] is True
    assert "wiki.example" not in str(events)
