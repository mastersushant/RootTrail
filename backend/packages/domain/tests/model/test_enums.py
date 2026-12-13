"""T017: domain enums match the enum values of data-model.md exactly."""

from decimal import Decimal
from enum import StrEnum

import pytest

from roottrail_domain.model import (
    AckSource,
    AlertMembership,
    AlertSourceType,
    AlertStatus,
    AssistGateWaiverStatus,
    AuditAction,
    AuditClassification,
    BenchmarkSuite,
    CitationRole,
    ConfidenceBand,
    ConnectorType,
    DataSourceKind,
    DeliveryChannelType,
    DeliveryStatus,
    EvidenceStatus,
    ExhaustedLimit,
    GradeChannel,
    GradeVerdict,
    HumanActionSource,
    IntakeDisposition,
    InvestigationStatus,
    MatcherOp,
    MemoryEntryStatus,
    NotInvestigatedReason,
    Outcome,
    PostingMode,
    PromotionBatchStatus,
    Role,
    RootCauseCategory,
    Severity,
    SourceKind,
    TracePhase,
    TraceStepType,
    Usefulness,
    VerificationStatus,
    VerifierVerdict,
    WorkerCallKind,
    WorkerCallStatus,
)

EXPECTED: list[tuple[type[StrEnum], list[str]]] = [
    (PostingMode, ["SHADOW", "ASSIST"]),
    (
        InvestigationStatus,
        [
            "RECEIVED",
            "QUEUED",
            "RUNNING",
            "REPORTING",
            "COMPLETED",
            "HALTED",
            "FAILED",
            "NOT_INVESTIGATED",
            "PURGED",
        ],
    ),
    (NotInvestigatedReason, ["STOPPED", "CAPPED"]),
    (Outcome, ["RCA", "INSUFFICIENT_EVIDENCE", "PARTIAL_BUDGET", "FAILED"]),
    (
        VerificationStatus,
        ["VERIFIED", "UNVERIFIED_KILL_SWITCH", "UNVERIFIED_DEADLINE", "NOT_APPLICABLE"],
    ),
    (ExhaustedLimit, ["WALL_CLOCK", "TOKENS", "TOOL_CALLS"]),
    (AlertSourceType, ["ALERTMANAGER", "GRAFANA"]),
    (AlertStatus, ["FIRING", "RESOLVED"]),
    (AlertMembership, ["PRIMARY", "CORRELATED", "LATE"]),
    (IntakeDisposition, ["INVESTIGATED", "NOT_ONBOARDED", "STOPPED", "CAPPED", "RATE_LIMITED"]),
    (AckSource, ["ALERTMANAGER_SILENCE", "MATTERMOST_ACKNOWLEDGE", "ROOTTRAIL_ACTION"]),
    (HumanActionSource, ["MATTERMOST_ACKNOWLEDGE", "ROOTTRAIL_ACTION"]),
    (Severity, ["CRITICAL", "HIGH", "WARNING", "INFO", "UNKNOWN"]),
    (
        TracePhase,
        [
            "CONTEXT",
            "PLAN",
            "GATHER",
            "REFINE",
            "HYPOTHESIZE",
            "VERIFY",
            "RANK",
            "REPORT",
            "DELIVER",
            "CONTROL",
        ],
    ),
    (
        TraceStepType,
        [
            "PROMPT",
            "MODEL_RESPONSE",
            "TOOL_CALL",
            "TOOL_RESULT",
            "POLICY_DECISION",
            "VERIFIER_FINDING",
            "BUDGET_EVENT",
            "KILL_SWITCH",
            "INJECTION_FLAG",
            "ERROR",
            "NOTE",
        ],
    ),
    (EvidenceStatus, ["OK", "EMPTY", "ERROR", "TIMEOUT", "REDACTION_FAILED", "DENIED"]),
    (SourceKind, ["METRICS", "LOGS", "KUBERNETES", "GIT", "DEPLOY", "ALERT"]),
    (DataSourceKind, ["METRICS", "LOGS", "KUBERNETES", "GIT"]),
    (ConnectorType, ["prometheus", "elasticsearch", "opensearch", "kubernetes", "git"]),
    (MatcherOp, ["=", "!=", "=~", "!~"]),
    (
        RootCauseCategory,
        ["DEPLOY", "CONFIG", "CAPACITY", "DEPENDENCY", "INFRASTRUCTURE", "DATA", "CODE", "OTHER"],
    ),
    (ConfidenceBand, ["HIGH", "MEDIUM", "LOW"]),
    (VerifierVerdict, ["SUPPORTED", "WEAKENED", "REFUTED", "NOT_VERIFIED"]),
    (CitationRole, ["SUPPORTS", "CONTRADICTS"]),
    (DeliveryStatus, ["PENDING", "DELIVERED", "FAILED", "GAVE_UP"]),
    (DeliveryChannelType, ["MATTERMOST"]),
    (
        AuditAction,
        [
            "SERVICE_CREATED",
            "SERVICE_UPDATED",
            "POSTING_MODE_CHANGED",
            "POSTING_MODE_CHANGE_REFUSED",
            "KILL_SWITCH_ACTIVATED",
            "KILL_SWITCH_RELEASED",
            "IMPORT_RUN",
            "RETENTION_PURGE",
            "EXTERNAL_CALL",
            "EXTERNAL_CALL_BLOCKED",
            "GRADE_RECORDED",
            "GRADE_CHANGED",
            "CALLBACK_REJECTED",
            "WEBHOOK_AUTH_REJECTED",
            "ALERT_SOURCE_RATE_LIMITED",
            "MEMORY_PROMOTION_DECIDED",
            "ASSIST_GATE_WAIVER_APPROVED",
            "ASSIST_GATE_WAIVER_EXPIRED",
            "ASSIST_GATE_WAIVER_CANCELLED",
            "LOGIN",
            "BENCHMARK_GATE_WAIVER_APPROVED",
        ],
    ),
    (AuditClassification, ["READ", "WRITE", "BLOCKED"]),
    (Role, ["VIEWER", "OPERATOR", "AUDITOR"]),
    (MemoryEntryStatus, ["PENDING", "ACTIVE", "REJECTED", "SUPERSEDED"]),
    (PromotionBatchStatus, ["OPEN", "EVALUATING", "PROMOTED", "REJECTED"]),
    (BenchmarkSuite, ["SYNTHETIC", "PILOT", "MEMORY_PROMOTION"]),
    (
        AssistGateWaiverStatus,
        ["PENDING_APPROVAL", "ACTIVE", "EXPIRED", "SUPERSEDED", "CANCELLED"],
    ),
    (WorkerCallKind, ["MCP_TOOL_CALL"]),
    (
        WorkerCallStatus,
        ["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT"],
    ),
    (GradeVerdict, ["CORRECT", "PARTIALLY_CORRECT", "WRONG"]),
    (Usefulness, ["USEFUL", "NOT_USEFUL"]),
    (GradeChannel, ["MATTERMOST", "WEB"]),
]


@pytest.mark.parametrize(("enum", "values"), EXPECTED, ids=lambda e: getattr(e, "__name__", ""))
def test_enum_values_match_data_model(enum: type[StrEnum], values: list[str]) -> None:
    assert [member.value for member in enum] == values


def test_values_are_their_own_string() -> None:
    assert str(InvestigationStatus.QUEUED) == "QUEUED"
    assert InvestigationStatus("QUEUED") is InvestigationStatus.QUEUED


@pytest.mark.parametrize(
    ("raw", "expected", "rank"),
    [
        ("critical", Severity.CRITICAL, 1),
        ("CRITICAL", Severity.CRITICAL, 1),
        ("high", Severity.HIGH, 2),
        ("error", Severity.HIGH, 2),
        ("warning", Severity.WARNING, 3),
        (" Warning ", Severity.WARNING, 3),
        ("info", Severity.INFO, 4),
        ("sev1", Severity.UNKNOWN, 5),
        ("", Severity.UNKNOWN, 5),
        (None, Severity.UNKNOWN, 5),
    ],
)
def test_severity_normalisation_and_rank(raw: str | None, expected: Severity, rank: int) -> None:
    severity = Severity.normalise(raw)
    assert severity is expected
    assert severity.rank == rank


def test_severity_from_rank_roundtrip() -> None:
    for severity in Severity:
        assert Severity.from_rank(severity.rank) is severity
    with pytest.raises(ValueError, match="severity rank"):
        Severity.from_rank(0)


def test_confidence_band_from_score() -> None:
    assert ConfidenceBand.from_score(0.80) is ConfidenceBand.HIGH
    assert ConfidenceBand.from_score(0.75) is ConfidenceBand.HIGH
    assert ConfidenceBand.from_score(Decimal("0.74")) is ConfidenceBand.MEDIUM
    assert ConfidenceBand.from_score(0.50) is ConfidenceBand.MEDIUM
    assert ConfidenceBand.from_score(0.49) is ConfidenceBand.LOW
    with pytest.raises(ValueError, match="score"):
        ConfidenceBand.from_score(1.01)
