"""Domain enums. Values match data-model.md exactly (and the CHECK constraints of the migrations).

Every enum is a `StrEnum`, so a member is its own string value in JSON, SQL parameters and logs.
"""

from decimal import Decimal
from enum import StrEnum, unique
from typing import Final


@unique
class PostingMode(StrEnum):
    """`Service.posting_mode` (FR-022, FR-044)."""

    SHADOW = "SHADOW"
    ASSIST = "ASSIST"


@unique
class InvestigationStatus(StrEnum):
    """`Investigation.status` (state machine in data-model.md)."""

    RECEIVED = "RECEIVED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    REPORTING = "REPORTING"
    COMPLETED = "COMPLETED"
    HALTED = "HALTED"
    FAILED = "FAILED"
    NOT_INVESTIGATED = "NOT_INVESTIGATED"
    PURGED = "PURGED"

    @property
    def is_terminal(self) -> bool:
        """True once the investigation can no longer run (only a retention purge follows)."""
        return self in _TERMINAL_STATUSES

    @property
    def is_active(self) -> bool:
        """True while the investigation is queued or running (the alert dedup scope, R4)."""
        return self in _ACTIVE_STATUSES

    def can_transition_to(self, target: "InvestigationStatus") -> bool:
        """Whether the data-model state machine allows `self` → `target`."""
        return target in _TRANSITIONS[self]


_TERMINAL_STATUSES: Final = frozenset(
    {
        InvestigationStatus.COMPLETED,
        InvestigationStatus.HALTED,
        InvestigationStatus.FAILED,
        InvestigationStatus.NOT_INVESTIGATED,
        InvestigationStatus.PURGED,
    }
)
_ACTIVE_STATUSES: Final = frozenset(
    {InvestigationStatus.QUEUED, InvestigationStatus.RUNNING, InvestigationStatus.REPORTING}
)
_PURGEABLE: Final = frozenset({InvestigationStatus.PURGED})
_TRANSITIONS: Final[dict[InvestigationStatus, frozenset[InvestigationStatus]]] = {
    InvestigationStatus.RECEIVED: frozenset(
        {InvestigationStatus.QUEUED, InvestigationStatus.NOT_INVESTIGATED}
    ),
    # A queued investigation stays QUEUED while the kill switch is active (never dequeued).
    InvestigationStatus.QUEUED: frozenset(
        {InvestigationStatus.RUNNING, InvestigationStatus.FAILED}
    ),
    InvestigationStatus.RUNNING: frozenset(
        {
            InvestigationStatus.REPORTING,
            InvestigationStatus.HALTED,
            InvestigationStatus.FAILED,
            # Lease expiry (R12): a crashed worker's investigation is re-queued.
            InvestigationStatus.QUEUED,
        }
    ),
    InvestigationStatus.REPORTING: frozenset(
        {InvestigationStatus.COMPLETED, InvestigationStatus.HALTED, InvestigationStatus.FAILED}
    ),
    InvestigationStatus.COMPLETED: _PURGEABLE,
    InvestigationStatus.HALTED: _PURGEABLE,
    InvestigationStatus.FAILED: _PURGEABLE,
    InvestigationStatus.NOT_INVESTIGATED: _PURGEABLE,
    InvestigationStatus.PURGED: frozenset(),
}


@unique
class NotInvestigatedReason(StrEnum):
    """`Investigation.not_investigated_reason`; only with status `NOT_INVESTIGATED`."""

    STOPPED = "STOPPED"
    CAPPED = "CAPPED"


@unique
class Outcome(StrEnum):
    """`Investigation.outcome` and `RcaReport.outcome`."""

    RCA = "RCA"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    PARTIAL_BUDGET = "PARTIAL_BUDGET"
    FAILED = "FAILED"


@unique
class VerificationStatus(StrEnum):
    """`Investigation.verification_status` (FR-037)."""

    VERIFIED = "VERIFIED"
    UNVERIFIED_KILL_SWITCH = "UNVERIFIED_KILL_SWITCH"
    UNVERIFIED_DEADLINE = "UNVERIFIED_DEADLINE"
    NOT_APPLICABLE = "NOT_APPLICABLE"

    @property
    def is_unverified(self) -> bool:
        """`UNVERIFIED_*`: confidence capped and excluded from accuracy KPIs."""
        return self in {
            VerificationStatus.UNVERIFIED_KILL_SWITCH,
            VerificationStatus.UNVERIFIED_DEADLINE,
        }


@unique
class ExhaustedLimit(StrEnum):
    """`Investigation.exhausted_limit` (FR-016)."""

    WALL_CLOCK = "WALL_CLOCK"
    TOKENS = "TOKENS"
    TOOL_CALLS = "TOOL_CALLS"


@unique
class AlertSourceType(StrEnum):
    """`Alert.source_type` and `AlertRoutingRule.source_type` (FR-002)."""

    ALERTMANAGER = "ALERTMANAGER"
    GRAFANA = "GRAFANA"


@unique
class AlertStatus(StrEnum):
    """`Alert.status`."""

    FIRING = "FIRING"
    RESOLVED = "RESOLVED"


@unique
class AlertMembership(StrEnum):
    """`Alert.membership` in its investigation's alert group."""

    PRIMARY = "PRIMARY"
    CORRELATED = "CORRELATED"
    LATE = "LATE"


@unique
class IntakeDisposition(StrEnum):
    """`Alert.intake_disposition`."""

    INVESTIGATED = "INVESTIGATED"
    NOT_ONBOARDED = "NOT_ONBOARDED"
    STOPPED = "STOPPED"
    CAPPED = "CAPPED"
    RATE_LIMITED = "RATE_LIMITED"
    """Interim flood guard (security review M3, until T111/T118): the alert source's cap on new
    investigations per rolling hour was reached; recorded with its service, no investigation."""


@unique
class AckSource(StrEnum):
    """`Alert.ack_source` and `Investigation.ack_source` (FR-036, R20)."""

    ALERTMANAGER_SILENCE = "ALERTMANAGER_SILENCE"
    MATTERMOST_ACKNOWLEDGE = "MATTERMOST_ACKNOWLEDGE"
    ROOTTRAIL_ACTION = "ROOTTRAIL_ACTION"


@unique
class HumanActionSource(StrEnum):
    """`Investigation.human_action_source`: investigation-level human acknowledgement."""

    MATTERMOST_ACKNOWLEDGE = "MATTERMOST_ACKNOWLEDGE"
    ROOTTRAIL_ACTION = "ROOTTRAIL_ACTION"

    @property
    def ack_source(self) -> AckSource:
        return AckSource(self.value)


@unique
class TracePhase(StrEnum):
    """`TraceStep.phase`."""

    CONTEXT = "CONTEXT"
    PLAN = "PLAN"
    GATHER = "GATHER"
    REFINE = "REFINE"
    HYPOTHESIZE = "HYPOTHESIZE"
    VERIFY = "VERIFY"
    RANK = "RANK"
    REPORT = "REPORT"
    DELIVER = "DELIVER"
    CONTROL = "CONTROL"


@unique
class TraceStepType(StrEnum):
    """`TraceStep.type`."""

    PROMPT = "PROMPT"
    MODEL_RESPONSE = "MODEL_RESPONSE"
    TOOL_CALL = "TOOL_CALL"
    TOOL_RESULT = "TOOL_RESULT"
    POLICY_DECISION = "POLICY_DECISION"
    VERIFIER_FINDING = "VERIFIER_FINDING"
    BUDGET_EVENT = "BUDGET_EVENT"
    KILL_SWITCH = "KILL_SWITCH"
    INJECTION_FLAG = "INJECTION_FLAG"
    ERROR = "ERROR"
    NOTE = "NOTE"


@unique
class EvidenceStatus(StrEnum):
    """`EvidenceItem.status`; only `OK` and `EMPTY` evidence may be cited."""

    OK = "OK"
    EMPTY = "EMPTY"
    ERROR = "ERROR"
    TIMEOUT = "TIMEOUT"
    REDACTION_FAILED = "REDACTION_FAILED"
    DENIED = "DENIED"

    @property
    def is_citable(self) -> bool:
        return self in {EvidenceStatus.OK, EvidenceStatus.EMPTY}


@unique
class SourceKind(StrEnum):
    """`EvidenceItem.source_kind`."""

    METRICS = "METRICS"
    LOGS = "LOGS"
    KUBERNETES = "KUBERNETES"
    GIT = "GIT"
    DEPLOY = "DEPLOY"
    ALERT = "ALERT"


@unique
class DataSourceKind(StrEnum):
    """`ServiceDataSource.kind`."""

    METRICS = "METRICS"
    LOGS = "LOGS"
    KUBERNETES = "KUBERNETES"
    GIT = "GIT"


@unique
class ConnectorType(StrEnum):
    """`ServiceDataSource.connector_type`."""

    PROMETHEUS = "prometheus"
    ELASTICSEARCH = "elasticsearch"
    OPENSEARCH = "opensearch"
    KUBERNETES = "kubernetes"
    GIT = "git"


@unique
class MatcherOp(StrEnum):
    """`AlertRoutingRule.matchers[].op`."""

    EQUAL = "="
    NOT_EQUAL = "!="
    REGEX = "=~"
    NOT_REGEX = "!~"


@unique
class RootCauseCategory(StrEnum):
    """`Hypothesis.category`, same enum as the import's `rootCauseCategory`."""

    DEPLOY = "DEPLOY"
    CONFIG = "CONFIG"
    CAPACITY = "CAPACITY"
    DEPENDENCY = "DEPENDENCY"
    INFRASTRUCTURE = "INFRASTRUCTURE"
    DATA = "DATA"
    CODE = "CODE"
    OTHER = "OTHER"


HIGH_BAND_MIN: Final = Decimal("0.75")
"""Lower bound of the HIGH confidence band (research R19)."""
MEDIUM_BAND_MIN: Final = Decimal("0.50")
"""Lower bound of the MEDIUM confidence band (research R19)."""


@unique
class ConfidenceBand(StrEnum):
    """`Hypothesis.confidence_band` (research R19: high ≥ 0.75, medium ≥ 0.5, low otherwise)."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"

    @classmethod
    def from_score(cls, score: Decimal | float) -> "ConfidenceBand":
        """Band of an adjusted score in [0, 1]."""
        value = Decimal(str(score)) if isinstance(score, float) else score
        if not Decimal(0) <= value <= Decimal(1):
            msg = f"score must be within [0, 1], got {score}"
            raise ValueError(msg)
        if value >= HIGH_BAND_MIN:
            return cls.HIGH
        if value >= MEDIUM_BAND_MIN:
            return cls.MEDIUM
        return cls.LOW


@unique
class VerifierVerdict(StrEnum):
    """`Hypothesis.verifier_verdict`."""

    SUPPORTED = "SUPPORTED"
    WEAKENED = "WEAKENED"
    REFUTED = "REFUTED"
    NOT_VERIFIED = "NOT_VERIFIED"


@unique
class CitationRole(StrEnum):
    """`HypothesisCitation.role`."""

    SUPPORTS = "SUPPORTS"
    CONTRADICTS = "CONTRADICTS"


@unique
class DeliveryStatus(StrEnum):
    """`DeliveryAttempt.status` (FR-023)."""

    PENDING = "PENDING"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"
    GAVE_UP = "GAVE_UP"


@unique
class DeliveryChannelType(StrEnum):
    """`DeliveryAttempt.channel_type`."""

    MATTERMOST = "MATTERMOST"


@unique
class AuditAction(StrEnum):
    """`AuditEvent.action`: exactly one value per audited event (data-model.md, FR-035)."""

    SERVICE_CREATED = "SERVICE_CREATED"
    SERVICE_UPDATED = "SERVICE_UPDATED"
    POSTING_MODE_CHANGED = "POSTING_MODE_CHANGED"
    POSTING_MODE_CHANGE_REFUSED = "POSTING_MODE_CHANGE_REFUSED"
    KILL_SWITCH_ACTIVATED = "KILL_SWITCH_ACTIVATED"
    KILL_SWITCH_RELEASED = "KILL_SWITCH_RELEASED"
    IMPORT_RUN = "IMPORT_RUN"
    RETENTION_PURGE = "RETENTION_PURGE"
    EXTERNAL_CALL = "EXTERNAL_CALL"
    EXTERNAL_CALL_BLOCKED = "EXTERNAL_CALL_BLOCKED"
    GRADE_RECORDED = "GRADE_RECORDED"
    GRADE_CHANGED = "GRADE_CHANGED"
    CALLBACK_REJECTED = "CALLBACK_REJECTED"
    WEBHOOK_AUTH_REJECTED = "WEBHOOK_AUTH_REJECTED"
    ALERT_SOURCE_RATE_LIMITED = "ALERT_SOURCE_RATE_LIMITED"
    MEMORY_PROMOTION_DECIDED = "MEMORY_PROMOTION_DECIDED"
    ASSIST_GATE_WAIVER_APPROVED = "ASSIST_GATE_WAIVER_APPROVED"
    ASSIST_GATE_WAIVER_EXPIRED = "ASSIST_GATE_WAIVER_EXPIRED"
    ASSIST_GATE_WAIVER_CANCELLED = "ASSIST_GATE_WAIVER_CANCELLED"
    LOGIN = "LOGIN"
    BENCHMARK_GATE_WAIVER_APPROVED = "BENCHMARK_GATE_WAIVER_APPROVED"
    """One approval of a release-gate waiver (T175d, Principle IV; revision 0015)."""


@unique
class AuditClassification(StrEnum):
    """`AuditEvent.classification` for external calls (US7-3, SC-005)."""

    READ = "READ"
    WRITE = "WRITE"
    BLOCKED = "BLOCKED"


@unique
class Role(StrEnum):
    """`AuditEvent.actor_role` and the application roles of the SSO session."""

    VIEWER = "VIEWER"
    OPERATOR = "OPERATOR"
    AUDITOR = "AUDITOR"


@unique
class MemoryEntryStatus(StrEnum):
    """`IncidentMemoryEntry.status` (FR-042)."""

    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


@unique
class PromotionBatchStatus(StrEnum):
    """`MemoryPromotionBatch.status` (FR-042)."""

    OPEN = "OPEN"
    EVALUATING = "EVALUATING"
    PROMOTED = "PROMOTED"
    REJECTED = "REJECTED"


@unique
class BenchmarkSuite(StrEnum):
    """`BenchmarkRun.suite`."""

    SYNTHETIC = "SYNTHETIC"
    PILOT = "PILOT"
    MEMORY_PROMOTION = "MEMORY_PROMOTION"


@unique
class BenchmarkCaseOrigin(StrEnum):
    """`BenchmarkCase.origin`."""

    IMPORTED = "IMPORTED"
    GRADED_INVESTIGATION = "GRADED_INVESTIGATION"
    SYNTHETIC = "SYNTHETIC"


@unique
class Replayability(StrEnum):
    """`BenchmarkCase.replayability`: a `LABEL_ONLY` case is scored on retrieval and category."""

    REPLAYABLE = "REPLAYABLE"
    LABEL_ONLY = "LABEL_ONLY"


@unique
class BenchmarkGateStatus(StrEnum):
    """`BenchmarkRun.gate_status` (Principle IV, T175d)."""

    PENDING = "PENDING"
    PASSED = "PASSED"
    FAILED = "FAILED"
    WAIVED = "WAIVED"


@unique
class BenchmarkRunStatus(StrEnum):
    """`BenchmarkRun.status`: the run's own lifecycle (a kill switch or error fails it)."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@unique
class BenchmarkMemoryScope(StrEnum):
    """`BenchmarkRun.memory_scope`: which incident memory the replay could retrieve (R22)."""

    NONE = "NONE"
    ACTIVE = "ACTIVE"
    ACTIVE_PLUS_BATCH = "ACTIVE_PLUS_BATCH"


@unique
class ImportRunStatus(StrEnum):
    """`ImportRun.status` (FR-033)."""

    VALIDATING = "VALIDATING"
    IMPORTING = "IMPORTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@unique
class AssistGateWaiverStatus(StrEnum):
    """`AssistGateWaiver.status` (FR-045)."""

    PENDING_APPROVAL = "PENDING_APPROVAL"
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    CANCELLED = "CANCELLED"


@unique
class WorkerCallKind(StrEnum):
    """`WorkerCall.kind` (plan P15)."""

    MCP_TOOL_CALL = "MCP_TOOL_CALL"


@unique
class WorkerCallStatus(StrEnum):
    """`WorkerCall.status` (plan P15)."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


@unique
class GradeVerdict(StrEnum):
    """`Grade.verdict` (FR-028)."""

    CORRECT = "CORRECT"
    PARTIALLY_CORRECT = "PARTIALLY_CORRECT"
    WRONG = "WRONG"


@unique
class Usefulness(StrEnum):
    """`Grade.usefulness`."""

    USEFUL = "USEFUL"
    NOT_USEFUL = "NOT_USEFUL"


@unique
class GradeChannel(StrEnum):
    """`Grade.channel`."""

    MATTERMOST = "MATTERMOST"
    WEB = "WEB"
