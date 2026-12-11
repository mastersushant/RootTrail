"""``ReportSummary`` (role: summarizer).

Research R1 step 8 allows an optional summarizer call for a two-sentence summary "that may only
reference hypothesis IDs". The contract defines no schema for it, so this one is RootTrail's own:
each sentence names the hypotheses (``H1``..``H5``, the RCA ranks) it is about; a sentence without
a valid hypothesis reference, and any URL, is stripped by the renderer (FR-021, R2 item 4).
"""

from typing import Annotated

from pydantic import ConfigDict, Field, StringConstraints

from roottrail_investigation.pipeline.schemas.base import SchemaModel

__all__ = ["HypothesisRef", "ReportSummary", "SummarySentence"]

HypothesisRef = Annotated[str, StringConstraints(pattern=r"^H[1-5]$")]


class SummarySentence(SchemaModel):
    text: Annotated[str, Field(max_length=300)]
    hypotheses: Annotated[list[HypothesisRef], Field(min_length=1, max_length=5)]


class ReportSummary(SchemaModel):
    model_config = ConfigDict(json_schema_extra={"$id": "roottrail/report-summary/v1"})

    sentences: Annotated[list[SummarySentence], Field(max_length=2)]
