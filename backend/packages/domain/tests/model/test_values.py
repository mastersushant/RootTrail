"""T017: frozen value types and ids."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from roottrail_domain.model import (
    BudgetLimits,
    GradeChannel,
    GradeSubmission,
    GradeVerdict,
    InvestigationEnded,
    InvestigationStatus,
    InvestigationSummary,
    NotInvestigatedReason,
    ServiceScope,
    ServiceSnapshot,
    Usage,
    Usefulness,
    id_timestamp_ms,
    new_id,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def test_usage_json_uses_camel_case_and_adds_up() -> None:
    usage = Usage(tokens_in=10, tool_calls=1).plus(Usage(tokens_in=5, cost_units=Decimal("1.5")))
    assert usage.tokens_in == 15
    dumped = usage.model_dump(mode="json", by_alias=True)
    assert set(dumped) == {
        "wallClockMs",
        "tokensIn",
        "tokensOut",
        "toolCalls",
        "rounds",
        "costUnits",
    }
    assert Usage.model_validate(dumped) == usage


def test_values_are_frozen_and_strict() -> None:
    usage = Usage()
    with pytest.raises(ValidationError):
        usage.tokens_in = 3
    with pytest.raises(ValidationError):
        Usage.model_validate({"unknown": 1})


def test_service_snapshot_rules() -> None:
    budget = BudgetLimits(wall_clock_s=480, max_tokens=30_000, max_tool_calls=40, max_rounds=3)
    service = ServiceSnapshot(
        id=uuid.uuid4(),
        key="checkout-api",
        display_name="Checkout",
        shadow_channel_ref="c1",
        budget=budget,
    )
    assert service.posting_mode == "SHADOW"
    with pytest.raises(ValidationError):
        service.model_copy(update={}).model_validate({**service.model_dump(), "key": "Bad Key"})


def test_not_investigated_reason_only_with_not_investigated() -> None:
    base = {
        "id": uuid.uuid4(),
        "service_id": uuid.uuid4(),
        "severity_rank": 1,
        "group_opened_at": NOW,
        "first_alert_at": NOW,
    }
    InvestigationSummary.model_validate(
        {
            **base,
            "status": InvestigationStatus.NOT_INVESTIGATED,
            "not_investigated_reason": NotInvestigatedReason.CAPPED,
        }
    )
    with pytest.raises(ValidationError, match="NOT_INVESTIGATED"):
        InvestigationSummary.model_validate(
            {**base, "status": InvestigationStatus.NOT_INVESTIGATED}
        )
    with pytest.raises(ValidationError, match="NOT_INVESTIGATED"):
        InvestigationSummary.model_validate(
            {**base, "status": "QUEUED", "not_investigated_reason": "STOPPED"}
        )


def test_naive_datetimes_are_rejected() -> None:
    with pytest.raises(ValidationError):
        InvestigationEnded(
            investigation_id=uuid.uuid4(),
            service_id=uuid.uuid4(),
            status=InvestigationStatus.COMPLETED,
            ended_at=datetime(2026, 1, 1),  # noqa: DTZ001 - the point of the test
        )


def test_investigation_ended_requires_an_end_state() -> None:
    with pytest.raises(ValidationError, match="ended"):
        InvestigationEnded(
            investigation_id=uuid.uuid4(),
            service_id=uuid.uuid4(),
            status=InvestigationStatus.RUNNING,
            ended_at=NOW,
        )


@pytest.mark.parametrize(
    ("fields", "ok"),
    [
        ({"verdict": GradeVerdict.CORRECT}, True),
        ({"verdict": GradeVerdict.WRONG}, False),
        ({"verdict": GradeVerdict.WRONG, "actual_root_cause": "db pool"}, True),
        ({"usefulness": Usefulness.USEFUL}, True),
        ({}, False),
        ({"usefulness": Usefulness.USEFUL, "postmortem_text": "x"}, False),
        ({"verdict": GradeVerdict.CORRECT, "postmortem_url": "ftp://x"}, False),
        ({"verdict": GradeVerdict.CORRECT, "postmortem_url": "https://wiki/pm"}, True),
    ],
)
def test_grade_submission_rules(fields: dict[str, object], ok: bool) -> None:  # noqa: FBT001
    data = {"investigation_id": uuid.uuid4(), "channel": GradeChannel.WEB, **fields}
    if ok:
        GradeSubmission.model_validate(data)
    else:
        with pytest.raises(ValidationError):
            GradeSubmission.model_validate(data)


def test_service_scope() -> None:
    sid = uuid.uuid4()
    assert ServiceScope.everything().contains(sid)
    assert not ServiceScope.nothing().contains(sid)
    assert ServiceScope(service_ids=frozenset({sid})).contains(sid)


def test_uuid7_is_time_ordered_and_versioned() -> None:
    first = new_id(NOW)
    second = new_id(datetime(2026, 12, 10, 12, 0, 1, tzinfo=UTC))
    assert first.version == 7
    assert first.variant == uuid.RFC_4122
    assert first < second
    assert id_timestamp_ms(first) == int(NOW.timestamp() * 1000)
    assert new_id().version == 7
    with pytest.raises(ValueError, match="naive"):
        new_id(datetime(2026, 1, 1))  # noqa: DTZ001 - the point of the test
    with pytest.raises(ValueError, match="UUIDv7"):
        id_timestamp_ms(uuid.uuid4())
