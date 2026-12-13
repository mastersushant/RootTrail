"""Typed audit-event builders: one per data-model.md ``AuditEvent.action`` (FR-035).

Audit events outlive the 1-year data, so they hold metadata only. Payloads are closed, typed models
(``extra="forbid"``): there is no free-form payload, no field for actual-cause or postmortem text,
query results or request bodies. ``AuditEventDraft`` is built only here.
"""

import uuid
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated

from pydantic import Field

from roottrail_domain.model import (
    AuditAction,
    AuditClassification,
    PostingMode,
    Role,
)
from roottrail_safety.trace.models import AuditEventDraft, AuditPayload

__all__ = [
    "SYSTEM_ACTOR",
    "AlertSourceRateLimitedAudit",
    "AuditEvents",
    "BenchmarkGateWaiverApprovalAudit",
    "CallbackRejectReason",
    "CallbackRejectedAudit",
    "DataSourceAudit",
    "ExternalCallAudit",
    "GateFigures",
    "GradeAudit",
    "ImportRunAudit",
    "KillSwitchAudit",
    "LoginAudit",
    "MatcherAudit",
    "MemoryPromotionAudit",
    "MemoryWaiverApprovalAudit",
    "PostingModeAudit",
    "RejectionFloodSummaryAudit",
    "RetentionPurgeAudit",
    "RoutingRuleAudit",
    "ServiceConfigAudit",
    "WaiverApprovedAudit",
    "WaiverCancelledAudit",
    "WaiverExpiredAudit",
    "WaiverExpiryOutcome",
    "WebhookAuthRejectReason",
    "WebhookAuthRejectedAudit",
]

SYSTEM_ACTOR = "system"

_Short = Annotated[str, Field(min_length=1, max_length=256)]
_Reason = Annotated[str, Field(min_length=1, max_length=2000)]
_Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


# --- payloads -------------------------------------------------------------------------------


class MatcherAudit(AuditPayload):
    label: _Short
    op: Annotated[str, Field(pattern=r"^(=|!=|=~|!~)$")]
    value: Annotated[str, Field(max_length=1024)]


class RoutingRuleAudit(AuditPayload):
    priority: int
    source_type: _Short | None = None
    matchers: tuple[MatcherAudit, ...] = ()


class DataSourceAudit(AuditPayload):
    kind: _Short
    connector_type: _Short
    connection_ref: _Short
    scope: Mapping[str, tuple[Annotated[str, Field(max_length=1024)], ...] | str] = Field(
        default_factory=dict[str, tuple[str, ...] | str]
    )
    """The allow-list (matchers, index patterns, namespaces, repos): configuration, not data."""


class ServiceConfigAudit(AuditPayload):
    """Service configuration before/after (``SERVICE_CREATED``, ``SERVICE_UPDATED``)."""

    key: _Short
    display_name: _Short
    posting_mode: PostingMode
    shadow_channel_ref: _Short
    incident_channel_ref: _Short | None = None
    budget_wall_clock_s: int
    budget_max_tokens: int
    budget_max_tool_calls: int
    budget_max_rounds: int
    correlation_window_s: int
    confidence_threshold: Decimal
    lookback_telemetry_min: int
    lookback_changes_h: int
    owning_groups: tuple[_Short, ...] = ()
    max_investigations_per_hour: int
    enabled: bool
    version: int
    data_sources: tuple[DataSourceAudit, ...] = ()
    routing_rules: tuple[RoutingRuleAudit, ...] = ()
    redaction_profile_sha256: _Hash | None = None


class GateFigures(AuditPayload):
    top1_accuracy: Decimal | None = None
    graded_count: int
    required_top1_accuracy: Decimal
    required_graded: int
    lookback_days: int


class PostingModeAudit(AuditPayload):
    posting_mode: PostingMode
    reason: _Reason | None = None
    basis: Annotated[str, Field(pattern=r"^(GATE|WAIVER|OPERATOR|WAIVER_EXPIRED)$")] | None = None
    waiver_id: uuid.UUID | None = None
    gate: GateFigures | None = None


class KillSwitchAudit(AuditPayload):
    scope: Annotated[str, Field(pattern=r"^(GLOBAL|SERVICE:[0-9a-f-]{36})$")]
    active: bool
    reason: _Reason | None = None


class ImportRunAudit(AuditPayload):
    run_id: uuid.UUID
    dry_run: bool
    manifest_name: _Short
    manifest_sha256: _Hash
    schema_version: _Short
    counts: Mapping[_Short, int]


class RetentionPurgeAudit(AuditPayload):
    table: Annotated[str, Field(pattern=r"^[a-z_]{1,63}$")]
    range_start: datetime | None = None
    range_end: datetime
    row_count: int
    last_hash: _Hash | None = None


class ExternalCallAudit(AuditPayload):
    """Connector, operation (method + path template or k8s verb/kind), target; never results."""

    connector: _Short
    operation: _Short
    data_source: _Short | None = None
    blocked_reason: _Short | None = None


class GradeAudit(AuditPayload):
    """Grade metadata; never ``actual_root_cause`` or postmortem text or link."""

    grade_id: uuid.UUID
    verdict: _Short | None = None
    """Null on a usefulness-only rating (data-model.md Grade)."""
    usefulness: _Short | None = None
    grader: _Short
    channel: _Short
    postmortem_attached: bool = False


class CallbackRejectReason(StrEnum):
    SIGNATURE_INVALID = "SIGNATURE_INVALID"
    SIGNATURE_EXPIRED = "SIGNATURE_EXPIRED"
    NONCE_REUSED = "NONCE_REUSED"
    USER_MISMATCH = "USER_MISMATCH"


class CallbackRejectedAudit(AuditPayload):
    endpoint: _Short
    callback_action: _Short | None = None
    reason: CallbackRejectReason


class WebhookAuthRejectReason(StrEnum):
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105 - a reason code
    SOURCE_NOT_ALLOWED = "SOURCE_NOT_ALLOWED"


class WebhookAuthRejectedAudit(AuditPayload):
    endpoint: _Short
    source_instance: _Short | None = None
    reason: WebhookAuthRejectReason
    caller_address: Annotated[str, Field(max_length=64)]


class RejectionFloodSummaryAudit(AuditPayload):
    """Rejections of one endpoint kind that were not audited one by one because the per-minute
    cap of ``AuditFloodLimiter`` was reached (security review H1, M2); one per window."""

    endpoint: _Short
    window_start: datetime
    suppressed: Annotated[int, Field(ge=1)]


class AlertSourceRateLimitedAudit(AuditPayload):
    """Alerts of one notification recorded as ``RATE_LIMITED`` (security review M3)."""

    source_instance: _Short
    limit_per_hour: int
    rate_limited_alerts: int
    services: tuple[uuid.UUID, ...] = ()


class MemoryWaiverApprovalAudit(AuditPayload):
    """One memory-promotion waiver approval (T175c): the approver's own subject and group and the
    reason, already redacted (as ``WaiverApprovedAudit``)."""

    approver: _Short
    group: _Short
    reason: Annotated[str, Field(min_length=3, max_length=2000)]


class BenchmarkGateWaiverApprovalAudit(AuditPayload):
    """One release-gate waiver approval of a FAILED pilot run (T175d, Principle IV): the
    approver's own subject and group, the reason, already redacted, and whether this approval
    completed the dual approval (the gate is then ``WAIVED``)."""

    run_id: uuid.UUID
    release: _Short
    approver: _Short
    group: _Short
    reason: Annotated[str, Field(min_length=3, max_length=2000)]
    waived: bool


class MemoryPromotionAudit(AuditPayload):
    batch_id: uuid.UUID
    decision: Annotated[str, Field(pattern=r"^(PROMOTED|REJECTED)$")]
    regression: bool
    metric_deltas: Mapping[_Short, Decimal] = Field(default_factory=dict[str, Decimal])
    approvers: tuple[_Short, ...] = ()
    waived: bool = False
    # T175b: a failed or halted run decides nothing (REJECTED without regression, entries moved
    # to the open batch); entries still without an embedding are deferred to the open batch.
    run_failed: bool = False
    deferred_entries: Annotated[int, Field(ge=0)] = 0
    # T175c: every waiver approval is audited; a first approval keeps the batch REJECTED.
    approval: MemoryWaiverApprovalAudit | None = None


class WaiverApprovedAudit(AuditPayload):
    waiver_id: uuid.UUID
    approver: _Short
    group: _Short
    reason: Annotated[str, Field(min_length=3, max_length=2000)]
    activated: bool
    renewed: bool = False
    expires_at: datetime | None = None
    gate: GateFigures


class WaiverExpiryOutcome(StrEnum):
    REVERTED_TO_SHADOW = "REVERTED_TO_SHADOW"
    GATE_MET = "GATE_MET"
    RENEWED = "RENEWED"
    SERVICE_IN_SHADOW = "SERVICE_IN_SHADOW"


class WaiverExpiredAudit(AuditPayload):
    waiver_id: uuid.UUID
    outcome: WaiverExpiryOutcome
    gate: GateFigures


class WaiverCancelledAudit(AuditPayload):
    waiver_id: uuid.UUID
    approver: _Short
    group: _Short
    requested_at: datetime
    gate: GateFigures


class LoginAudit(AuditPayload):
    method: Annotated[str, Field(pattern=r"^(OIDC|BEARER)$")] = "OIDC"


# --- builders --------------------------------------------------------------------------------


class AuditEvents:
    """One builder per ``AuditAction``; each returns an ``AuditEventDraft``."""

    @staticmethod
    def service_created(
        actor: str, role: Role | None, service_id: uuid.UUID, after: ServiceConfigAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.SERVICE_CREATED,
            actor=actor,
            actor_role=role,
            target_type="service",
            target_id=str(service_id),
            after=after,
        )

    @staticmethod
    def service_updated(
        actor: str,
        role: Role | None,
        service_id: uuid.UUID,
        before: ServiceConfigAudit,
        after: ServiceConfigAudit,
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.SERVICE_UPDATED,
            actor=actor,
            actor_role=role,
            target_type="service",
            target_id=str(service_id),
            before=before,
            after=after,
        )

    @staticmethod
    def posting_mode_changed(
        actor: str,
        role: Role | None,
        service_id: uuid.UUID,
        before: PostingModeAudit,
        after: PostingModeAudit,
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.POSTING_MODE_CHANGED,
            actor=actor,
            actor_role=role,
            target_type="service",
            target_id=str(service_id),
            before=before,
            after=after,
        )

    @staticmethod
    def posting_mode_change_refused(
        actor: str, role: Role | None, service_id: uuid.UUID, requested: PostingModeAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.POSTING_MODE_CHANGE_REFUSED,
            actor=actor,
            actor_role=role,
            target_type="service",
            target_id=str(service_id),
            after=requested,
        )

    @staticmethod
    def kill_switch_activated(
        actor: str, role: Role | None, before: KillSwitchAudit, after: KillSwitchAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.KILL_SWITCH_ACTIVATED,
            actor=actor,
            actor_role=role,
            target_type="kill_switch",
            target_id=after.scope,
            before=before,
            after=after,
        )

    @staticmethod
    def kill_switch_released(
        actor: str, role: Role | None, before: KillSwitchAudit, after: KillSwitchAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.KILL_SWITCH_RELEASED,
            actor=actor,
            actor_role=role,
            target_type="kill_switch",
            target_id=after.scope,
            before=before,
            after=after,
        )

    @staticmethod
    def import_run(actor: str, role: Role | None, run: ImportRunAudit) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.IMPORT_RUN,
            actor=actor,
            actor_role=role,
            target_type="import_run",
            target_id=str(run.run_id),
            after=run,
        )

    @staticmethod
    def retention_purge(purge: RetentionPurgeAudit) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.RETENTION_PURGE,
            actor=SYSTEM_ACTOR,
            target_type="table",
            target_id=purge.table,
            after=purge,
        )

    @staticmethod
    def external_call(
        call: ExternalCallAudit,
        *,
        write: bool = False,
        approved: bool | None = None,
        investigation_id: uuid.UUID | None = None,
        actor: str = SYSTEM_ACTOR,
    ) -> AuditEventDraft:
        """``READ`` by default; ``WRITE`` needs an explicit ``approved`` decision (FR-006)."""
        if write and approved is None:
            msg = "a WRITE external call states whether it was approved"
            raise ValueError(msg)
        return AuditEventDraft(
            action=AuditAction.EXTERNAL_CALL,
            actor=actor,
            investigation_id=investigation_id,
            classification=AuditClassification.WRITE if write else AuditClassification.READ,
            approved=approved if write else None,
            after=call,
        )

    @staticmethod
    def external_call_blocked(
        call: ExternalCallAudit,
        *,
        investigation_id: uuid.UUID | None = None,
        actor: str = SYSTEM_ACTOR,
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.EXTERNAL_CALL_BLOCKED,
            actor=actor,
            investigation_id=investigation_id,
            classification=AuditClassification.BLOCKED,
            after=call,
        )

    @staticmethod
    def grade_recorded(
        actor: str, role: Role | None, investigation_id: uuid.UUID, grade: GradeAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.GRADE_RECORDED,
            actor=actor,
            actor_role=role,
            target_type="grade",
            target_id=str(grade.grade_id),
            investigation_id=investigation_id,
            after=grade,
        )

    @staticmethod
    def grade_changed(
        actor: str,
        role: Role | None,
        investigation_id: uuid.UUID,
        before: GradeAudit,
        after: GradeAudit,
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.GRADE_CHANGED,
            actor=actor,
            actor_role=role,
            target_type="grade",
            target_id=str(after.grade_id),
            investigation_id=investigation_id,
            before=before,
            after=after,
        )

    @staticmethod
    def callback_rejected(
        actor: str, rejected: CallbackRejectedAudit, investigation_id: uuid.UUID | None = None
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.CALLBACK_REJECTED,
            actor=actor,
            investigation_id=investigation_id,
            target_type="endpoint",
            target_id=rejected.endpoint,
            after=rejected,
        )

    @staticmethod
    def webhook_auth_rejected(
        rejected: WebhookAuthRejectedAudit, actor: str | None = None
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.WEBHOOK_AUTH_REJECTED,
            actor=actor or rejected.source_instance or "unknown-source",
            target_type="endpoint",
            target_id=rejected.endpoint,
            after=rejected,
        )

    @staticmethod
    def rejection_flood_summary(
        action: AuditAction, summary: RejectionFloodSummaryAudit
    ) -> AuditEventDraft:
        """One summary of rejections dropped by the cap (``CALLBACK_REJECTED`` or
        ``WEBHOOK_AUTH_REJECTED``)."""
        if action not in (AuditAction.CALLBACK_REJECTED, AuditAction.WEBHOOK_AUTH_REJECTED):
            msg = f"{action} has no rejection flood summary"
            raise ValueError(msg)
        return AuditEventDraft(
            action=action,
            actor=SYSTEM_ACTOR,
            target_type="endpoint",
            target_id=summary.endpoint,
            after=summary,
        )

    @staticmethod
    def alert_source_rate_limited(limited: AlertSourceRateLimitedAudit) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.ALERT_SOURCE_RATE_LIMITED,
            actor=limited.source_instance,
            target_type="alert_source",
            target_id=limited.source_instance,
            after=limited,
        )

    @staticmethod
    def memory_promotion_decided(
        actor: str, role: Role | None, decision: MemoryPromotionAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.MEMORY_PROMOTION_DECIDED,
            actor=actor,
            actor_role=role,
            target_type="memory_promotion_batch",
            target_id=str(decision.batch_id),
            after=decision,
        )

    @staticmethod
    def benchmark_gate_waiver_approved(
        actor: str, role: Role | None, approval: BenchmarkGateWaiverApprovalAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.BENCHMARK_GATE_WAIVER_APPROVED,
            actor=actor,
            actor_role=role,
            target_type="benchmark_run",
            target_id=str(approval.run_id),
            after=approval,
        )

    @staticmethod
    def assist_gate_waiver_approved(
        actor: str, role: Role | None, service_id: uuid.UUID, approval: WaiverApprovedAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.ASSIST_GATE_WAIVER_APPROVED,
            actor=actor,
            actor_role=role,
            target_type="service",
            target_id=str(service_id),
            after=approval,
        )

    @staticmethod
    def assist_gate_waiver_expired(
        service_id: uuid.UUID, expiry: WaiverExpiredAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.ASSIST_GATE_WAIVER_EXPIRED,
            actor=SYSTEM_ACTOR,
            target_type="service",
            target_id=str(service_id),
            after=expiry,
        )

    @staticmethod
    def assist_gate_waiver_cancelled(
        service_id: uuid.UUID, cancellation: WaiverCancelledAudit
    ) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.ASSIST_GATE_WAIVER_CANCELLED,
            actor=SYSTEM_ACTOR,
            target_type="service",
            target_id=str(service_id),
            after=cancellation,
        )

    @staticmethod
    def login(actor: str, role: Role | None, login: LoginAudit | None = None) -> AuditEventDraft:
        return AuditEventDraft(
            action=AuditAction.LOGIN, actor=actor, actor_role=role, after=login or LoginAudit()
        )
