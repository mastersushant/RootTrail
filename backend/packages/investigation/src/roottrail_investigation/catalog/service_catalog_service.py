"""Service onboarding and configuration changes (FR-034, FR-016, FR-040, data-model.md `Service`).

Every rule is checked on create and on every update, all violations reported at once
(`ServiceValidationError`). Each change is one transaction with its `SERVICE_CREATED` /
`SERVICE_UPDATED` audit event (before/after configuration). `Service.version` is the optimistic
lock. The posting mode is changed only through the assist gate (`PUT .../posting-mode`, T150), so
onboarding creates `SHADOW` services and an update must keep the current mode.

Also the `ServiceCatalog` port (configuration in force) for the rest of the investigation package.
"""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from decimal import Decimal
from typing import Final, cast
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.clock import Clock
from roottrail_domain.errors import (
    AccessDeniedError,
    ConflictError,
    NotFoundError,
    OptimisticLockError,
    ValidationFailedError,
)
from roottrail_domain.model import (
    SERVICE_KEY_PATTERN,
    ConnectorType,
    DataSourceKind,
    MatcherOp,
    PostingMode,
    Role,
    ServiceScope,
    ServiceSnapshot,
)
from roottrail_investigation.catalog.connector_scope import ScopeError, scope_entry
from roottrail_investigation.catalog.models import ServiceDefinition, ServiceRecord
from roottrail_investigation.catalog.service_repository import ServiceRepository
from roottrail_investigation.intake.alert_router import RouteMatcher
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.trace import (
    AuditEvents,
    AuditEventStore,
    DataSourceAudit,
    MatcherAudit,
    RoutingRuleAudit,
    ServiceConfigAudit,
)

WALL_CLOCK_RANGE: Final = (180, 900)
ROUNDS_RANGE: Final = (1, 5)
CONFIDENCE_RANGE: Final = (Decimal("0.10"), Decimal("0.95"))
HOURLY_CAP_RANGE: Final = (1, 200)
MAX_DISPLAY_NAME: Final = 200
MAX_GROUP_NAME: Final = 256
MAX_LINK_TEMPLATE: Final = 2048
PRIORITY_RANGE: Final = (0, 10_000)
RESERVED_PRIORITY_FLOOR: Final = 100
"""Routing priorities below this win over every team's rules and are reserved for the
platform-operator group (security review H1, interim until T108)."""
RESTRICTED_FIELDS: Final = (
    "budget",
    "dataSources",
    "incidentChannel",
    "maxInvestigationsPerHour",
    "owningGroups",
    "routingRules",
    "shadowChannel",
)
"""What only the platform-operator group may change (security review H1, research R14): which
alerts a service claims, which data it may read, where its posts go, who is granted access, and
(decided 2026-12-12) how much each investigation may spend (`budget`, every field) and how many
investigations an hour it may start (`maxInvestigationsPerHour`). Owners may be allowed the
channels only (`owner_changeable`)."""
_WILDCARD_PROBES: Final = (
    "x",
    "0",
    "-",
    "Z9",
    "podinfo",
    "checkout.svc",
    "UPPER_case",
    "kube-system",
    "zz-unlikely-roottrail-probe-7f3a",
    "Ünïcode wert",
    "p" * 120,
)
CHANNEL_REF: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CONNECTION_REF: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")

_KIND_CONNECTORS: Final[Mapping[DataSourceKind, frozenset[ConnectorType]]] = {
    DataSourceKind.METRICS: frozenset({ConnectorType.PROMETHEUS}),
    DataSourceKind.LOGS: frozenset({ConnectorType.ELASTICSEARCH, ConnectorType.OPENSEARCH}),
    DataSourceKind.KUBERNETES: frozenset({ConnectorType.KUBERNETES}),
    DataSourceKind.GIT: frozenset({ConnectorType.GIT}),
}


class ServiceValidationError(ValidationFailedError):
    """The definition violates onboarding rules; `problems` name fields and rules, no content."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("the service definition is not valid")
        self.problems = tuple(problems)


class ServiceKeyTakenError(ConflictError):
    def __init__(self) -> None:
        super().__init__("a service with this key exists")


class RestrictedChangeError(AccessDeniedError):
    """The change touches fields only the platform-operator group may change (`fields`)."""

    def __init__(self, fields: Sequence[str]) -> None:
        super().__init__("only the platform-operator group may change " + ", ".join(fields))
        self.fields = tuple(fields)


class ServiceCatalogService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        audit: AuditEventStore,
        clock: Clock,
        *,
        budget: BudgetSettings | None = None,
        connections: Mapping[str, str] | None = None,
    ) -> None:
        """`connections`: the configured connector connections (`roottrail.connectors`), name →
        connector type; a data source's `connection_ref` must name one of the matching type."""
        self._sessions = sessions
        self._audit = audit
        self._clock = clock
        self._budget = budget or BudgetSettings()
        self._connections = dict(connections or {})

    # --- validation ---------------------------------------------------------------------------

    def problems(
        self, definition: ServiceDefinition, current: ServiceRecord | None = None
    ) -> list[str]:
        """Every rule `definition` violates (empty when valid)."""
        d = definition
        out: list[str] = []
        if not re.fullmatch(SERVICE_KEY_PATTERN, d.key):
            out.append(f"key must match {SERVICE_KEY_PATTERN}")
        if current is not None and d.key != current.definition.key:
            out.append("key cannot be changed")
        if not d.display_name.strip():
            out.append("displayName is required")
        elif len(d.display_name) > MAX_DISPLAY_NAME:
            out.append(f"displayName must be at most {MAX_DISPLAY_NAME} characters")
        expected_mode = current.definition.posting_mode if current else PostingMode.SHADOW
        if d.posting_mode is not expected_mode:
            out.append(
                f"postingMode must be {expected_mode.value}; it is changed only through"
                " PUT /api/v1/services/{key}/posting-mode (assist gate)"
            )
        if not CHANNEL_REF.fullmatch(d.shadow_channel_ref):
            out.append("shadowChannel must be a Mattermost channel id")
        if d.incident_channel_ref is not None and not CHANNEL_REF.fullmatch(d.incident_channel_ref):
            out.append("incidentChannel must be a Mattermost channel id")
        out.extend(self._budget_problems(d))
        if d.correlation_window_s <= 0:
            out.append("correlationWindowSeconds must be positive")
        low, high = CONFIDENCE_RANGE
        if not low <= d.confidence_threshold <= high:
            out.append(f"confidenceThreshold must be within {low}-{high}")
        elif d.confidence_threshold != d.confidence_threshold.quantize(Decimal("0.01")):
            out.append("confidenceThreshold has at most two decimals")
        if d.lookback_telemetry_min <= 0:
            out.append("lookbackTelemetryMinutes must be positive")
        if d.lookback_changes_h <= 0:
            out.append("lookbackChangesHours must be positive")
        if not HOURLY_CAP_RANGE[0] <= d.max_investigations_per_hour <= HOURLY_CAP_RANGE[1]:
            out.append("maxInvestigationsPerHour must be within 1-200")
        out.extend(_group_problems(d.owning_groups))
        out.extend(self._source_problems(d))
        out.extend(_rule_problems(d))
        if d.enabled:
            kinds = {source.kind for source in d.data_sources}
            if DataSourceKind.METRICS not in kinds or DataSourceKind.LOGS not in kinds:
                out.append("enabled needs at least one METRICS and one LOGS data source")
            if not d.owning_groups:
                out.append("enabled needs at least one owning group")
        if d.posting_mode is PostingMode.ASSIST and d.incident_channel_ref is None:
            out.append("incidentChannel is required in ASSIST mode")
        return out

    def _budget_problems(self, d: ServiceDefinition) -> list[str]:
        out: list[str] = []
        b = d.budget
        lo, hi = WALL_CLOCK_RANGE
        if not lo <= b.wall_clock_s <= hi:
            out.append(f"budget.wallClockSeconds must be within {lo}-{hi}")
        elif b.wall_clock_s < self._budget.minimum_seconds:
            out.append(
                f"budget.wallClockSeconds must be at least {self._budget.minimum_seconds}"
                " (verifier + report reserves + 45 s)"
            )
        if b.max_tokens < self._budget.minimum_tokens:
            out.append(
                f"budget.maxTokens must be at least {self._budget.minimum_tokens}"
                " (verifier + report reserves + 10,000)"
            )
        if b.max_tool_calls < self._budget.minimum_tool_calls:
            out.append(
                f"budget.maxToolCalls must be at least {self._budget.minimum_tool_calls}"
                " (verifier reserve + 1)"
            )
        if not ROUNDS_RANGE[0] <= b.max_rounds <= ROUNDS_RANGE[1]:
            out.append("budget.maxRounds must be within 1-5")
        return out

    def _source_problems(self, d: ServiceDefinition) -> list[str]:
        out: list[str] = []
        for index, source in enumerate(d.data_sources):
            where = f"dataSources[{index}]"
            if source.connector_type not in _KIND_CONNECTORS[source.kind]:
                out.append(f"{where}: connectorType does not serve kind {source.kind.value}")
            if not CONNECTION_REF.fullmatch(source.connection_ref):
                out.append(f"{where}: connectionRef is not a connection name")
            else:
                configured = self._connections.get(source.connection_ref)
                if configured is None:
                    out.append(f"{where}: connectionRef names no configured connection")
                elif configured != source.connector_type.value:
                    out.append(f"{where}: connectionRef is a {configured} connection")
            if source.link_template is not None and (
                len(source.link_template) > MAX_LINK_TEMPLATE
                or not source.link_template.startswith(("https://", "http://"))
            ):
                out.append(f"{where}: linkTemplate must be an http(s) URL template")
            try:
                scope_entry(source)
            except ScopeError as exc:
                out.append(f"{where}: {exc}")
        return out

    @staticmethod
    def restricted_changes(
        definition: ServiceDefinition, current: ServiceRecord | None
    ) -> list[str]:
        """The `RESTRICTED_FIELDS` that `definition` sets (on create) or changes (on update);
        data sources and routing rules compare in any order. Routing priorities below
        `RESERVED_PRIORITY_FLOOR` are therefore only ever set by the platform group (any routing
        change is restricted); unchanged rules may keep them."""
        after = _restricted_view(definition)
        before = _restricted_view(current.definition if current is not None else None)
        return [field for field in RESTRICTED_FIELDS if after[field] != before[field]]

    def _require_valid(
        self, definition: ServiceDefinition, current: ServiceRecord | None = None
    ) -> None:
        problems = self.problems(definition, current)
        if problems:
            raise ServiceValidationError(problems)

    # --- commands -----------------------------------------------------------------------------

    async def create(
        self,
        definition: ServiceDefinition,
        *,
        actor: str,
        role: Role | None,
        platform_operator: bool,
    ) -> ServiceRecord:
        """Raises `RestrictedChangeError` (restricted fields set without `platform_operator`),
        `ServiceValidationError`, `ServiceKeyTakenError`."""
        _authorize(definition, None, platform_operator=platform_operator)
        self._require_valid(definition)
        async with self._sessions() as session, session.begin():
            repo = ServiceRepository(session)
            if await repo.key_exists(definition.key):
                raise ServiceKeyTakenError
            service_id = await repo.insert(definition, at=self._clock.now())
            record = await repo.get(service_id)
            if record is None:  # pragma: no cover - just inserted
                raise NotFoundError(definition.key)
            await self._audit.append(
                session, AuditEvents.service_created(actor, role, service_id, config_audit(record))
            )
            return record

    async def update(
        self,
        key: str,
        definition: ServiceDefinition,
        *,
        expected_version: int,
        actor: str,
        role: Role | None,
        platform_operator: bool,
        scope: ServiceScope | None = None,
        owner_changeable: AbstractSet[str] = frozenset(),
        owner_allowed_channels: AbstractSet[str] = frozenset(),
    ) -> ServiceRecord:
        """Raises `NotFoundError` (also outside `scope`), `OptimisticLockError`,
        `RestrictedChangeError` (a `RESTRICTED_FIELDS` change without `platform_operator`),
        `ServiceValidationError`.

        `owner_changeable` (T108, `roottrail.security.owner-changeable-service-fields`): the
        restricted fields the caller, already authorised to configure this service through the
        `ServiceAccessPolicy` port, may change without `platform_operator`. Empty by default (the
        interim rule of security review H1). Even then a non-platform caller cannot add or change
        a routing rule with a priority below `RESERVED_PRIORITY_FLOOR`.

        `owner_allowed_channels` (security review L8,
        `roottrail.security.owner-allowed-channel-ids`):
        a channel field changed without `platform_operator` must name one of these channel ids
        (of the configured Mattermost team); any other channel stays a restricted change."""
        async with self._sessions() as session, session.begin():
            repo = ServiceRepository(session)
            current = await repo.get_by_key(key)
            if current is None or (scope is not None and not scope.contains(current.id)):
                raise NotFoundError(key)
            if current.version != expected_version:
                raise OptimisticLockError("the service changed since it was read")
            _authorize(
                definition,
                current,
                platform_operator=platform_operator,
                owner_changeable=owner_changeable,
                owner_allowed_channels=owner_allowed_channels,
            )
            self._require_valid(definition, current)
            new_version = await repo.update(
                current.id, definition, expected_version=expected_version
            )
            if new_version is None:
                raise OptimisticLockError("the service changed since it was read")
            record = await repo.get(current.id)
            if record is None:  # pragma: no cover - just updated
                raise NotFoundError(key)
            await self._audit.append(
                session,
                AuditEvents.service_updated(
                    actor, role, current.id, config_audit(current), config_audit(record)
                ),
            )
            return record

    # --- queries ------------------------------------------------------------------------------

    async def find(self, key: str, scope: ServiceScope | None = None) -> ServiceRecord | None:
        """The service with `key`, or `None` (also when it is outside `scope`)."""
        async with self._sessions() as session:
            record = await ServiceRepository(session).get_by_key(key)
        if record is None or (scope is not None and not scope.contains(record.id)):
            return None
        return record

    async def records(self, scope: ServiceScope | None = None) -> list[ServiceRecord]:
        """All services in `scope` (all without one), ordered by key."""
        async with self._sessions() as session:
            return await ServiceRepository(session).list_all(scope)

    # --- ServiceCatalog port ------------------------------------------------------------------

    async def get(self, service_id: UUID) -> ServiceSnapshot | None:
        async with self._sessions() as session:
            record = await ServiceRepository(session).get(service_id)
        return record.snapshot() if record else None

    async def get_by_key(self, key: str) -> ServiceSnapshot | None:
        record = await self.find(key)
        return record.snapshot() if record else None

    async def list_services(self) -> Sequence[ServiceSnapshot]:
        return [record.snapshot() for record in await self.records()]


def _authorize(
    definition: ServiceDefinition,
    current: ServiceRecord | None,
    *,
    platform_operator: bool,
    owner_changeable: AbstractSet[str] = frozenset(),
    owner_allowed_channels: AbstractSet[str] = frozenset(),
) -> None:
    if platform_operator:
        return
    changed = ServiceCatalogService.restricted_changes(definition, current)
    fields = [f for f in changed if current is None or f not in owner_changeable]
    channels = {
        "shadowChannel": definition.shadow_channel_ref,
        "incidentChannel": definition.incident_channel_ref,
    }
    fields.extend(
        name
        for name, channel in channels.items()
        if name in changed
        and name not in fields
        and channel is not None
        and channel not in owner_allowed_channels
    )
    if "routingRules" in changed and "routingRules" not in fields:
        kept = set(_canonical_list(current.definition.routing_rules)) if current else set[str]()
        if any(
            rule.priority < RESERVED_PRIORITY_FLOOR
            and _canonical(rule.model_dump(mode="json")) not in kept
            for rule in definition.routing_rules
        ):
            fields.append("routingRules")
    if fields:
        raise RestrictedChangeError(sorted(fields))


def _restricted_view(d: ServiceDefinition | None) -> dict[str, object]:
    if d is None:
        return {
            "budget": None,
            "dataSources": [],
            "incidentChannel": None,
            "maxInvestigationsPerHour": None,
            "owningGroups": [],
            "routingRules": [],
            "shadowChannel": None,
        }
    return {
        "budget": d.budget.model_dump(mode="json"),
        "dataSources": _canonical_list(d.data_sources),
        "incidentChannel": d.incident_channel_ref,
        "maxInvestigationsPerHour": d.max_investigations_per_hour,
        "owningGroups": sorted(d.owning_groups),
        "routingRules": _canonical_list(d.routing_rules),
        "shadowChannel": d.shadow_channel_ref,
    }


def _canonical_list(items: Sequence[BaseModel]) -> list[str]:
    """Order-independent comparison form of data sources or routing rules."""
    return sorted(_canonical(item.model_dump(mode="json")) for item in items)


def _rule_problems(d: ServiceDefinition) -> list[str]:
    out: list[str] = []
    low, high = PRIORITY_RANGE
    for index, rule in enumerate(d.routing_rules):
        where = f"routingRules[{index}]"
        if not rule.matchers:
            out.append(f"{where} needs at least one matcher")
        elif not any(_selective(m) for m in rule.matchers):
            out.append(
                f"{where} matches every alert: it needs at least one '=' matcher with a value"
                " or a '=~' matcher that is not a wildcard"
            )
        if not low <= rule.priority <= high:
            out.append(f"{where}: priority must be within {low}-{high}")
    return out


def _selective(matcher: RouteMatcher) -> bool:
    """Whether the matcher narrows the alerts a rule takes: `=` with a non-empty value, or `=~`
    whose expression does not match every probe value. `!=` and `!~` never narrow enough."""
    match matcher.op:
        case MatcherOp.EQUAL:
            return matcher.value != ""
        case MatcherOp.REGEX:
            return not all(matcher.matches({matcher.label: p}) for p in _WILDCARD_PROBES)
        case MatcherOp.NOT_EQUAL | MatcherOp.NOT_REGEX:
            return False


def _group_problems(groups: Sequence[str]) -> list[str]:
    out: list[str] = []
    if any(not g.strip() or len(g) > MAX_GROUP_NAME for g in groups):
        out.append(f"owningGroups entries must be 1-{MAX_GROUP_NAME} characters")
    if len(set(groups)) != len(groups):
        out.append("owningGroups must not repeat a group")
    return out


def config_audit(record: ServiceRecord) -> ServiceConfigAudit:
    """The audited before/after view of a service configuration (metadata only)."""
    d = record.definition
    profile = record.redaction_profile
    return ServiceConfigAudit(
        key=d.key,
        display_name=d.display_name,
        posting_mode=d.posting_mode,
        shadow_channel_ref=d.shadow_channel_ref,
        incident_channel_ref=d.incident_channel_ref,
        budget_wall_clock_s=d.budget.wall_clock_s,
        budget_max_tokens=d.budget.max_tokens,
        budget_max_tool_calls=d.budget.max_tool_calls,
        budget_max_rounds=d.budget.max_rounds,
        correlation_window_s=d.correlation_window_s,
        confidence_threshold=d.confidence_threshold,
        lookback_telemetry_min=d.lookback_telemetry_min,
        lookback_changes_h=d.lookback_changes_h,
        owning_groups=d.owning_groups,
        max_investigations_per_hour=d.max_investigations_per_hour,
        enabled=d.enabled,
        version=record.version,
        data_sources=tuple(
            DataSourceAudit(
                kind=s.kind.value,
                connector_type=s.connector_type.value,
                connection_ref=s.connection_ref,
                scope=_flat_scope(s.scope),
            )
            for s in d.data_sources
        ),
        routing_rules=tuple(
            RoutingRuleAudit(
                priority=r.priority,
                source_type=r.source_type.value if r.source_type else None,
                matchers=tuple(
                    MatcherAudit(label=m.label, op=m.op.value, value=m.value) for m in r.matchers
                ),
            )
            for r in d.routing_rules
        ),
        redaction_profile_sha256=(
            hashlib.sha256(_canonical(profile).encode()).hexdigest() if profile else None
        ),
    )


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _flat_scope(scope: Mapping[str, object]) -> dict[str, tuple[str, ...] | str]:
    """`DataSourceAudit.scope`: strings and string lists as they are, anything else as JSON."""
    out: dict[str, tuple[str, ...] | str] = {}
    for key, value in scope.items():
        if isinstance(value, str):
            out[key] = value
        elif isinstance(value, list):
            items = cast("list[object]", value)
            if all(isinstance(v, str) for v in items):
                out[key] = tuple(str(v) for v in items)
            else:
                out[key] = _canonical(items)
        else:
            out[key] = _canonical(value)
    return out
