"""Governance settings validated at start-up by `SafetyConfigValidator` (T118, T119).

Defaults and rules are data-model.md "Deployment configuration defaults". The models only carry
types and defaults; the ranges (some of them depend on `ROOTTRAIL_PROFILE`) are checked by
`roottrail_app.config.safety_config_validator`, which reports every violation at once.

- `roottrail.benchmark.waiver.approver-groups`: the two SSO groups whose members approve
  memory-promotion, release-gate and assist-gate waivers (FR-042, FR-045). Environment:
  `ROOTTRAIL__BENCHMARK__WAIVER__APPROVER_GROUPS='["tech-lead","product-lead"]'`.
- `roottrail.posting-mode.assist-gate.*`: the SHADOW -> ASSIST gate (FR-044) and its waiver
  (FR-045, plan P19).
- `roottrail.retention.audit-days`: audit-event retention (FR-035).
- `roottrail.content-audit.*`: the monthly content-audit sample (plan P16).
- `roottrail.kpi.storm.*`: what counts as an alert storm for SC-009.
"""

from datetime import timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict


class BenchmarkWaiverSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    approver_groups: tuple[str, ...] = ("tech-lead", "product-lead")


class BenchmarkSettings(BaseModel):
    """`roottrail.benchmark.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    waiver: BenchmarkWaiverSettings = BenchmarkWaiverSettings()


class AssistGateWaiverSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    validity_days: int = 90
    pending_timeout_days: int = 7


class AssistGateSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    min_top1_accuracy: Decimal = Decimal("0.50")
    min_graded: int = 20
    lookback_days: int = 90
    waiver: AssistGateWaiverSettings = AssistGateWaiverSettings()


class PostingModeSettings(BaseModel):
    """`roottrail.posting-mode.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    assist_gate: AssistGateSettings = AssistGateSettings()


class RetentionSettings(BaseModel):
    """`roottrail.retention.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audit_days: int = 2557


class ContentAuditSettings(BaseModel):
    """`roottrail.content-audit.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule: str = "0 4 1 * *"
    sample_size: int = 200


class KpiStormSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    window: timedelta = timedelta(minutes=10)
    min_notifications: int = 20


class KpiSettings(BaseModel):
    """`roottrail.kpi.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    storm: KpiStormSettings = KpiStormSettings()
