"""``VerifierFinding`` (role: verifier)."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from roottrail_investigation.pipeline.schemas.base import EvidenceLabel, SchemaModel
from roottrail_investigation.pipeline.schemas.query_plan import QueryPlan

__all__ = ["Prediction", "VerdictName", "VerifierFinding"]

VerdictName = Literal["SUPPORTED", "WEAKENED", "REFUTED"]


class Prediction(BaseModel):
    # No extra="forbid": the contract's schema does not close this object.

    model_config = ConfigDict(frozen=True)

    prediction: str
    status: Literal["CONFIRMED", "CONTRADICTED", "UNTESTED"]
    evidence: list[EvidenceLabel]


class VerifierFinding(SchemaModel):
    model_config = ConfigDict(json_schema_extra={"$id": "roottrail/verifier-finding/v1"})

    hypothesis_rank: Annotated[int, Field(ge=1)]
    predictions: Annotated[list[Prediction], Field(max_length=6)]
    falsification_queries: QueryPlan | SkipJsonSchema[None] = None
    verdict: VerdictName
    contradicting_evidence: list[EvidenceLabel]
    notes: Annotated[str, Field(max_length=1200)]
