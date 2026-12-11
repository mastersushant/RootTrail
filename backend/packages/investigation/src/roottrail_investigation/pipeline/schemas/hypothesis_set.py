"""``HypothesisSet`` (role: analyst)."""

from typing import Annotated

from pydantic import ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from roottrail_domain.model import RootCauseCategory
from roottrail_investigation.pipeline.schemas.base import EvidenceLabel, SchemaModel

__all__ = ["HypothesisOut", "HypothesisSet", "RootCauseCategory"]


class HypothesisOut(SchemaModel):
    claim: Annotated[str, Field(max_length=400)]
    mechanism: Annotated[str, Field(max_length=1200)]
    category: RootCauseCategory
    """Same enum as the import ``rootCauseCategory`` (``roottrail_domain.model``)."""
    citations: Annotated[list[EvidenceLabel], Field(min_length=1)]
    from_memory_entry: str | None = None
    """Optional, nullable: the lead id (``M1``..) or memory entry id this hypothesis follows."""
    confidence: Annotated[float, Field(ge=0, le=1)]
    next_steps: Annotated[list[Annotated[str, Field(max_length=300)]], Field(max_length=5)]


class HypothesisSet(SchemaModel):
    model_config = ConfigDict(json_schema_extra={"$id": "roottrail/hypothesis-set/v1"})

    hypotheses: Annotated[list[HypothesisOut], Field(max_length=5)]
    insufficient_evidence: bool | SkipJsonSchema[None] = None
    """Optional, not nullable in the schema."""
