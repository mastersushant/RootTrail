"""FR-035 content rule: audit events hold metadata only, built only through typed builders."""

import inspect
import typing
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import BaseModel, ValidationError

from roottrail_domain.model import AuditAction, AuditClassification, PostingMode, Role
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    AuditEventDraft,
    AuditEvents,
    AuditPayload,
    ExternalCallAudit,
    GateFigures,
    GradeAudit,
    InMemoryTraceWriter,
    PostingModeAudit,
)
from roottrail_safety.trace import audit_events as audit_module

FORBIDDEN_FIELD_WORDS = (
    "actual",
    "root_cause",
    "postmortem_text",
    "postmortem_url",
    "body",
    "result",
    "records",
    "content",
    "payload",
    "prompt",
    "response",
    "message",
)


def _payload_classes() -> list[type[AuditPayload]]:
    return [
        obj
        for _, obj in inspect.getmembers(audit_module, inspect.isclass)
        if issubclass(obj, AuditPayload) and obj is not AuditPayload
    ]


def test_every_action_has_a_builder() -> None:
    builders = {name for name, _ in inspect.getmembers(AuditEvents, predicate=inspect.isfunction)}
    assert {a.value.lower() for a in AuditAction} <= builders


@pytest.mark.parametrize("payload", _payload_classes(), ids=lambda c: c.__name__)
def test_payloads_are_closed_and_metadata_only(payload: type[AuditPayload]) -> None:
    assert payload.model_config.get("extra") == "forbid"
    assert payload.model_config.get("frozen") is True
    for name in payload.model_fields:
        assert not any(word in name for word in FORBIDDEN_FIELD_WORDS), (payload.__name__, name)


def test_builders_accept_no_free_form_payload() -> None:
    for name, builder in inspect.getmembers(AuditEvents, predicate=inspect.isfunction):
        hints = typing.get_type_hints(builder)
        for param, hint in hints.items():
            if param == "return":
                continue
            for arg in typing.get_args(hint) or (hint,):
                assert arg not in (dict, typing.Any, object), (name, param)
                assert typing.get_origin(arg) not in (dict, typing.Mapping), (name, param)
                if isinstance(arg, type) and issubclass(arg, BaseModel):
                    assert issubclass(arg, AuditPayload), (name, param)


def test_unknown_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        GradeAudit(
            grade_id=uuid.uuid4(),
            verdict="CORRECT",
            grader="alice",
            channel="WEB",
            actual_root_cause="the database was down",  # pyright: ignore[reportCallIssue]
        )
    with pytest.raises(ValidationError):
        ExternalCallAudit(connector="prometheus", operation="q", response_body="{...}")  # type: ignore[call-arg]


def test_draft_rejects_free_form_dicts() -> None:
    with pytest.raises(ValidationError):
        AuditEventDraft(
            action=AuditAction.LOGIN,
            actor="alice",
            after={"anything": "goes"},  # type: ignore[arg-type]
        )


def test_external_call_classification_rules() -> None:
    read = AuditEvents.external_call(ExternalCallAudit(connector="git", operation="log"))
    assert read.classification is AuditClassification.READ
    assert read.approved is None
    write = AuditEvents.external_call(
        ExternalCallAudit(connector="mattermost", operation="POST /api/v4/posts"),
        write=True,
        approved=True,
    )
    assert write.classification is AuditClassification.WRITE
    assert write.approved is True
    with pytest.raises(ValueError, match="approved"):
        AuditEvents.external_call(
            ExternalCallAudit(connector="mattermost", operation="POST"), write=True
        )
    blocked = AuditEvents.external_call_blocked(
        ExternalCallAudit(connector="prometheus", operation="DELETE /api/v1/admin")
    )
    assert blocked.classification is AuditClassification.BLOCKED
    with pytest.raises(ValidationError):
        AuditEventDraft(
            action=AuditAction.LOGIN, actor="a", classification=AuditClassification.READ
        )


async def test_grade_events_never_carry_actual_cause_and_reasons_are_redacted() -> None:
    writer = InMemoryTraceWriter(
        PipelineRedactor(HmacPseudonymiser(b"a" * 32)),
        now=lambda: datetime(2026, 12, 10, tzinfo=UTC),
    )
    grade = GradeAudit(grade_id=uuid.uuid4(), verdict="WRONG", grader="alice", channel="MATTERMOST")
    event = await writer.audit(
        AuditEvents.grade_recorded("alice", Role.VIEWER, uuid.uuid4(), grade)
    )
    assert event.after is not None
    assert set(event.after) == set(GradeAudit.model_fields)
    gate = GateFigures(
        top1_accuracy=Decimal("0.4"),
        graded_count=10,
        required_top1_accuracy=Decimal("0.5"),
        required_graded=20,
        lookback_days=90,
    )
    mode = await writer.audit(
        AuditEvents.posting_mode_change_refused(
            "bob",
            Role.OPERATOR,
            uuid.uuid4(),
            PostingModeAudit(
                posting_mode=PostingMode.ASSIST,
                reason="ask carol@example.com, token=abcd1234efgh5678",
                gate=gate,
            ),
        )
    )
    assert mode.after is not None
    assert "carol@example.com" not in str(mode.after)
    assert "abcd1234efgh5678" not in str(mode.after)
