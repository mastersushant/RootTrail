"""Structured outputs of the model roles (contracts/agent-structured-outputs.md, research R1/R2)."""

from roottrail_investigation.pipeline.schemas.base import EvidenceLabel, SchemaModel
from roottrail_investigation.pipeline.schemas.hypothesis_set import (
    HypothesisOut,
    HypothesisSet,
    RootCauseCategory,
)
from roottrail_investigation.pipeline.schemas.models import (
    SCHEMA_FILES,
    check_hypothesis_set,
    check_verifier_finding,
    committed_schema,
    generated_schema,
    schemas_fingerprint,
    unknown_labels,
)
from roottrail_investigation.pipeline.schemas.query_plan import (
    TOOL_NAMES,
    QueryIntent,
    QueryPlan,
    ToolName,
)
from roottrail_investigation.pipeline.schemas.report_summary import (
    HypothesisRef,
    ReportSummary,
    SummarySentence,
)
from roottrail_investigation.pipeline.schemas.verifier_finding import (
    Prediction,
    VerdictName,
    VerifierFinding,
)

__all__ = [
    "SCHEMA_FILES",
    "TOOL_NAMES",
    "EvidenceLabel",
    "HypothesisOut",
    "HypothesisRef",
    "HypothesisSet",
    "Prediction",
    "QueryIntent",
    "QueryPlan",
    "ReportSummary",
    "RootCauseCategory",
    "SchemaModel",
    "SummarySentence",
    "ToolName",
    "VerdictName",
    "VerifierFinding",
    "check_hypothesis_set",
    "check_verifier_finding",
    "committed_schema",
    "generated_schema",
    "schemas_fingerprint",
    "unknown_labels",
]
