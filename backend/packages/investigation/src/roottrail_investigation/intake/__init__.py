"""Alert intake: source normalisers, routing to services, and the intake transaction (FR-001..4)."""

from roottrail_investigation.intake.alert_intake_service import (
    FLOOD_WINDOW,
    AlertIntakeService,
    IntakeDispositionResult,
    IntakeKillSwitch,
    IntakeResult,
    KillSwitchView,
    SourcePolicy,
)
from roottrail_investigation.intake.alert_record import (
    MAX_ALERTS_PER_NOTIFICATION,
    InvalidAlertPayloadError,
    NormalisedAlert,
)
from roottrail_investigation.intake.alert_router import AlertRouter, RouteMatcher, RoutingRule
from roottrail_investigation.intake.alertmanager_normaliser import AlertmanagerNormaliser
from roottrail_investigation.intake.grafana_normaliser import GrafanaNormaliser
from roottrail_investigation.intake.intake_store import (
    IntakeStore,
    IntakeUnitOfWork,
    SqlIntakeStore,
    sql_intake_unit_of_work,
)

__all__ = [
    "FLOOD_WINDOW",
    "MAX_ALERTS_PER_NOTIFICATION",
    "AlertIntakeService",
    "AlertRouter",
    "AlertmanagerNormaliser",
    "GrafanaNormaliser",
    "IntakeDispositionResult",
    "IntakeKillSwitch",
    "IntakeResult",
    "IntakeStore",
    "IntakeUnitOfWork",
    "InvalidAlertPayloadError",
    "KillSwitchView",
    "NormalisedAlert",
    "RouteMatcher",
    "RoutingRule",
    "SourcePolicy",
    "SqlIntakeStore",
    "sql_intake_unit_of_work",
]
