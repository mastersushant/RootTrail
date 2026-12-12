"""T140/T140a: the Mattermost grade dialog definition, its signed ``state`` and the submission
parsing (FR-028, FR-039, FR-043). The end-to-end flow against Postgres and a Mattermost stub is in
``roottrail_app``'s ``tests/safety/test_mattermost_callback_anti_replay.py``."""

import uuid
from datetime import UTC, datetime
from typing import Any, Final

import pytest

from roottrail_delivery.mattermost.callback_signer import (
    DIALOG_ACTION,
    CallbackRejectedError,
    CallbackSigner,
    dialog_state,
    new_nonce,
    parse_dialog_state,
)
from roottrail_delivery.mattermost.grade_dialog_handler import (
    DIALOG_CALLBACK_ID,
    POSTMORTEM_TEXT_DIALOG_MAX,
    POSTMORTEM_URL_DIALOG_MAX,
    grade_dialog,
    parse_submission,
)
from roottrail_domain.model import (
    GradeChannel,
    GradeSubmission,
    GradeVerdict,
    RootCauseCategory,
    Usefulness,
)
from roottrail_safety.trace import CallbackRejectReason

KEY: Final = b"k" * 32
NOW: Final = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
USER: Final = "abcdefghijklmnopqrstuvwxyz"
INVESTIGATION: Final = uuid.UUID("11111111-2222-3333-4444-555555555555")
UI_LINK: Final = "https://roottrail.example/investigations/" + str(INVESTIGATION)


def _elements() -> dict[str, dict[str, Any]]:
    dialog = grade_dialog(state="s", verdict=GradeVerdict.WRONG, investigation_url=UI_LINK)
    return {e["name"]: e for e in dialog["elements"]}


# --- dialog definition -----------------------------------------------------------------------


def test_dialog_preselects_the_verdict_and_carries_the_state() -> None:
    dialog = grade_dialog(state="the-state", verdict=GradeVerdict.WRONG, investigation_url=UI_LINK)

    assert dialog["callback_id"] == DIALOG_CALLBACK_ID
    assert dialog["state"] == "the-state"
    assert dialog["notify_on_cancel"] is False
    verdict = _elements()["verdict"]
    assert verdict["type"] == "select"
    assert verdict["default"] == "WRONG"
    assert {o["value"] for o in verdict["options"]} == {v.value for v in GradeVerdict}


def test_dialog_has_cause_category_and_optional_usefulness() -> None:
    elements = _elements()

    assert elements["actual_root_cause"]["type"] == "textarea"
    assert elements["actual_root_cause"]["optional"] is True  # required unless Correct: checked
    assert {o["value"] for o in elements["actual_category"]["options"]} == {
        c.value for c in RootCauseCategory
    }
    assert {o["value"] for o in elements["usefulness"]["options"]} == {"USEFUL", "NOT_USEFUL"}
    assert elements["usefulness"]["optional"] is True


def test_dialog_postmortem_fields_follow_fr_043() -> None:
    elements = _elements()

    link = elements["postmortem_url"]
    assert (link["type"], link["subtype"], link["max_length"]) == ("text", "url", 2_048)
    assert link["optional"] is True
    text = elements["postmortem_text"]
    assert (text["type"], text["max_length"]) == ("textarea", 3_000)
    assert text["optional"] is True
    assert UI_LINK in text["help_text"]
    assert "web UI" in text["help_text"]


# --- signed state ------------------------------------------------------------------------------


def test_dialog_state_round_trips_and_verifies() -> None:
    signer = CallbackSigner(KEY)
    issued = signer.issue(INVESTIGATION, DIALOG_ACTION, USER, new_nonce(), NOW)

    parsed = parse_dialog_state(dialog_state(issued))

    assert parsed == issued
    signer.verify_state(parsed, NOW)


def test_a_confirm_context_is_not_a_dialog_state() -> None:
    issued = CallbackSigner(KEY).issue(INVESTIGATION, "USEFUL", USER, new_nonce(), NOW)

    with pytest.raises(CallbackRejectedError) as excinfo:
        parse_dialog_state(dialog_state(issued))

    assert excinfo.value.reason is CallbackRejectReason.SIGNATURE_INVALID


@pytest.mark.parametrize(
    "raw",
    [None, 42, "", "a|b|c", "x" * 300, f"{INVESTIGATION}|DIALOG|{USER}|{'a' * 32}|-1|{'s' * 43}"],
)
def test_malformed_dialog_states_are_signature_invalid(raw: object) -> None:
    with pytest.raises(CallbackRejectedError) as excinfo:
        parse_dialog_state(raw)

    assert excinfo.value.reason is CallbackRejectReason.SIGNATURE_INVALID


def test_a_forged_dialog_state_does_not_verify() -> None:
    issued = CallbackSigner(b"x" * 32).issue(INVESTIGATION, DIALOG_ACTION, USER, new_nonce(), NOW)

    with pytest.raises(CallbackRejectedError) as excinfo:
        CallbackSigner(KEY).verify_state(parse_dialog_state(dialog_state(issued)), NOW)

    assert excinfo.value.reason is CallbackRejectReason.SIGNATURE_INVALID


# --- submission --------------------------------------------------------------------------------


def test_full_submission_becomes_a_mattermost_grade() -> None:
    parsed = parse_submission(
        INVESTIGATION,
        {
            "verdict": "PARTIALLY_CORRECT",
            "actual_root_cause": "Connection pool exhausted",
            "actual_category": "CAPACITY",
            "usefulness": "USEFUL",
            "postmortem_url": "https://wiki.example/pm/1",
            "postmortem_text": "Postmortem",
        },
    )

    assert parsed == GradeSubmission(
        investigation_id=INVESTIGATION,
        channel=GradeChannel.MATTERMOST,
        verdict=GradeVerdict.PARTIALLY_CORRECT,
        actual_root_cause="Connection pool exhausted",
        actual_category=RootCauseCategory.CAPACITY,
        usefulness=Usefulness.USEFUL,
        postmortem_url="https://wiki.example/pm/1",
        postmortem_text="Postmortem",
    )


def test_correct_needs_no_cause_and_blank_fields_are_absent() -> None:
    parsed = parse_submission(
        INVESTIGATION,
        {"verdict": "CORRECT", "actual_root_cause": "  ", "postmortem_url": "", "usefulness": None},
    )

    assert isinstance(parsed, GradeSubmission)
    assert parsed.actual_root_cause is None
    assert parsed.postmortem_url is None


@pytest.mark.parametrize(
    ("submission", "field"),
    [
        ({}, "verdict"),
        ({"verdict": "MAYBE"}, "verdict"),
        ({"verdict": "WRONG"}, "actual_root_cause"),
        ({"verdict": "CORRECT", "actual_category": "WEATHER"}, "actual_category"),
        ({"verdict": "CORRECT", "usefulness": "SORT_OF"}, "usefulness"),
        ({"verdict": "CORRECT", "postmortem_url": "ftp://wiki.example/pm"}, "postmortem_url"),
        (
            {"verdict": "CORRECT", "postmortem_url": "https://w.example/" + "a" * 2_048},
            "postmortem_url",
        ),
        ({"verdict": "CORRECT", "postmortem_text": "x" * 3_001}, "postmortem_text"),
        ({"verdict": "WRONG", "actual_root_cause": "x" * 3_001}, "actual_root_cause"),
    ],
)
def test_field_errors_are_returned_for_the_dialog(submission: dict[str, Any], field: str) -> None:
    parsed = parse_submission(INVESTIGATION, submission)

    assert isinstance(parsed, dict)
    assert field in parsed


def test_limits_are_the_mattermost_ones() -> None:
    assert POSTMORTEM_TEXT_DIALOG_MAX == 3_000
    assert POSTMORTEM_URL_DIALOG_MAX == 2_048
    ok = parse_submission(INVESTIGATION, {"verdict": "CORRECT", "postmortem_text": "x" * 3_000})
    assert isinstance(ok, GradeSubmission)


def test_field_error_messages_never_echo_the_input() -> None:
    secret = "AKIAIOSFODNN7CANARYQ"  # noqa: S105 - test-only canary
    parsed = parse_submission(
        INVESTIGATION, {"verdict": "CORRECT", "postmortem_text": secret * 200}
    )

    assert isinstance(parsed, dict)
    assert secret not in str(parsed)
