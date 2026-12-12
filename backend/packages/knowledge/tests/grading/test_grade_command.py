"""T138/T138a: the grading rules of `GradeCommand` for the web and the Mattermost dialog (FR-028,
FR-043)."""

import uuid
from typing import Any

import pytest
from pydantic import ValidationError

from roottrail_domain.model import GradeChannel, GradeVerdict, Usefulness
from roottrail_knowledge.grading import (
    MATTERMOST_POSTMORTEM_TEXT_MAX,
    WEB_POSTMORTEM_TEXT_MAX,
    GradeCommand,
    postmortem_text_limit,
)


def command(channel: GradeChannel = GradeChannel.WEB, **values: Any) -> GradeCommand:
    return GradeCommand(investigation_id=uuid.uuid4(), channel=channel, **values)


def test_correct_needs_no_actual_cause() -> None:
    graded = command(verdict=GradeVerdict.CORRECT)
    assert graded.actual_cause is None
    assert not graded.postmortem_attached


@pytest.mark.parametrize("cause", [None, "", "   "])
def test_actual_cause_required_unless_correct(cause: str | None) -> None:
    with pytest.raises(ValidationError, match="actual root cause is required"):
        command(verdict=GradeVerdict.WRONG, actual_cause=cause)


def test_usefulness_only_rating() -> None:
    rating = command(GradeChannel.MATTERMOST, usefulness=Usefulness.USEFUL)
    assert rating.verdict is None
    with pytest.raises(ValidationError, match="verdict or a usefulness"):
        command()
    with pytest.raises(ValidationError, match="usefulness-only"):
        command(usefulness=Usefulness.USEFUL, postmortem_text="pm")


def test_actual_cause_limit() -> None:
    command(verdict=GradeVerdict.WRONG, actual_cause="x" * 4000)
    with pytest.raises(ValidationError, match="4000"):
        command(verdict=GradeVerdict.WRONG, actual_cause="x" * 4001)


@pytest.mark.parametrize(
    ("channel", "limit"),
    [
        (GradeChannel.WEB, WEB_POSTMORTEM_TEXT_MAX),
        (GradeChannel.MATTERMOST, MATTERMOST_POSTMORTEM_TEXT_MAX),
    ],
)
def test_postmortem_text_limit_per_channel(channel: GradeChannel, limit: int) -> None:
    assert postmortem_text_limit(channel) == limit
    ok = command(channel, verdict=GradeVerdict.CORRECT, postmortem_text="x" * limit)
    assert ok.postmortem_attached
    with pytest.raises(ValidationError, match="postmortem text is longer"):
        command(channel, verdict=GradeVerdict.CORRECT, postmortem_text="x" * (limit + 1))


@pytest.mark.parametrize(
    "url",
    [
        "ftp://wiki.example/pm",
        "javascript:alert(1)",
        "https://",
        "https://wiki.example/pm with space",
        "wiki.example/pm",
        "https://wiki.example/" + "x" * 2048,
    ],
)
def test_postmortem_url_rules(url: str) -> None:
    with pytest.raises(ValidationError, match="postmortem link"):
        command(verdict=GradeVerdict.CORRECT, postmortem_url=url)


def test_valid_postmortem_url_and_blank_fields() -> None:
    graded = command(
        verdict=GradeVerdict.CORRECT,
        postmortem_url="HTTPS://wiki.example/pm/1?ref=a#top",
        postmortem_text=" ",
        actual_cause="",
    )
    assert graded.postmortem_url == "HTTPS://wiki.example/pm/1?ref=a#top"
    assert graded.postmortem_text is None
    assert graded.actual_cause is None


def test_command_is_frozen_and_closed() -> None:
    graded = command(verdict=GradeVerdict.CORRECT)
    with pytest.raises(ValidationError):
        graded.verdict = GradeVerdict.WRONG
    with pytest.raises(ValidationError):
        command(verdict=GradeVerdict.CORRECT, grader="mallory")
