"""Append-only, hash-chained investigation trace and audit log (research R10, FR-025, FR-035).

Only this sub-package writes ``trace_step``, ``evidence_item`` and ``audit_event`` (research R21
rule 4); audit
events are built only through the typed builders in ``audit_events``.
"""

from roottrail_safety.trace.audit_event_store import AUDIT_CHAIN_LOCK_KEY, AuditEventStore
from roottrail_safety.trace.audit_events import (
    SYSTEM_ACTOR,
    AlertSourceRateLimitedAudit,
    AuditEvents,
    BenchmarkGateWaiverApprovalAudit,
    CallbackRejectedAudit,
    CallbackRejectReason,
    DataSourceAudit,
    ExternalCallAudit,
    GateFigures,
    GradeAudit,
    ImportRunAudit,
    KillSwitchAudit,
    LoginAudit,
    MatcherAudit,
    MemoryPromotionAudit,
    MemoryWaiverApprovalAudit,
    PostingModeAudit,
    RejectionFloodSummaryAudit,
    RetentionPurgeAudit,
    RoutingRuleAudit,
    ServiceConfigAudit,
    WaiverApprovedAudit,
    WaiverCancelledAudit,
    WaiverExpiredAudit,
    WaiverExpiryOutcome,
    WebhookAuthRejectedAudit,
    WebhookAuthRejectReason,
)
from roottrail_safety.trace.audit_flood_limiter import (
    DEFAULT_REJECTION_AUDIT_CAP,
    REJECTION_AUDIT_WINDOW,
    AuditFloodLimiter,
    FloodDecision,
    FloodSummary,
    FloodVerdict,
)
from roottrail_safety.trace.chain_building import DEFAULT_MAX_CONTENT_BYTES
from roottrail_safety.trace.chain_verifier import ChainProblem, ChainReport, ChainVerifier
from roottrail_safety.trace.context import current_phase, phase_scope
from roottrail_safety.trace.evidence_item_store import EvidenceItemRow, EvidenceItemStore
from roottrail_safety.trace.hash_chain import GENESIS_HASH, canonical_json, chain_hash
from roottrail_safety.trace.models import (
    AuditEvent,
    AuditEventDraft,
    AuditPayload,
    ContentScrubber,
    TraceStep,
    TraceStepDraft,
)
from roottrail_safety.trace.trace_retention_purger import (
    AuditAnchor,
    PartitionPurge,
    RetentionPurgeError,
    TraceRetentionPurger,
)
from roottrail_safety.trace.trace_step_store import TraceStepStore, TraceWriteError
from roottrail_safety.trace.tracing_connector import TracingConnector
from roottrail_safety.trace.writer import (
    InMemoryTraceWriter,
    SessionTraceWriter,
    TraceRedactionFailureSink,
    TraceWriter,
)

__all__ = [
    "AUDIT_CHAIN_LOCK_KEY",
    "DEFAULT_MAX_CONTENT_BYTES",
    "DEFAULT_REJECTION_AUDIT_CAP",
    "GENESIS_HASH",
    "REJECTION_AUDIT_WINDOW",
    "SYSTEM_ACTOR",
    "AlertSourceRateLimitedAudit",
    "AuditAnchor",
    "AuditEvent",
    "AuditEventDraft",
    "AuditEventStore",
    "AuditEvents",
    "AuditFloodLimiter",
    "AuditPayload",
    "BenchmarkGateWaiverApprovalAudit",
    "CallbackRejectReason",
    "CallbackRejectedAudit",
    "ChainProblem",
    "ChainReport",
    "ChainVerifier",
    "ContentScrubber",
    "DataSourceAudit",
    "EvidenceItemRow",
    "EvidenceItemStore",
    "ExternalCallAudit",
    "FloodDecision",
    "FloodSummary",
    "FloodVerdict",
    "GateFigures",
    "GradeAudit",
    "ImportRunAudit",
    "InMemoryTraceWriter",
    "KillSwitchAudit",
    "LoginAudit",
    "MatcherAudit",
    "MemoryPromotionAudit",
    "MemoryWaiverApprovalAudit",
    "PartitionPurge",
    "PostingModeAudit",
    "RejectionFloodSummaryAudit",
    "RetentionPurgeAudit",
    "RetentionPurgeError",
    "RoutingRuleAudit",
    "ServiceConfigAudit",
    "SessionTraceWriter",
    "TraceRedactionFailureSink",
    "TraceRetentionPurger",
    "TraceStep",
    "TraceStepDraft",
    "TraceStepStore",
    "TraceWriteError",
    "TraceWriter",
    "TracingConnector",
    "WaiverApprovedAudit",
    "WaiverCancelledAudit",
    "WaiverExpiredAudit",
    "WaiverExpiryOutcome",
    "WebhookAuthRejectReason",
    "WebhookAuthRejectedAudit",
    "canonical_json",
    "chain_hash",
    "current_phase",
    "phase_scope",
]
