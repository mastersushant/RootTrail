"""Service onboarding values (data-model.md `Service`, `ServiceDataSource`, `AlertRoutingRule`).

These types carry shapes only; every domain rule (ranges, budget minimums, the enabling conditions,
configured connections, scopes) is checked by `ServiceCatalogService`, which reports all violations
at once.
"""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from roottrail_domain.model import (
    AlertSourceType,
    BudgetLimits,
    ConnectorType,
    DataSourceKind,
    PostingMode,
    ServiceSnapshot,
)
from roottrail_investigation.intake.alert_router import RouteMatcher


class _Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DataSourceSpec(_Value):
    kind: DataSourceKind
    connector_type: ConnectorType
    connection_ref: str
    scope: dict[str, Any] = Field(default_factory=dict[str, Any])
    link_template: str | None = None


class RoutingRuleSpec(_Value):
    priority: int = 0
    source_type: AlertSourceType | None = None
    matchers: tuple[RouteMatcher, ...] = ()


class BudgetSpec(_Value):
    wall_clock_s: int = 480
    max_tokens: int
    max_tool_calls: int
    max_rounds: int = 3


class ServiceDefinition(_Value):
    """What an operator declares when onboarding or updating a service (FR-034)."""

    key: str
    display_name: str
    posting_mode: PostingMode = PostingMode.SHADOW
    shadow_channel_ref: str
    incident_channel_ref: str | None = None
    budget: BudgetSpec
    correlation_window_s: int = 600
    confidence_threshold: Decimal = Decimal("0.50")
    lookback_telemetry_min: int = 60
    lookback_changes_h: int = 24
    owning_groups: tuple[str, ...] = ()
    enabled: bool = False
    max_investigations_per_hour: int = 20
    data_sources: tuple[DataSourceSpec, ...] = ()
    routing_rules: tuple[RoutingRuleSpec, ...] = ()


class ServiceRecord(_Value):
    """A stored service with its data sources and routing rules."""

    id: UUID
    version: int
    definition: ServiceDefinition
    redaction_profile: dict[str, Any] = Field(default_factory=dict[str, Any])
    kill_switch_active: bool = False
    created_at: datetime
    updated_at: datetime

    def snapshot(self) -> ServiceSnapshot:
        """The `ServiceCatalog` port view."""
        d = self.definition
        return ServiceSnapshot(
            id=self.id,
            key=d.key,
            display_name=d.display_name,
            posting_mode=d.posting_mode,
            shadow_channel_ref=d.shadow_channel_ref,
            incident_channel_ref=d.incident_channel_ref,
            budget=BudgetLimits(
                wall_clock_s=d.budget.wall_clock_s,
                max_tokens=d.budget.max_tokens,
                max_tool_calls=d.budget.max_tool_calls,
                max_rounds=d.budget.max_rounds,
            ),
            correlation_window_s=d.correlation_window_s,
            confidence_threshold=d.confidence_threshold,
            lookback_telemetry_min=d.lookback_telemetry_min,
            lookback_changes_h=d.lookback_changes_h,
            owning_groups=frozenset(d.owning_groups),
            max_investigations_per_hour=d.max_investigations_per_hour,
            enabled=d.enabled,
            version=self.version,
        )
