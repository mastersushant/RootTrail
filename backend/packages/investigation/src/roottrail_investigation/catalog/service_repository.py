"""SQLAlchemy repository of `service`, `service_data_source` and `alert_routing_rule` (rev. 0002).

Writes run inside the caller's transaction (`AsyncSession`), so the audit event of the change
commits atomically with it. Data sources and routing rules are replaced as a whole on every update.
`version` is the optimistic lock: an update names the version it read.
"""

import json
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import (
    AlertSourceType,
    ConnectorType,
    DataSourceKind,
    PostingMode,
    ServiceScope,
    new_id,
)
from roottrail_investigation.catalog.models import (
    BudgetSpec,
    DataSourceSpec,
    RoutingRuleSpec,
    ServiceDefinition,
    ServiceRecord,
)
from roottrail_investigation.intake.alert_router import RouteMatcher

_SERVICE_COLUMNS: Final = (
    "s.id, s.key, s.display_name, s.posting_mode, s.shadow_channel_ref, s.incident_channel_ref, "
    "s.budget_wall_clock_s, s.budget_max_tokens, s.budget_max_tool_calls, s.budget_max_rounds, "
    "s.correlation_window_s, s.confidence_threshold, s.lookback_telemetry_min, "
    "s.lookback_changes_h, s.redaction_profile, s.owning_groups, "
    "s.max_investigations_per_hour, s.enabled, s.version, s.created_at, s.updated_at, "
    "coalesce(k.active, false) AS kill_switch_active"
)
_SELECT: Final = (
    f"SELECT {_SERVICE_COLUMNS} FROM roottrail.service s "  # noqa: S608 - constant columns
    "LEFT JOIN roottrail.kill_switch k ON k.scope = 'SERVICE:' || s.id::text"
)
_BY_ID = text(_SELECT + " WHERE s.id = :id")
_BY_KEY = text(_SELECT + " WHERE s.key = :key")
_ALL = text(_SELECT + " ORDER BY s.key")
_IN_SCOPE = text(_SELECT + " WHERE s.id = ANY(:ids) ORDER BY s.key")
_SOURCES = text(
    "SELECT service_id, kind, connector_type, connection_ref, scope, link_template "
    "FROM roottrail.service_data_source WHERE service_id = ANY(:ids) ORDER BY created_at, id"
)
_RULES = text(
    "SELECT service_id, priority, source_type, matchers FROM roottrail.alert_routing_rule "
    "WHERE service_id = ANY(:ids) ORDER BY priority, created_at, id"
)
_KEY_EXISTS = text("SELECT 1 FROM roottrail.service WHERE key = :key")
_INSERT_SERVICE = text(
    "INSERT INTO roottrail.service (id, key, display_name, posting_mode, shadow_channel_ref, "
    "incident_channel_ref, budget_wall_clock_s, budget_max_tokens, budget_max_tool_calls, "
    "budget_max_rounds, correlation_window_s, confidence_threshold, lookback_telemetry_min, "
    "lookback_changes_h, owning_groups, max_investigations_per_hour, enabled, version) "
    "VALUES (:id, :key, :display_name, :posting_mode, :shadow_channel_ref, :incident_channel_ref, "
    ":budget_wall_clock_s, :budget_max_tokens, :budget_max_tool_calls, :budget_max_rounds, "
    ":correlation_window_s, :confidence_threshold, :lookback_telemetry_min, :lookback_changes_h, "
    ":owning_groups, :max_investigations_per_hour, :enabled, 0)"
)
_UPDATE_SERVICE = text(
    "UPDATE roottrail.service SET display_name = :display_name, posting_mode = :posting_mode, "
    "shadow_channel_ref = :shadow_channel_ref, incident_channel_ref = :incident_channel_ref, "
    "budget_wall_clock_s = :budget_wall_clock_s, budget_max_tokens = :budget_max_tokens, "
    "budget_max_tool_calls = :budget_max_tool_calls, budget_max_rounds = :budget_max_rounds, "
    "correlation_window_s = :correlation_window_s, confidence_threshold = :confidence_threshold, "
    "lookback_telemetry_min = :lookback_telemetry_min, lookback_changes_h = :lookback_changes_h, "
    "owning_groups = :owning_groups, max_investigations_per_hour = :max_investigations_per_hour, "
    "enabled = :enabled, version = version + 1, updated_at = now() "
    "WHERE id = :id AND version = :expected_version RETURNING version"
)
_DELETE_SOURCES = text("DELETE FROM roottrail.service_data_source WHERE service_id = :id")
_DELETE_RULES = text("DELETE FROM roottrail.alert_routing_rule WHERE service_id = :id")
_INSERT_SOURCE = text(
    "INSERT INTO roottrail.service_data_source (id, service_id, kind, connector_type, "
    "connection_ref, scope, link_template) VALUES (:id, :service_id, :kind, :connector_type, "
    ":connection_ref, CAST(:scope AS jsonb), :link_template)"
)
_INSERT_RULE = text(
    "INSERT INTO roottrail.alert_routing_rule (id, service_id, priority, source_type, matchers) "
    "VALUES (:id, :service_id, :priority, :source_type, CAST(:matchers AS jsonb))"
)


class ServiceRepository:
    """Reads and writes services within a session's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, service_id: UUID) -> ServiceRecord | None:
        rows = (await self._session.execute(_BY_ID, {"id": service_id})).mappings().all()
        records = await self._assemble(rows)
        return records[0] if records else None

    async def get_by_key(self, key: str) -> ServiceRecord | None:
        rows = (await self._session.execute(_BY_KEY, {"key": key})).mappings().all()
        records = await self._assemble(rows)
        return records[0] if records else None

    async def list_all(self, scope: ServiceScope | None = None) -> list[ServiceRecord]:
        """Every service, or only those in `scope` (the caller's visible services, FR-040)."""
        if scope is None or scope.all_services:
            rows = (await self._session.execute(_ALL)).mappings().all()
        elif not scope.service_ids:
            return []
        else:
            params = {"ids": list(scope.service_ids)}
            rows = (await self._session.execute(_IN_SCOPE, params)).mappings().all()
        return await self._assemble(rows)

    async def key_exists(self, key: str) -> bool:
        return (await self._session.execute(_KEY_EXISTS, {"key": key})).first() is not None

    async def insert(self, definition: ServiceDefinition, *, at: datetime) -> UUID:
        service_id = new_id(at)
        await self._session.execute(
            _INSERT_SERVICE, {"id": service_id, "key": definition.key, **_columns(definition)}
        )
        await self._write_children(service_id, definition)
        return service_id

    async def update(
        self, service_id: UUID, definition: ServiceDefinition, *, expected_version: int
    ) -> int | None:
        """The new version, or `None` when the row is not at `expected_version`."""
        new_version = (
            await self._session.execute(
                _UPDATE_SERVICE,
                {"id": service_id, "expected_version": expected_version, **_columns(definition)},
            )
        ).scalar_one_or_none()
        if new_version is None:
            return None
        await self._session.execute(_DELETE_SOURCES, {"id": service_id})
        await self._session.execute(_DELETE_RULES, {"id": service_id})
        await self._write_children(service_id, definition)
        return int(new_version)

    async def _write_children(self, service_id: UUID, definition: ServiceDefinition) -> None:
        # Children are read back ordered by (created_at, id); created_at is the transaction time,
        # so ascending ids keep the declared order (UUIDv7s of one millisecond are random).
        source_ids = sorted(new_id() for _ in definition.data_sources)
        rule_ids = sorted(new_id() for _ in definition.routing_rules)
        for source, source_id in zip(definition.data_sources, source_ids, strict=True):
            await self._session.execute(
                _INSERT_SOURCE,
                {
                    "id": source_id,
                    "service_id": service_id,
                    "kind": source.kind.value,
                    "connector_type": source.connector_type.value,
                    "connection_ref": source.connection_ref,
                    "scope": json.dumps(source.scope, sort_keys=True, ensure_ascii=False),
                    "link_template": source.link_template,
                },
            )
        for rule, rule_id in zip(definition.routing_rules, rule_ids, strict=True):
            await self._session.execute(
                _INSERT_RULE,
                {
                    "id": rule_id,
                    "service_id": service_id,
                    "priority": rule.priority,
                    "source_type": rule.source_type.value if rule.source_type else None,
                    "matchers": json.dumps(
                        [m.model_dump(mode="json") for m in rule.matchers], ensure_ascii=False
                    ),
                },
            )

    async def _assemble(self, rows: Sequence[Any]) -> list[ServiceRecord]:
        if not rows:
            return []
        ids = [row["id"] for row in rows]
        sources: dict[UUID, list[DataSourceSpec]] = {i: [] for i in ids}
        for s in (await self._session.execute(_SOURCES, {"ids": ids})).mappings():
            sources[s["service_id"]].append(
                DataSourceSpec(
                    kind=DataSourceKind(s["kind"]),
                    connector_type=ConnectorType(s["connector_type"]),
                    connection_ref=s["connection_ref"],
                    scope=_json_object(s["scope"]),
                    link_template=s["link_template"],
                )
            )
        rules: dict[UUID, list[RoutingRuleSpec]] = {i: [] for i in ids}
        for r in (await self._session.execute(_RULES, {"ids": ids})).mappings():
            matchers = _json_value(r["matchers"])
            rules[r["service_id"]].append(
                RoutingRuleSpec(
                    priority=int(r["priority"]),
                    source_type=AlertSourceType(r["source_type"]) if r["source_type"] else None,
                    matchers=tuple(
                        RouteMatcher.model_validate(m)
                        for m in (cast("list[Any]", matchers) if isinstance(matchers, list) else [])
                    ),
                )
            )
        return [_record(row, sources[row["id"]], rules[row["id"]]) for row in rows]


def _columns(d: ServiceDefinition) -> dict[str, Any]:
    return {
        "display_name": d.display_name,
        "posting_mode": d.posting_mode.value,
        "shadow_channel_ref": d.shadow_channel_ref,
        "incident_channel_ref": d.incident_channel_ref,
        "budget_wall_clock_s": d.budget.wall_clock_s,
        "budget_max_tokens": d.budget.max_tokens,
        "budget_max_tool_calls": d.budget.max_tool_calls,
        "budget_max_rounds": d.budget.max_rounds,
        "correlation_window_s": d.correlation_window_s,
        "confidence_threshold": d.confidence_threshold,
        "lookback_telemetry_min": d.lookback_telemetry_min,
        "lookback_changes_h": d.lookback_changes_h,
        "owning_groups": list(d.owning_groups),
        "max_investigations_per_hour": d.max_investigations_per_hour,
        "enabled": d.enabled,
    }


def _json_value(value: object) -> object:
    return json.loads(value) if isinstance(value, str) else value


def _json_object(value: object) -> dict[str, Any]:
    loaded = _json_value(value)
    return cast("dict[str, Any]", loaded) if isinstance(loaded, dict) else {}


def _record(row: Any, sources: list[DataSourceSpec], rules: list[RoutingRuleSpec]) -> ServiceRecord:
    return ServiceRecord(
        id=row["id"],
        version=int(row["version"]),
        definition=ServiceDefinition(
            key=row["key"],
            display_name=row["display_name"],
            posting_mode=PostingMode(row["posting_mode"]),
            shadow_channel_ref=row["shadow_channel_ref"],
            incident_channel_ref=row["incident_channel_ref"],
            budget=BudgetSpec(
                wall_clock_s=int(row["budget_wall_clock_s"]),
                max_tokens=int(row["budget_max_tokens"]),
                max_tool_calls=int(row["budget_max_tool_calls"]),
                max_rounds=int(row["budget_max_rounds"]),
            ),
            correlation_window_s=int(row["correlation_window_s"]),
            confidence_threshold=Decimal(row["confidence_threshold"]),
            lookback_telemetry_min=int(row["lookback_telemetry_min"]),
            lookback_changes_h=int(row["lookback_changes_h"]),
            owning_groups=tuple(row["owning_groups"] or ()),
            enabled=bool(row["enabled"]),
            max_investigations_per_hour=int(row["max_investigations_per_hour"]),
            data_sources=tuple(sources),
            routing_rules=tuple(rules),
        ),
        redaction_profile=_json_object(row["redaction_profile"]),
        kill_switch_active=bool(row["kill_switch_active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
