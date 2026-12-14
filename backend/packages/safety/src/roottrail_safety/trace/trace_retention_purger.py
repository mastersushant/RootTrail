"""``TraceRetentionPurger``: every purge of ``trace_step``, ``evidence_item`` and ``audit_event``.

Research R16 and R21 rule 4: only this sub-package writes, purges or drops partitions of the trace
and audit tables, so the retention task in ``roottrail_app.jobs`` calls this class for them and for
its ``RETENTION_PURGE`` audit records. It runs on the retention task's own small pool as
``roottrail_retention``, which may only call the migrator-owned SECURITY DEFINER functions
``roottrail.ensure_partitions`` and ``roottrail.drop_partitions_before`` (revision 0004) and
INSERT audit events.

- Content (``trace_step``, ``evidence_item``, weekly partitions): partitions whose upper bound is
  older than 365 days are dropped (FR-026, SC-011: at most 7 days of lag).
- Audit (``audit_event``, monthly partitions): partitions whose upper bound is older than
  ``roottrail.retention.audit-days`` (at least 365) are dropped (FR-035). In the same transaction,
  before the drop, a ``RETENTION_PURGE`` event records the dropped range, the row count and the
  hash of the last dropped event: the anchor from which the remaining chain verifies
  (``verify_audit_chain``). When the dropped partitions were empty the previous anchor's hash is
  carried forward, so the newest anchor always names the predecessor of the oldest kept event.

Cutoffs come from the caller's clock (``--clock-offset`` shifts it in the local and test profiles)
but are clamped to the database floor, ``now() - min_retention`` by the *database* clock, which
``drop_partitions_before`` enforces anyway: a shifted clock can never drop recent data.
"""

import calendar
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_safety.trace.audit_event_store import AUDIT_CHAIN_LOCK_KEY, AuditEventStore
from roottrail_safety.trace.audit_events import AuditEvents, RetentionPurgeAudit
from roottrail_safety.trace.chain_verifier import ChainReport, ChainVerifier
from roottrail_safety.trace.models import ContentScrubber

__all__ = [
    "AUDIT_TABLE",
    "CONTENT_RETENTION",
    "CONTENT_TABLES",
    "AuditAnchor",
    "PartitionPurge",
    "RetentionPurgeError",
    "TraceRetentionPurger",
]

CONTENT_RETENTION: Final = timedelta(days=365)
"""Trace, evidence and the rest of an investigation's content (FR-026)."""
MIN_AUDIT_RETENTION: Final = CONTENT_RETENTION
"""`roottrail.retention.audit-days` may not be below the content retention (FR-035)."""
CONTENT_TABLES: Final = ("trace_step", "evidence_item")
AUDIT_TABLE: Final = "audit_event"
PARTITIONS_AHEAD: Final[Mapping[str, timedelta]] = {
    "trace_step": timedelta(weeks=12),
    "evidence_item": timedelta(weeks=12),
    "audit_event": timedelta(days=183),
}
"""How far ahead `ensure_partitions` keeps partitions (as revisions 0004 and 0005 did)."""
DEFAULT_LOCK_TIMEOUT: Final = timedelta(seconds=30)

_TIME_COLUMN: Final[Mapping[str, str]] = {
    "trace_step": "created_at",
    "evidence_item": "created_at",
    "audit_event": "occurred_at",
}
_PARTITION_NAME = re.compile(r"^(?P<table>[a-z_]+)_p(?P<start>\d{8})$")

_FLOOR = text(
    "SELECT granularity, min_retention, now() AS db_now FROM roottrail.partition_granularity "
    "WHERE table_name = :table"
)
_CHILDREN = text(
    "SELECT c.relname FROM pg_catalog.pg_inherits i "
    "JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid "
    "JOIN pg_catalog.pg_class p ON p.oid = i.inhparent "
    "JOIN pg_catalog.pg_namespace n ON n.oid = p.relnamespace "
    "WHERE n.nspname = 'roottrail' AND p.relname = :table ORDER BY c.relname"
)
_DROP = text(
    "SELECT partition_name FROM roottrail.drop_partitions_before(:table, :cutoff) "
    "ORDER BY partition_name"
)
_ENSURE = text("SELECT roottrail.ensure_partitions(:table, :from, :to)")
_AUDIT_LOCK = text("SELECT pg_advisory_xact_lock(:key)")
_LOCK_TIMEOUT = text("SELECT set_config('lock_timeout', :value, true)")
_COUNT: Final[Mapping[str, Any]] = {
    table: text(
        f"SELECT count(*) FROM roottrail.{table} WHERE {column} < :before"  # noqa: S608 - constants
    )
    for table, column in _TIME_COLUMN.items()
}
_LAST_AUDIT_HASH = text(
    "SELECT hash FROM roottrail.audit_event WHERE occurred_at < :before "
    "ORDER BY occurred_at DESC, id DESC LIMIT 1"
)
_LATEST_ANCHOR = text(
    "SELECT after FROM roottrail.audit_event "
    "WHERE action = 'RETENTION_PURGE' AND target_type = 'table' AND target_id = 'audit_event' "
    "ORDER BY occurred_at DESC, id DESC LIMIT 1"
)


class RetentionPurgeError(RuntimeError):
    """The database dropped other partitions than the ones counted; the purge is rolled back."""


@dataclass(frozen=True, slots=True)
class PartitionPurge:
    """The partitions of one table dropped in one run."""

    table: str
    partitions: tuple[str, ...]
    range_start: datetime
    range_end: datetime
    row_count: int
    last_hash: str | None


@dataclass(frozen=True, slots=True)
class AuditAnchor:
    """The newest audit-partition drop: kept events start at ``range_end`` and the first of them
    links to ``last_hash`` (``None``: nothing was ever dropped before it)."""

    range_end: datetime
    last_hash: str | None


@dataclass(frozen=True, slots=True)
class _Partition:
    name: str
    start: datetime
    end: datetime


def _add_months(at: datetime, months: int) -> datetime:
    month_index = at.month - 1 + months
    year, month = at.year + month_index // 12, month_index % 12 + 1
    return at.replace(year=year, month=month, day=min(at.day, calendar.monthrange(year, month)[1]))


def _partition(table: str, name: str, granularity: str) -> _Partition | None:
    match = _PARTITION_NAME.match(name)
    if match is None or match["table"] != table:
        return None
    start = datetime.strptime(match["start"], "%Y%m%d").replace(tzinfo=UTC)
    end = start + timedelta(weeks=1) if granularity == "week" else _add_months(start, 1)
    return _Partition(name, start, end)


class TraceRetentionPurger:
    """Drops expired trace, evidence and audit partitions and records the purges (R16)."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        scrubber: ContentScrubber,
        *,
        audit_retention: timedelta,
        lock_timeout: timedelta = DEFAULT_LOCK_TIMEOUT,
    ) -> None:
        self.validate_audit_retention(audit_retention)
        self._sessions = sessions
        self._audit = AuditEventStore(scrubber)
        self._audit_retention = audit_retention
        self._lock_timeout = f"{int(lock_timeout.total_seconds() * 1000)}ms"

    @staticmethod
    def validate_audit_retention(audit_retention: timedelta) -> None:
        """Audit events are kept at least as long as the content they describe (FR-035)."""
        if audit_retention < MIN_AUDIT_RETENTION:
            msg = (
                f"audit retention of {audit_retention.days} days is below the "
                f"{MIN_AUDIT_RETENTION.days}-day minimum (FR-035)"
            )
            raise ValueError(msg)

    # --- purges ------------------------------------------------------------------------------

    async def purge_content(self, now: datetime) -> list[PartitionPurge]:
        """Drop the ``trace_step`` and ``evidence_item`` partitions older than 365 days."""
        purges: list[PartitionPurge] = []
        for table in CONTENT_TABLES:
            purge = await self._drop(table, now - CONTENT_RETENTION)
            if purge is not None:
                purges.append(purge)
        return purges

    async def purge_audit(self, now: datetime) -> PartitionPurge | None:
        """Drop the ``audit_event`` partitions older than the audit retention, anchored."""
        return await self._drop(AUDIT_TABLE, now - self._audit_retention)

    async def record_row_purge(
        self, session: AsyncSession, table: str, *, cutoff: datetime, row_count: int
    ) -> None:
        """Audit a row-wise purge of another table, inside the caller's transaction."""
        await self._audit.append(
            session,
            AuditEvents.retention_purge(
                RetentionPurgeAudit(table=table, range_end=cutoff, row_count=row_count)
            ),
        )

    async def _drop(self, table: str, wanted_cutoff: datetime) -> PartitionPurge | None:
        async with self._sessions() as session, session.begin():
            await session.execute(_LOCK_TIMEOUT, {"value": self._lock_timeout})
            if table == AUDIT_TABLE:  # the anchor and the drop are one step of the chain
                await session.execute(_AUDIT_LOCK, {"key": AUDIT_CHAIN_LOCK_KEY})
            floor = (await session.execute(_FLOOR, {"table": table})).one()
            db_now: datetime = floor.db_now
            cutoff = min(wanted_cutoff, db_now - floor.min_retention)
            doomed = [
                part
                for part in await self._partitions(session, table, str(floor.granularity))
                if part.end <= cutoff and part.end <= db_now
            ]
            if not doomed:
                return None
            range_end = max(part.end for part in doomed)
            rows = int((await session.execute(_COUNT[table], {"before": range_end})).scalar_one())
            last_hash = await self._last_hash(session, table, range_end) if rows else None
            if table == AUDIT_TABLE and last_hash is None:
                previous = await self.audit_anchor(session)
                last_hash = previous.last_hash if previous is not None else None
            purge = PartitionPurge(
                table=table,
                partitions=tuple(part.name for part in doomed),
                range_start=min(part.start for part in doomed),
                range_end=range_end,
                row_count=rows,
                last_hash=last_hash,
            )
            await self._audit.append(
                session,
                AuditEvents.retention_purge(
                    RetentionPurgeAudit(
                        table=table,
                        range_start=purge.range_start,
                        range_end=purge.range_end,
                        row_count=purge.row_count,
                        last_hash=purge.last_hash,
                    )
                ),
            )
            dropped = tuple(
                str(name)
                for name in (await session.execute(_DROP, {"table": table, "cutoff": cutoff}))
                .scalars()
                .all()
            )
            if sorted(dropped) != sorted(purge.partitions):
                msg = f"roottrail.{table}: dropped {dropped}, expected {purge.partitions}"
                raise RetentionPurgeError(msg)
            return purge

    @staticmethod
    async def _partitions(session: AsyncSession, table: str, granularity: str) -> list[_Partition]:
        names = (await session.execute(_CHILDREN, {"table": table})).scalars().all()
        found = (_partition(table, str(name), granularity) for name in names)
        return [part for part in found if part is not None]

    @staticmethod
    async def _last_hash(session: AsyncSession, table: str, before: datetime) -> str | None:
        if table != AUDIT_TABLE:
            return None  # trace chains are per investigation; there is no global last hash
        value = (await session.execute(_LAST_AUDIT_HASH, {"before": before})).scalar_one_or_none()
        return None if value is None else str(value)

    # --- partition maintenance ----------------------------------------------------------------

    async def ensure_partitions(
        self, now: datetime, ahead: Mapping[str, timedelta] = PARTITIONS_AHEAD
    ) -> dict[str, int]:
        """Create the missing partitions from ``now`` to ``now + ahead``; counts per table."""
        created: dict[str, int] = {}
        async with self._sessions() as session, session.begin():
            for table, horizon in ahead.items():
                result = await session.execute(
                    _ENSURE, {"table": table, "from": now, "to": now + horizon}
                )
                created[table] = int(result.scalar_one())
        return created

    # --- verification -------------------------------------------------------------------------

    @staticmethod
    async def audit_anchor(session: AsyncSession) -> AuditAnchor | None:
        """The newest ``RETENTION_PURGE`` anchor of ``audit_event`` (none before any drop)."""
        after: Any = (await session.execute(_LATEST_ANCHOR)).scalar_one_or_none()
        if after is None:
            return None
        payload = RetentionPurgeAudit.model_validate(
            json.loads(after) if isinstance(after, str) else after
        )
        return AuditAnchor(range_end=payload.range_end, last_hash=payload.last_hash)

    @classmethod
    async def verify_audit_chain(cls, session: AsyncSession) -> ChainReport:
        """Verify every kept audit event, from the newest anchor (or the chain start)."""
        anchor = await cls.audit_anchor(session)
        since = anchor.range_end if anchor is not None else datetime.min.replace(tzinfo=UTC)
        events = await AuditEventStore.load_chain(session, since)
        return ChainVerifier.verify_audit(
            events, anchor=anchor.last_hash if anchor is not None else None
        )
