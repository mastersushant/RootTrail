"""T017, T019-T024: CHECK constraints of enum columns equal the domain StrEnums (needs Docker)."""

import re
from enum import StrEnum

import pytest

from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_domain.model import (
    AckSource,
    AlertMembership,
    AlertSourceType,
    AlertStatus,
    AuditAction,
    AuditClassification,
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
)

pytestmark = pytest.mark.integration

COLUMNS: list[tuple[str, str, type[StrEnum]]] = [
    ("service", "posting_mode", PostingMode),
    ("service_data_source", "kind", DataSourceKind),
    ("service_data_source", "connector_type", ConnectorType),
    ("alert_routing_rule", "source_type", AlertSourceType),
    ("investigation", "status", InvestigationStatus),
    ("investigation", "outcome", Outcome),
    ("investigation", "not_investigated_reason", NotInvestigatedReason),
    ("investigation", "verification_status", VerificationStatus),
    ("investigation", "exhausted_limit", ExhaustedLimit),
    ("investigation", "ack_source", AckSource),
    ("investigation", "human_action_source", HumanActionSource),
    ("alert", "source_type", AlertSourceType),
    ("alert", "severity", Severity),
    ("alert", "status", AlertStatus),
    ("alert", "membership", AlertMembership),
    ("alert", "intake_disposition", IntakeDisposition),
    ("alert", "ack_source", AckSource),
    ("trace_step", "phase", TracePhase),
    ("trace_step", "type", TraceStepType),
    ("evidence_item", "source_kind", SourceKind),
    ("evidence_item", "status", EvidenceStatus),
    ("audit_event", "actor_role", Role),
    ("audit_event", "action", AuditAction),
    ("audit_event", "classification", AuditClassification),
    ("hypothesis", "category", RootCauseCategory),
    ("hypothesis", "confidence_band", ConfidenceBand),
    ("hypothesis", "verifier_verdict", VerifierVerdict),
    ("hypothesis_citation", "role", CitationRole),
    ("rca_report", "outcome", Outcome),
    ("delivery_attempt", "channel_type", DeliveryChannelType),
    ("delivery_attempt", "status", DeliveryStatus),
    ("delivery_attempt", "posting_mode_at_delivery", PostingMode),
    ("grade", "verdict", GradeVerdict),
    ("grade", "actual_category", RootCauseCategory),
    ("grade", "usefulness", Usefulness),
    ("grade", "channel", GradeChannel),
    ("incident_memory_entry", "outcome", Outcome),
    ("incident_memory_entry", "verification_status", VerificationStatus),
    ("incident_memory_entry", "root_cause_category", RootCauseCategory),
    ("incident_memory_entry", "grade_verdict", GradeVerdict),
    ("incident_memory_entry", "status", MemoryEntryStatus),
    ("memory_promotion_batch", "status", PromotionBatchStatus),
]

_LITERAL = re.compile(r"'([^']*)'::text")


@pytest.mark.parametrize(
    ("table", "column", "enum"), COLUMNS, ids=[f"{t}.{c}" for t, c, _ in COLUMNS]
)
def test_check_constraint_matches_enum(
    postgres: RoottrailPostgres, table: str, column: str, enum: type[StrEnum]
) -> None:
    with postgres.connect() as conn:
        rows = conn.execute(
            """
            SELECT pg_get_constraintdef(c.oid)
              FROM pg_constraint c
              JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
             WHERE c.conrelid = %s::regclass AND c.contype = 'c'
               AND cardinality(c.conkey) = 1 AND a.attname = %s
            """,
            (f"roottrail.{table}", column),
        ).fetchall()
    assert len(rows) == 1, rows
    values = set(_LITERAL.findall(str(rows[0][0])))
    assert values == {member.value for member in enum}
