"""Trace step and audit event records (data-model.md ``TraceStep``, ``AuditEvent``)."""

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Protocol, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from roottrail_domain.model import (
    AuditAction,
    AuditClassification,
    Role,
    TracePhase,
    TraceStepType,
)

__all__ = [
    "AuditEvent",
    "AuditEventDraft",
    "AuditPayload",
    "ContentScrubber",
    "HasValue",
    "TraceStep",
    "TraceStepDraft",
]

_HEX64 = r"^[0-9a-f]{64}$"


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        msg = "naive datetimes are rejected"
        raise ValueError(msg)
    return value.astimezone(UTC)


AwareDatetime = Annotated[datetime, AfterValidator(_aware)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class HasValue(Protocol):
    @property
    def value(self) -> Any: ...


class ContentScrubber(Protocol):
    """Redacts JSON content before it is hashed and stored (``PipelineRedactor`` satisfies it)."""

    def redact_json(self, value: Any, scope: str) -> HasValue: ...


class TraceStepDraft(_Frozen):
    """What a caller appends; the store assigns ``seq``, ``created_at`` and the hashes."""

    investigation_id: uuid.UUID
    phase: TracePhase
    type: TraceStepType
    actor: Annotated[str, Field(min_length=1, max_length=100)]
    content: Mapping[str, Any] = Field(default_factory=dict[str, Any])
    model_profile: str | None = None
    model_name: str | None = None
    prompt_template_id: Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+$")] | None = None
    tokens_in: Annotated[int, Field(ge=0)] = 0
    tokens_out: Annotated[int, Field(ge=0)] = 0
    tool_calls: Annotated[int, Field(ge=0)] = 0
    duration_ms: Annotated[int, Field(ge=0)] | None = None
    cost_units: Annotated[Decimal, Field(ge=0)] = Decimal(0)
    evidence_id: uuid.UUID | None = None
    otel_span_id: str | None = None

    @model_validator(mode="after")
    def _prompt_has_template(self) -> Self:
        if self.type is TraceStepType.PROMPT and self.prompt_template_id is None:
            msg = "a PROMPT step names its prompt template"
            raise ValueError(msg)
        return self


class TraceStep(TraceStepDraft):
    """A stored, hash-chained step."""

    seq: Annotated[int, Field(ge=1)]
    created_at: AwareDatetime
    content_truncated: bool = False
    content_sha256: Annotated[str, Field(pattern=_HEX64)] | None = None
    prev_hash: Annotated[str, Field(pattern=_HEX64)] | None = None
    hash: Annotated[str, Field(pattern=_HEX64)]

    def hashed_row(self) -> dict[str, object]:
        """The columns covered by ``hash`` (everything but ``prev_hash`` and ``hash``)."""
        return self.model_dump(exclude={"prev_hash", "hash"})


class AuditPayload(_Frozen):
    """Base of the typed, metadata-only ``before``/``after`` payloads (``audit_events``)."""


class AuditEventDraft(_Frozen):
    """Built only by the typed builders in ``audit_events``; never from a free-form payload."""

    action: AuditAction
    actor: Annotated[str, Field(min_length=1, max_length=320)]
    actor_role: Role | None = None
    target_type: Annotated[str, Field(max_length=64)] | None = None
    target_id: Annotated[str, Field(max_length=256)] | None = None
    before: AuditPayload | None = None
    after: AuditPayload | None = None
    investigation_id: uuid.UUID | None = None
    classification: AuditClassification | None = None
    approved: bool | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        external = {AuditAction.EXTERNAL_CALL, AuditAction.EXTERNAL_CALL_BLOCKED}
        if self.action is AuditAction.EXTERNAL_CALL and self.classification not in (
            AuditClassification.READ,
            AuditClassification.WRITE,
        ):
            msg = "EXTERNAL_CALL is READ or WRITE"
            raise ValueError(msg)
        if (
            self.action is AuditAction.EXTERNAL_CALL_BLOCKED
            and self.classification is not AuditClassification.BLOCKED
        ):
            msg = "EXTERNAL_CALL_BLOCKED is BLOCKED"
            raise ValueError(msg)
        if self.action not in external and self.classification is not None:
            msg = "only external calls carry a classification"
            raise ValueError(msg)
        if (self.approved is not None) != (self.classification is AuditClassification.WRITE):
            msg = "approved is set exactly for WRITE calls"
            raise ValueError(msg)
        if self.target_id is not None and self.target_type is None:
            msg = "a target id needs a target type"
            raise ValueError(msg)
        return self


class AuditEvent(_Frozen):
    """A stored, hash-chained audit event (payloads as stored JSON)."""

    id: uuid.UUID
    occurred_at: AwareDatetime
    action: AuditAction
    actor: str
    actor_role: Role | None = None
    target_type: str | None = None
    target_id: str | None = None
    before: Mapping[str, Any] | None = None
    after: Mapping[str, Any] | None = None
    investigation_id: uuid.UUID | None = None
    classification: AuditClassification | None = None
    approved: bool | None = None
    prev_hash: Annotated[str, Field(pattern=_HEX64)] | None = None
    hash: Annotated[str, Field(pattern=_HEX64)]

    def hashed_row(self) -> dict[str, object]:
        return self.model_dump(exclude={"prev_hash", "hash"})
