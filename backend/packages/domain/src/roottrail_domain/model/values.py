"""Frozen value types shared across packages through the domain ports.

Timestamps are timezone-aware (`AwareDatetime`); naive datetimes are rejected (data-model.md).
JSON forms use camelCase (e.g. `Investigation.usage` = `{wallClockMs, tokensIn, ...}`).
"""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from roottrail_domain.model.enums import (
    AlertMembership,
    AlertSourceType,
    AlertStatus,
    DeliveryChannelType,
    GradeChannel,
    GradeVerdict,
    IntakeDisposition,
    InvestigationStatus,
    NotInvestigatedReason,
    Outcome,
    PostingMode,
    Role,
    RootCauseCategory,
    Usefulness,
    VerificationStatus,
)
from roottrail_domain.model.severity import Severity

SERVICE_KEY_PATTERN = r"^[a-z0-9-]{2,63}$"
"""`Service.key` rule (data-model.md)."""

ACTUAL_ROOT_CAUSE_MAX = 4_000
POSTMORTEM_URL_MAX = 2_048
POSTMORTEM_TEXT_MAX = 20_000


class DomainValue(BaseModel):
    """Base of all domain value types: immutable, no unknown fields, camelCase JSON aliases."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        alias_generator=to_camel,
        populate_by_name=True,
        validate_by_name=True,
        validate_by_alias=True,
    )


class BudgetLimits(DomainValue):
    """Per-service investigation limits (`Service.budget_*`, FR-016)."""

    wall_clock_s: int = Field(ge=1)
    max_tokens: int = Field(ge=1)
    max_tool_calls: int = Field(ge=1)
    max_rounds: int = Field(ge=1, le=5)


class Usage(DomainValue):
    """`Investigation.usage`, checkpointed per step."""

    wall_clock_ms: int = Field(default=0, ge=0)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    rounds: int = Field(default=0, ge=0)
    cost_units: Decimal = Field(default=Decimal(0), ge=0)

    def plus(self, other: "Usage") -> "Usage":
        return Usage(
            wall_clock_ms=self.wall_clock_ms + other.wall_clock_ms,
            tokens_in=self.tokens_in + other.tokens_in,
            tokens_out=self.tokens_out + other.tokens_out,
            tool_calls=self.tool_calls + other.tool_calls,
            rounds=self.rounds + other.rounds,
            cost_units=self.cost_units + other.cost_units,
        )


class Caller(DomainValue):
    """The authenticated caller: SSO subject, group claim and application roles."""

    subject: str = Field(min_length=1)
    groups: frozenset[str] = frozenset()
    roles: frozenset[Role] = frozenset()

    def has_role(self, role: Role) -> bool:
        return role in self.roles


class ServiceScope(DomainValue):
    """The set of services a caller may see (`ServiceAccessPolicy.visible_services`)."""

    all_services: bool = False
    service_ids: frozenset[UUID] = frozenset()

    @classmethod
    def everything(cls) -> "ServiceScope":
        return cls(all_services=True)

    @classmethod
    def nothing(cls) -> "ServiceScope":
        return cls()

    def contains(self, service_id: UUID) -> bool:
        return self.all_services or service_id in self.service_ids


class ServiceSnapshot(DomainValue):
    """A read-only view of a `Service` row (configuration in force)."""

    id: UUID
    key: str = Field(pattern=SERVICE_KEY_PATTERN)
    display_name: str = Field(min_length=1)
    posting_mode: PostingMode = PostingMode.SHADOW
    shadow_channel_ref: str = Field(min_length=1)
    incident_channel_ref: str | None = None
    budget: BudgetLimits
    correlation_window_s: int = Field(default=600, ge=1)
    confidence_threshold: Decimal = Field(
        default=Decimal("0.50"), ge=Decimal("0.10"), le=Decimal("0.95")
    )
    lookback_telemetry_min: int = Field(default=60, ge=1)
    lookback_changes_h: int = Field(default=24, ge=1)
    owning_groups: frozenset[str] = frozenset()
    max_investigations_per_hour: int = Field(default=20, ge=1, le=200)
    enabled: bool = False
    version: int = Field(default=0, ge=0)


class InvestigationSummary(DomainValue):
    """The state fields of an `Investigation` row."""

    id: UUID
    service_id: UUID
    status: InvestigationStatus
    outcome: Outcome | None = None
    not_investigated_reason: NotInvestigatedReason | None = None
    verification_status: VerificationStatus | None = None
    severity_rank: int = Field(ge=1, le=5)
    group_opened_at: AwareDatetime
    first_alert_at: AwareDatetime
    queued_at: AwareDatetime | None = None
    started_at: AwareDatetime | None = None
    completed_at: AwareDatetime | None = None
    follow_up_of: UUID | None = None

    @model_validator(mode="after")
    def _reason_only_when_not_investigated(self) -> Self:
        if (self.not_investigated_reason is None) == (
            self.status is InvestigationStatus.NOT_INVESTIGATED
        ):
            msg = "not_investigated_reason is set exactly when status is NOT_INVESTIGATED"
            raise ValueError(msg)
        return self


class AlertSummary(DomainValue):
    """The state fields of an `Alert` row (labels already redacted)."""

    id: UUID
    alert_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    investigation_id: UUID | None = None
    service_id: UUID | None = None
    source_type: AlertSourceType
    source_instance: str
    name: str
    severity: Severity
    status: AlertStatus
    labels: Mapping[str, str] = Field(default_factory=dict[str, str])
    annotations: Mapping[str, str] = Field(default_factory=dict[str, str])
    """`Alert.annotations` (redacted; untrusted data, research R2)."""
    starts_at: AwareDatetime
    first_received_at: AwareDatetime
    last_seen_at: AwareDatetime
    membership: AlertMembership | None = None
    intake_disposition: IntakeDisposition
    acknowledged_at: AwareDatetime | None = None


class SilenceMatcher(DomainValue):
    """One matcher of an Alertmanager silence."""

    name: str
    value: str
    is_regex: bool = False
    is_equal: bool = True


class Silence(DomainValue):
    """An Alertmanager silence read by the `SilenceSource` (R20); `state` is active or expired."""

    id: str
    source_instance: str
    matchers: tuple[SilenceMatcher, ...]
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    created_by: str
    state: str


class SilenceSnapshot(DomainValue):
    """One read of an alert source's silences, capped (contract C8)."""

    silences: tuple[Silence, ...] = ()
    truncated: bool = False


class SimilarIncidentQuery(DomainValue):
    """What the CONTEXT phase asks the memory for (FR-015)."""

    investigation_id: UUID
    service_id: UUID
    service_key: str = ""
    alert_names: tuple[str, ...] = ()
    labels: Mapping[str, str] = Field(default_factory=dict[str, str])
    symptoms: str = ""


class SimilarIncidentLead(DomainValue):
    """A retrieved `ACTIVE` memory entry offered as a lead (untrusted data, never evidence).

    `summary` and `postmortem_text` are redacted, untrusted text: the pipeline offers them to the
    analyst only inside the nonce-delimited data channel (R2, FR-008, FR-043). `source_link` and
    `postmortem_url` are stored links, never fetched by RootTrail; `matching_features` says why the
    entry is considered similar (shared alert names, category, labels; FR-015).
    """

    memory_entry_id: UUID
    similarity: float = Field(ge=-1.0, le=1.0)
    rerank_score: float | None = None
    root_cause_category: RootCauseCategory | None = None
    summary: str = ""
    provenance: Literal["GRADED_INVESTIGATION", "IMPORTED"] | None = None
    reference: str = ""
    """Short reference: the import `sourceId` (`INC-1234`) or the investigation's short id."""
    title: str = ""
    occurred_at: AwareDatetime | None = None
    root_cause: str | None = None
    source_link: str | None = None
    postmortem_url: str | None = None
    postmortem_text: str | None = None
    matching_features: Mapping[str, Any] = Field(default_factory=dict[str, Any])


class DeliveryReceipt(DomainValue):
    """Where an RCA was posted; later amendments and replies address this post."""

    channel_type: DeliveryChannelType
    channel_ref: str
    external_post_id: str


class GradeSubmission(DomainValue):
    """A grade or usefulness rating from the web UI or Mattermost (FR-028, FR-043).

    Text fields are raw human input here; the `GradeRecorder` redacts them before storing.
    """

    investigation_id: UUID
    channel: GradeChannel
    verdict: GradeVerdict | None = None
    actual_root_cause: str | None = Field(default=None, max_length=ACTUAL_ROOT_CAUSE_MAX)
    actual_category: RootCauseCategory | None = None
    usefulness: Usefulness | None = None
    postmortem_url: str | None = Field(
        default=None, max_length=POSTMORTEM_URL_MAX, pattern=r"^https?://"
    )
    postmortem_text: str | None = Field(default=None, max_length=POSTMORTEM_TEXT_MAX)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.verdict is None:
            if self.usefulness is None:
                msg = "a grade needs a verdict or a usefulness rating"
                raise ValueError(msg)
            if any(
                v is not None
                for v in (
                    self.actual_root_cause,
                    self.actual_category,
                    self.postmortem_url,
                    self.postmortem_text,
                )
            ):
                msg = "a usefulness-only rating carries no verdict details or postmortem"
                raise ValueError(msg)
        elif (
            self.verdict is not GradeVerdict.CORRECT and not (self.actual_root_cause or "").strip()
        ):
            msg = "actual_root_cause is required when the verdict is not CORRECT"
            raise ValueError(msg)
        return self


class InvestigationEnded(DomainValue):
    """Passed to `InvestigationOutcomeSink` when an investigation ends in any state (FR-032)."""

    investigation_id: UUID
    service_id: UUID
    status: InvestigationStatus
    outcome: Outcome | None = None
    verification_status: VerificationStatus | None = None
    ended_at: AwareDatetime

    @model_validator(mode="after")
    def _ended(self) -> Self:
        if self.status not in {
            InvestigationStatus.COMPLETED,
            InvestigationStatus.HALTED,
            InvestigationStatus.FAILED,
        }:
            msg = "an ended investigation is COMPLETED, HALTED or FAILED"
            raise ValueError(msg)
        return self


class ShadowAccuracy(DomainValue):
    """Top-1 accuracy of a service's graded shadow-mode RCAs (FR-044); `None` when none graded."""

    service_id: UUID
    top1_accuracy: Decimal | None = Field(default=None, ge=0, le=1)
    graded_count: int = Field(ge=0)
    lookback_days: int = Field(ge=1)
    as_of: AwareDatetime
