"""Thresholds of the SHADOW -> ASSIST accuracy gate (FR-044, T150a).

`roottrail.posting-mode.assist-gate.min-top1-accuracy` (default 0.50), `.min-graded` (default 20)
and `.lookback-days` (default 90). `roottrail_app` builds them from its settings
(`Settings.posting_mode.assist_gate`); the start-up floor (0.50 / 20 unless `ROOTTRAIL_PROFILE` is
`local` or `test`) is checked there by `SafetyConfigValidator` (T119).
"""

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class AssistGateThresholds(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    min_top1_accuracy: Decimal = Field(default=Decimal("0.50"), ge=0, le=1)
    min_graded: int = Field(default=20, ge=1)
    lookback_days: int = Field(default=90, ge=1)
