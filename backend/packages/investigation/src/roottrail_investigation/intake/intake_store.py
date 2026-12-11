"""Storage of the intake transaction: dedup/grouping (`AlertStore`) plus the routing rules and
the per-source flood guard (security review M3)."""

import contextlib
import hashlib
import json
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any, Final, Protocol, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.model import AlertSourceType
from roottrail_investigation.correlation.alert_store import AlertStore
from roottrail_investigation.correlation.sql_alert_store import SqlAlertStore
from roottrail_investigation.intake.alert_router import RouteMatcher, RoutingRule
from roottrail_safety.trace import AuditEventDraft, AuditEventStore

_RULES: Final = text(
    "SELECT r.id, r.service_id, r.priority, r.source_type, r.matchers, s.key "
    "FROM roottrail.alert_routing_rule r JOIN roottrail.service s ON s.id = r.service_id "
    "WHERE s.enabled"
)
_SOURCE_LOCK: Final = text("SELECT pg_advisory_xact_lock(:key)")
_NEW_INVESTIGATIONS: Final = text(
    "SELECT count(*) FROM roottrail.alert WHERE source_instance = :source "
    "AND membership = 'PRIMARY' AND intake_disposition = 'INVESTIGATED' "
    "AND first_received_at > :since"
)
"""Primaries of new investigations that run: STOPPED and CAPPED groups do not use up the cap."""
_SOURCE_LOCK_NAMESPACE: Final = b"roottrail:alert-source:"


def source_lock_key(source_instance: str) -> int:
    """The signed 64-bit advisory-lock key of an alert source's flood guard."""
    digest = hashlib.sha256(_SOURCE_LOCK_NAMESPACE + source_instance.encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


class IntakeStore(AlertStore, Protocol):
    async def load_routing_rules(self) -> Sequence[RoutingRule]:
        """Routing rules of the enabled (onboarded) services."""
        ...

    async def lock_source(self, source_instance: str) -> None:
        """Serialise the flood guard of one alert source for the rest of the transaction."""
        ...

    async def count_new_investigations(self, source_instance: str, since: datetime) -> int:
        """Investigations opened by alerts of this source (as `PRIMARY`) after `since`."""
        ...

    async def append_audit(self, draft: AuditEventDraft) -> None:
        """Append an audit event in the intake transaction."""
        ...


IntakeUnitOfWork = Callable[[], AbstractAsyncContextManager[IntakeStore]]
"""Opens one intake transaction; committed when the block exits normally, else rolled back."""


class SqlIntakeStore(SqlAlertStore):
    def __init__(self, session: AsyncSession, audit: AuditEventStore | None = None) -> None:
        super().__init__(session)
        self._rules_session = session
        self._audit = audit

    async def lock_source(self, source_instance: str) -> None:
        await self._rules_session.execute(_SOURCE_LOCK, {"key": source_lock_key(source_instance)})

    async def count_new_investigations(self, source_instance: str, since: datetime) -> int:
        result = await self._rules_session.execute(
            _NEW_INVESTIGATIONS, {"source": source_instance, "since": since}
        )
        return int(result.scalar_one())

    async def append_audit(self, draft: AuditEventDraft) -> None:
        if self._audit is None:
            msg = "this intake store has no audit event store"
            raise RuntimeError(msg)
        await self._audit.append(self._rules_session, draft)

    async def load_routing_rules(self) -> Sequence[RoutingRule]:
        rows = (await self._rules_session.execute(_RULES)).all()
        return [
            RoutingRule(
                rule_id=row[0],
                service_id=row[1],
                priority=int(row[2]),
                source_type=AlertSourceType(row[3]) if row[3] is not None else None,
                matchers=tuple(RouteMatcher.model_validate(m) for m in _json_list(row[4])),
                service_key=str(row[5]),
            )
            for row in rows
        ]


def _json_list(value: object) -> list[Any]:
    loaded: object = json.loads(value) if isinstance(value, str) else value
    return cast("list[Any]", loaded) if isinstance(loaded, list) else []


def sql_intake_unit_of_work(
    sessions: async_sessionmaker[AsyncSession], audit: AuditEventStore | None = None
) -> IntakeUnitOfWork:
    """Intake transactions on `sessions` (the `roottrail_app` role); `audit` records flood-guard
    events (`ALERT_SOURCE_RATE_LIMITED`)."""

    @contextlib.asynccontextmanager
    async def unit_of_work() -> AsyncGenerator[IntakeStore]:
        async with sessions() as session, session.begin():
            yield SqlIntakeStore(session, audit)

    return unit_of_work
