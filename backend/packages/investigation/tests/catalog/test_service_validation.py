"""T073: onboarding rules, checked on create and on every update (FR-034, FR-016, FR-040)."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    ConnectorType,
    DataSourceKind,
    MatcherOp,
    PostingMode,
)
from roottrail_investigation.catalog import (
    BudgetSpec,
    DataSourceSpec,
    RoutingRuleSpec,
    ServiceCatalogService,
    ServiceDefinition,
    ServiceRecord,
    config_audit,
    service_scope,
)
from roottrail_investigation.intake import RouteMatcher
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

CONNECTIONS = {"prom": "prometheus", "logs": "elasticsearch", "k8s": "kubernetes"}
NOW = datetime(2026, 12, 10, tzinfo=UTC)


def metrics() -> DataSourceSpec:
    return DataSourceSpec(
        kind=DataSourceKind.METRICS,
        connector_type=ConnectorType.PROMETHEUS,
        connection_ref="prom",
        scope={"required_matchers": [{"label": "namespace", "op": "=", "value": "demo"}]},
    )


def logs() -> DataSourceSpec:
    return DataSourceSpec(
        kind=DataSourceKind.LOGS,
        connector_type=ConnectorType.ELASTICSEARCH,
        connection_ref="logs",
        scope={"index_patterns": ["podinfo-logs-*"]},
        link_template="https://kibana.internal/app/discover",
    )


def definition(**changes: Any) -> ServiceDefinition:
    base = ServiceDefinition(
        key="podinfo",
        display_name="Podinfo demo",
        shadow_channel_ref="shadowchannel0000000000000",
        budget=BudgetSpec(max_tokens=60_000, max_tool_calls=20),
        owning_groups=("team-demo",),
        enabled=True,
        data_sources=(metrics(), logs()),
        routing_rules=(
            RoutingRuleSpec(
                priority=10,
                matchers=(RouteMatcher(label="service", op=MatcherOp.EQUAL, value="podinfo"),),
            ),
        ),
    )
    return base.model_copy(update=changes)


@pytest.fixture
def catalog() -> ServiceCatalogService:
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    return ServiceCatalogService(
        async_sessionmaker[AsyncSession](),
        AuditEventStore(redactor),
        FixedClock(NOW),
        budget=BudgetSettings(),
        connections=CONNECTIONS,
    )


def record(d: ServiceDefinition) -> ServiceRecord:
    return ServiceRecord(
        id=UUID("00000000-0000-7000-8000-000000000001"),
        version=3,
        definition=d,
        created_at=NOW,
        updated_at=NOW,
    )


def test_a_complete_definition_is_valid(catalog: ServiceCatalogService) -> None:
    assert catalog.problems(definition()) == []


@pytest.mark.parametrize(
    ("changes", "fragment"),
    [
        ({"key": "Bad_Key"}, "key must match"),
        ({"key": "x"}, "key must match"),
        ({"display_name": "  "}, "displayName is required"),
        ({"posting_mode": PostingMode.ASSIST}, "postingMode must be SHADOW"),
        ({"shadow_channel_ref": "not a channel"}, "shadowChannel"),
        ({"budget": BudgetSpec(wall_clock_s=179, max_tokens=60_000, max_tool_calls=9)}, "180-900"),
        ({"budget": BudgetSpec(wall_clock_s=901, max_tokens=60_000, max_tool_calls=9)}, "180-900"),
        (
            {"budget": BudgetSpec(max_tokens=29_999, max_tool_calls=9)},
            "maxTokens must be at least 30000",
        ),
        ({"budget": BudgetSpec(max_tokens=30_000, max_tool_calls=3)}, "maxToolCalls"),
        ({"budget": BudgetSpec(max_tokens=30_000, max_tool_calls=9, max_rounds=6)}, "maxRounds"),
        ({"confidence_threshold": Decimal("0.05")}, "confidenceThreshold"),
        ({"confidence_threshold": Decimal("0.555")}, "two decimals"),
        ({"max_investigations_per_hour": 201}, "maxInvestigationsPerHour"),
        ({"owning_groups": ()}, "at least one owning group"),
        ({"owning_groups": ("a", "a")}, "must not repeat"),
        ({"data_sources": (metrics(),)}, "one METRICS and one LOGS"),
        (
            {"data_sources": (metrics(), logs().model_copy(update={"connection_ref": "nope"}))},
            "names no configured connection",
        ),
        (
            {"data_sources": (metrics(), logs().model_copy(update={"connection_ref": "prom"}))},
            "is a prometheus connection",
        ),
        (
            {
                "data_sources": (
                    metrics(),
                    logs().model_copy(update={"connector_type": ConnectorType.PROMETHEUS}),
                )
            },
            "does not serve kind LOGS",
        ),
        (
            {"data_sources": (metrics(), logs().model_copy(update={"scope": {}}))},
            "invalid LOGS scope",
        ),
        (
            {"data_sources": (metrics(), logs().model_copy(update={"link_template": "ftp://x"}))},
            "linkTemplate",
        ),
        ({"routing_rules": (RoutingRuleSpec(priority=1),)}, "at least one matcher"),
    ],
)
def test_rule_violations_are_reported(
    catalog: ServiceCatalogService, changes: dict[str, Any], fragment: str
) -> None:
    problems = catalog.problems(definition(**changes))
    assert any(fragment in p for p in problems), problems


def test_budget_minimums_follow_the_configured_reserves() -> None:
    reserves = BudgetSettings(verifier_reserve_seconds=400, verifier_reserve_tokens=50_000)
    catalog = ServiceCatalogService(
        async_sessionmaker[AsyncSession](),
        AuditEventStore(PipelineRedactor(HmacPseudonymiser(b"k" * 32))),
        FixedClock(NOW),
        budget=reserves,
        connections=CONNECTIONS,
    )
    problems = catalog.problems(definition())
    assert any("wallClockSeconds must be at least 490" in p for p in problems)
    assert any("maxTokens must be at least 68000" in p for p in problems)


def test_a_disabled_service_may_be_saved_while_onboarding(catalog: ServiceCatalogService) -> None:
    draft = definition(enabled=False, owning_groups=(), data_sources=(), routing_rules=())
    assert catalog.problems(draft) == []


def test_update_keeps_key_and_posting_mode(catalog: ServiceCatalogService) -> None:
    current = record(definition())
    assert catalog.problems(definition(), current) == []
    problems = catalog.problems(definition(key="other"), current)
    assert any("key cannot be changed" in p for p in problems)
    assist = record(definition(posting_mode=PostingMode.ASSIST, incident_channel_ref="inc"))
    assert (
        catalog.problems(
            definition(posting_mode=PostingMode.ASSIST, incident_channel_ref="inc"), assist
        )
        == []
    )
    assert any("postingMode must be ASSIST" in p for p in catalog.problems(definition(), assist))


def test_problems_never_contain_submitted_values(catalog: ServiceCatalogService) -> None:
    secret = "hunter2-secret-value"  # noqa: S105 - a marker, not a credential
    problems = catalog.problems(
        definition(
            display_name=" ",
            data_sources=(
                metrics(),
                logs().model_copy(update={"scope": {"index_patterns": secret}}),
            ),
        )
    )
    assert problems
    assert all(secret not in p for p in problems)


def test_audit_view_and_connector_scope() -> None:
    rec = record(definition())
    audit = config_audit(rec)
    assert audit.key == "podinfo"
    assert audit.version == 3
    assert audit.data_sources[1].scope == {"index_patterns": ("podinfo-logs-*",)}
    assert audit.routing_rules[0].matchers[0].value == "podinfo"

    scope = service_scope(rec)
    assert scope.service_key == "podinfo"
    assert scope.metrics[0].data_source == "prom"
    assert scope.logs[0].index_patterns == ("podinfo-logs-*",)


# --- security review H1: routing priority range, match-all rules, restricted fields ----------


def _rule(priority: int, *matchers: tuple[str, MatcherOp, str]) -> RoutingRuleSpec:
    return RoutingRuleSpec(
        priority=priority,
        matchers=tuple(RouteMatcher(label=lbl, op=op, value=v) for lbl, op, v in matchers),
    )


@pytest.mark.parametrize("priority", [-1, 10_001])
def test_routing_priority_is_bounded(catalog: ServiceCatalogService, priority: int) -> None:
    rule = _rule(priority, ("service", MatcherOp.EQUAL, "podinfo"))
    problems = catalog.problems(definition(routing_rules=(rule,)))
    assert any("priority must be within 0-10000" in p for p in problems), problems


@pytest.mark.parametrize(
    "matchers",
    [
        (("service", MatcherOp.REGEX, ".*"),),
        (("service", MatcherOp.REGEX, ".+"),),
        (("service", MatcherOp.REGEX, "(.*)"),),
        (("service", MatcherOp.REGEX, r"[\s\S]*"),),
        (("service", MatcherOp.NOT_EQUAL, "x"),),
        (("service", MatcherOp.NOT_REGEX, "x.*"),),
        (("service", MatcherOp.REGEX, ".*"), ("team", MatcherOp.NOT_EQUAL, "")),
        (("alertname", MatcherOp.REGEX, ".+|x"), ("ns", MatcherOp.NOT_REGEX, "kube-.*")),
    ],
)
def test_rules_that_match_everything_are_rejected(
    catalog: ServiceCatalogService, matchers: tuple[tuple[str, MatcherOp, str], ...]
) -> None:
    problems = catalog.problems(definition(routing_rules=(_rule(500, *matchers),)))
    assert any("matches every alert" in p for p in problems), problems


@pytest.mark.parametrize(
    "matchers",
    [
        (("service", MatcherOp.EQUAL, "podinfo"),),
        (("service", MatcherOp.REGEX, "pod.*"),),
        (("service", MatcherOp.REGEX, ".*"), ("team", MatcherOp.EQUAL, "demo")),
    ],
)
def test_selective_rules_are_accepted(
    catalog: ServiceCatalogService, matchers: tuple[tuple[str, MatcherOp, str], ...]
) -> None:
    assert catalog.problems(definition(routing_rules=(_rule(500, *matchers),))) == []


def test_restricted_changes_name_routing_sources_and_channels(
    catalog: ServiceCatalogService,
) -> None:
    current = record(definition())
    assert catalog.restricted_changes(definition(display_name="Renamed"), current) == []
    assert catalog.restricted_changes(definition(correlation_window_s=300), current) == []
    # Decided 2026-12-12: the budget and the hourly cap stay with the platform-operator group.
    assert catalog.restricted_changes(definition(max_investigations_per_hour=5), current) == [
        "maxInvestigationsPerHour"
    ]
    for budget in (
        BudgetSpec(max_tokens=60_000, max_tool_calls=20, max_rounds=2),
        BudgetSpec(wall_clock_s=600, max_tokens=60_000, max_tool_calls=20),
        BudgetSpec(max_tokens=70_000, max_tool_calls=20),
        BudgetSpec(max_tokens=60_000, max_tool_calls=21),
    ):
        assert catalog.restricted_changes(definition(budget=budget), current) == ["budget"]
    reordered = definition(data_sources=(logs(), metrics()))
    assert catalog.restricted_changes(reordered, current) == []

    changed = catalog.restricted_changes(
        definition(
            routing_rules=(_rule(500, ("service", MatcherOp.EQUAL, "other")),),
            data_sources=(
                metrics(),
                logs().model_copy(update={"scope": {"index_patterns": ["*"]}}),
            ),
            shadow_channel_ref="otherchannel00000000000000",
            incident_channel_ref="incident000000000000000000",
        ),
        current,
    )
    assert changed == ["dataSources", "incidentChannel", "routingRules", "shadowChannel"]
    assert catalog.restricted_changes(definition(), None) == [
        "budget",
        "dataSources",
        "maxInvestigationsPerHour",
        "owningGroups",
        "routingRules",
        "shadowChannel",
    ]
    granted = definition(owning_groups=("team-demo", "attackers"))
    assert catalog.restricted_changes(granted, current) == ["owningGroups"]
    reordered_groups = record(definition(owning_groups=("a", "b")))
    assert catalog.restricted_changes(definition(owning_groups=("b", "a")), reordered_groups) == []


def test_reserved_priorities_are_a_restricted_change(catalog: ServiceCatalogService) -> None:
    low = definition(routing_rules=(_rule(5, ("service", MatcherOp.EQUAL, "podinfo")),))
    assert "routingRules" in catalog.restricted_changes(low, record(definition()))
