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
    SYSTEM_ACTOR,
    AuditEventDraft,
    AuditEvents,
    AuditPayload,
    ExternalCallAudit,
    GateFigures,
    GradeAudit,
    InMemoryTraceWriter,
    PostingModeAudit,
    WaiverApprovedAudit,
    WaiverCancelledAudit,
    WaiverExpiredAudit,
    WaiverExpiryOutcome,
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


# --- assist-gate waiver (T150c, FR-045) -------------------------------------------------------

GATE = GateFigures(
    top1_accuracy=Decimal("0.30"),
    graded_count=4,
    required_top1_accuracy=Decimal("0.50"),
    required_graded=20,
    lookback_days=90,
)


def _writer() -> InMemoryTraceWriter:
    return InMemoryTraceWriter(
        PipelineRedactor(HmacPseudonymiser(b"a" * 32)),
        now=lambda: datetime(2026, 12, 10, tzinfo=UTC),
    )


async def test_waiver_approval_is_metadata_only_with_a_redacted_reason() -> None:
    service_id, waiver_id = uuid.uuid4(), uuid.uuid4()
    draft = AuditEvents.assist_gate_waiver_approved(
        "tina",
        None,
        service_id,
        WaiverApprovedAudit(
            waiver_id=waiver_id,
            approver="tina",
            group="tech-lead",
            reason="low volume, ask carol@example.com",
            activated=True,
            expires_at=datetime(2027, 3, 10, tzinfo=UTC),
            gate=GATE,
        ),
    )
    assert draft.action is AuditAction.ASSIST_GATE_WAIVER_APPROVED
    assert (draft.target_type, draft.target_id) == ("service", str(service_id))
    event = await _writer().audit(draft)
    assert event.after is not None
    assert set(event.after) == set(WaiverApprovedAudit.model_fields)
    assert event.after["waiver_id"] == str(waiver_id)
    assert event.after["gate"]["graded_count"] == 4
    assert "carol@example.com" not in str(event.after)
    with pytest.raises(ValidationError):  # a reason is required (3-2,000 characters)
        WaiverApprovedAudit(
            waiver_id=waiver_id,
            approver="tina",
            group="tech-lead",
            reason="",
            activated=False,
            gate=GATE,
        )


def test_waiver_expiry_and_cancellation_are_by_system() -> None:
    service_id, waiver_id = uuid.uuid4(), uuid.uuid4()
    expired = AuditEvents.assist_gate_waiver_expired(
        service_id,
        WaiverExpiredAudit(
            waiver_id=waiver_id, outcome=WaiverExpiryOutcome.REVERTED_TO_SHADOW, gate=GATE
        ),
    )
    cancelled = AuditEvents.assist_gate_waiver_cancelled(
        service_id,
        WaiverCancelledAudit(
            waiver_id=waiver_id,
            approver="tina",
            group="tech-lead",
            requested_at=datetime(2026, 12, 1, tzinfo=UTC),
            gate=GATE,
        ),
    )
    assert expired.action is AuditAction.ASSIST_GATE_WAIVER_EXPIRED
    assert cancelled.action is AuditAction.ASSIST_GATE_WAIVER_CANCELLED
    for draft in (expired, cancelled):
        assert draft.actor == SYSTEM_ACTOR
        assert draft.actor_role is None
        assert (draft.target_type, draft.target_id) == ("service", str(service_id))
    assert {o.value for o in WaiverExpiryOutcome} == {
        "REVERTED_TO_SHADOW",
        "GATE_MET",
        "RENEWED",
        "SERVICE_IN_SHADOW",
    }


def test_posting_mode_change_carries_basis_waiver_id_and_figures() -> None:
    waiver_id = uuid.uuid4()
    draft = AuditEvents.posting_mode_changed(
        "olga",
        Role.OPERATOR,
        uuid.uuid4(),
        PostingModeAudit(posting_mode=PostingMode.SHADOW),
        PostingModeAudit(
            posting_mode=PostingMode.ASSIST,
            reason="waiver approved",
            basis="WAIVER",
            waiver_id=waiver_id,
            gate=GATE,
        ),
    )
    assert draft.after is not None
    assert draft.after.model_dump()["basis"] == "WAIVER"
    assert draft.after.model_dump()["waiver_id"] == waiver_id
    with pytest.raises(ValidationError):
        PostingModeAudit(posting_mode=PostingMode.ASSIST, basis="BECAUSE")
    revert = AuditEvents.posting_mode_changed(
        SYSTEM_ACTOR,
        None,
        uuid.uuid4(),
        PostingModeAudit(posting_mode=PostingMode.ASSIST),
        PostingModeAudit(
            posting_mode=PostingMode.SHADOW,
            reason="ASSIST_GATE_WAIVER_EXPIRED",
            basis="WAIVER_EXPIRED",
            waiver_id=waiver_id,
            gate=GATE,
        ),
    )
    assert revert.actor == SYSTEM_ACTOR
