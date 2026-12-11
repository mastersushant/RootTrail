"""Common base of the agent structured outputs (contracts/agent-structured-outputs.md)."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints
from pydantic.alias_generators import to_camel

__all__ = ["EvidenceLabel", "SchemaModel"]


class SchemaModel(BaseModel):
    """Closed (``additionalProperties: false``), frozen; snake_case attributes, camelCase JSON."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, alias_generator=to_camel, populate_by_name=True
    )


EvidenceLabel = Annotated[str, StringConstraints(pattern=r"^E[0-9]+$")]
"""A citation: the label of an evidence item of this investigation (``E1``..``En``)."""
