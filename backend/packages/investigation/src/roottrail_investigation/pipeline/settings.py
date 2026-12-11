"""Pipeline settings (filled by ``roottrail_app.config``; defaults per data-model.md)."""

from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["PipelineSettings"]


class PipelineSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    unverified_confidence_cap: Annotated[Decimal, Field(ge=0, le=Decimal("0.49"))] = Decimal("0.49")
    """``roottrail.verification.unverified-confidence-cap`` (0.0-0.49, FR-037, R19)."""
    conflict_margin: Annotated[Decimal, Field(gt=0, le=Decimal("0.5"))] = Decimal("0.1")
    """Hypotheses within this score of the leader are verified too (R1 VERIFY, spec edge case)."""
    verifier_max_targets: Annotated[int, Field(ge=1, le=5)] = 3
    """At most this many hypotheses in the first VERIFY pass (the reserve is sized for 3)."""
    verifier_max_falsification_queries: Annotated[int, Field(ge=0, le=8)] = 3
    per_call_timeout_s: Annotated[float, Field(gt=0)] = 30.0
    max_results_per_query: Annotated[int, Field(ge=1, le=10_000)] = 500
    model_max_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    """Attempts per model call while the model is unavailable/overloaded (T065a)."""
    model_backoff_initial_s: Annotated[float, Field(gt=0)] = 1.0
    model_backoff_max_s: Annotated[float, Field(gt=0)] = 15.0
    min_call_seconds: Annotated[float, Field(gt=0)] = 5.0
    """A retry is attempted only if this much time is left after the backoff wait."""
    hypothesize_floor_tokens: Annotated[int, Field(ge=0)] = 4_000
    """PLAN/REFINE stop gathering when fewer main-phase tokens than this would remain, so
    HYPOTHESIZE can still run (FR-016: budget exhaustion jumps to HYPOTHESIZE → VERIFY)."""
    hypothesize_floor_seconds: Annotated[int, Field(ge=0)] = 20
    similar_incident_limit: Annotated[int, Field(ge=0, le=10)] = 3
    summary_max_chars: Annotated[int, Field(ge=200, le=16_384)] = 2_500
    """Per-evidence summary shown to the model and stored as ``EvidenceItem.result_summary``."""
    result_body_max_bytes: Annotated[int, Field(ge=1_024, le=4_194_304)] = 262_144
    use_summarizer: bool = True
    routes_fingerprint: str = ""
    """Config hash of the model routes in force (from ``ModelProfilesSettings``); combined with
    the prompt template ids and the schema hash into ``Investigation.model_routing_version``."""
