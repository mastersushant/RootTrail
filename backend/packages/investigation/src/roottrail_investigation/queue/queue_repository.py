"""The Postgres investigation queue on the `investigation` table (R12, FR-018).

- **Claim**: one transaction takes the queue's advisory lock, counts `RUNNING`/`REPORTING`
  investigations against the global concurrency cap (so more worker replicas never raise it), then
  picks the next `QUEUED` investigation ordered by `severity_rank`, `first_alert_at` (=
  min(alert.starts_at)) with `FOR UPDATE SKIP LOCKED`, skipping services whose kill switch row is
  active, and sets `RUNNING`, `started_at` (first start only), `lease_owner`, `lease_expires_at`.
- **Heartbeat**: the owner extends its lease while the investigation is `RUNNING`/`REPORTING`.
- **Expired leases** (crashed worker): a `RUNNING` investigation is re-queued once; one that was
  already re-queued, or one in `REPORTING` (the state machine has no way back), becomes `FAILED`
  with a `LEASE_EXPIRED` limitation. "Already re-queued" is `started_at < queued_at`: `queued_at`
  is the last time it was queued, `started_at` its first start. The intake sets the first
  `queued_at` from its own clock, which may run ahead of the database's, so the first start is
  never earlier than `queued_at` and a re-queue always sets `queued_at` after `started_at` (T156).
- **Kill switch, fail closed (T106, FR-038)**: a lease that expired while the kill-switch state
  could not be confirmed (its worker stopped heartbeating on purpose) is not re-queued: the first
  worker that confirms the state again passes `halt_since` (the last time it had confirmed it) and
  every investigation whose lease expired at or after that time becomes `HALTED` with a
  `KILL_SWITCH_UNCONFIRMED` limitation (`UNVERIFIED_KILL_SWITCH`, excluded from accuracy).
  `halt_if_unfinished` finalises the owner's own cancelled investigation the same way when the
  pipeline could not (the database was unreachable when it tried).

Lease times use the database clock, so replicas with skewed clocks agree on expiry.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.model import InvestigationStatus, Outcome

INVESTIGATION_QUEUED_CHANNEL: Final = "roottrail_investigation_queued"
"""`NOTIFY` channel the intake transaction signals when it enqueues an investigation."""
QUEUE_LOCK_KEY: Final = 0x524F_4F54_5155_4555  # "ROOTQUEU"


_LOCK = text("SELECT pg_advisory_xact_lock(:key)")
_COUNT_ACTIVE = text(
    "SELECT count(*) FROM roottrail.investigation WHERE status IN ('RUNNING', 'REPORTING')"
)
_NEXT = text(
    "SELECT i.id FROM roottrail.investigation i "
    "WHERE i.status = 'QUEUED' AND NOT EXISTS ("
    "  SELECT 1 FROM roottrail.kill_switch k WHERE k.active "
    "  AND k.scope IN ('GLOBAL', 'SERVICE:' || i.service_id::text)) "
    "ORDER BY i.severity_rank, i.first_alert_at, i.id "
    "FOR UPDATE OF i SKIP LOCKED LIMIT 1"
)
_START = text(
    "UPDATE roottrail.investigation SET status = 'RUNNING', "
    "started_at = coalesce(started_at, greatest(now(), queued_at)), lease_owner = :owner, "
    "lease_expires_at = now() + make_interval(secs => :ttl) "
    "WHERE id = :id AND status = 'QUEUED' "
    "RETURNING id, service_id, severity_rank, first_alert_at, started_at, lease_expires_at"
)
# Ownership is the lease owner alone: after `COMPLETED` the run still delivers the RCA until the
# worker releases the lease, and must not be cancelled as "lease lost" meanwhile. Only an active
# investigation's lease is extended (recovery never looks at finished ones).
_HEARTBEAT = text(
    "UPDATE roottrail.investigation SET lease_expires_at = CASE "
    "WHEN status IN ('RUNNING', 'REPORTING') THEN now() + make_interval(secs => :ttl) "
    "ELSE lease_expires_at END "
    "WHERE id = :id AND lease_owner = :owner "
    "RETURNING id"
)
_RELEASE = text(
    "UPDATE roottrail.investigation SET lease_owner = NULL, lease_expires_at = NULL "
    "WHERE id = :id AND lease_owner = :owner AND status NOT IN ('RUNNING', 'REPORTING')"
)
_FAIL_OWNED = text(
    "UPDATE roottrail.investigation SET status = 'FAILED', outcome = :outcome, "
    "completed_at = now(), lease_owner = NULL, lease_expires_at = NULL, "
    "limitations = limitations || CAST(:limitation AS jsonb) "
    "WHERE id = :id AND lease_owner = :owner AND status IN ('RUNNING', 'REPORTING') RETURNING id"
)
_EXPIRED = text(
    "SELECT id, status, started_at < queued_at AS requeued_before, lease_expires_at "
    "FROM roottrail.investigation "
    "WHERE status IN ('RUNNING', 'REPORTING') AND lease_expires_at < now() "
    "ORDER BY lease_expires_at FOR UPDATE SKIP LOCKED LIMIT :limit"
)
_REQUEUE = text(
    "UPDATE roottrail.investigation SET status = 'QUEUED', "
    "queued_at = greatest(now(), started_at + interval '1 microsecond'), "
    "lease_owner = NULL, lease_expires_at = NULL WHERE id = :id AND status = 'RUNNING'"
)
_HALT_SET = (
    "SET status = 'HALTED', completed_at = now(), lease_owner = NULL, lease_expires_at = NULL, "
    "verification_status = coalesce(verification_status, 'UNVERIFIED_KILL_SWITCH'), "
    "excluded_from_accuracy = coalesce(coalesce(verification_status, 'UNVERIFIED_KILL_SWITCH') "
    "IN ('UNVERIFIED_KILL_SWITCH', 'UNVERIFIED_DEADLINE'), false), "
    "limitations = limitations || CAST(:limitation AS jsonb) "
)
_HALT_OWNED = text(
    "UPDATE roottrail.investigation "
    + _HALT_SET
    + "WHERE id = :id AND lease_owner = :owner AND status IN ('RUNNING', 'REPORTING') RETURNING id"
)
_HALT_EXPIRED = text(
    "UPDATE roottrail.investigation "
    + _HALT_SET
    + "WHERE id = :id AND status IN ('RUNNING', 'REPORTING')"
)
_FAIL_EXPIRED = text(
    "UPDATE roottrail.investigation SET status = 'FAILED', outcome = :outcome, "
    "completed_at = now(), lease_owner = NULL, lease_expires_at = NULL, "
    "limitations = limitations || CAST(:limitation AS jsonb) WHERE id = :id"
)

LEASE_EXPIRED: Final = "LEASE_EXPIRED"
WORKER_ERROR: Final = "WORKER_ERROR"
KILL_SWITCH: Final = "KILL_SWITCH"
"""Halt reason: an active global or service kill switch (the pipeline's `HALT_KILL_SWITCH`)."""
KILL_SWITCH_UNCONFIRMED: Final = "KILL_SWITCH_UNCONFIRMED"
"""Halt reason: the kill-switch state could not be confirmed (FR-038)."""
HALT_REASONS: Final = frozenset({KILL_SWITCH, KILL_SWITCH_UNCONFIRMED})
_KILL_SWITCH_SOURCE: Final = "kill-switch"  # as the pipeline's own halt limitation (T090)

HaltSince = Callable[[], datetime | None]
"""Read after the expired leases are selected: leases that expired at or after the returned time
expired because their worker could not confirm the kill switch (`None`: no such window)."""


def limitation(problem: str, impact: str, *, source: str = "worker") -> str:
    """One `Investigation.limitations` entry (`{source, problem, impact}`) as a JSON array."""
    return json.dumps([{"source": source, "problem": problem, "impact": impact}])


def halt_limitation(reason: str) -> str:
    return limitation(
        reason,
        f"the investigation was halted ({reason}) before it finished; no RCA was published",
        source=_KILL_SWITCH_SOURCE,
    )


@dataclass(frozen=True, slots=True)
class ClaimedInvestigation:
    """An investigation this worker now owns (`RUNNING`, leased)."""

    id: UUID
    service_id: UUID
    severity_rank: int
    first_alert_at: datetime
    started_at: datetime
    lease_owner: str
    lease_expires_at: datetime


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    requeued: tuple[UUID, ...] = ()
    failed: tuple[UUID, ...] = ()
    halted: tuple[UUID, ...] = ()


class QueueRepository(Protocol):
    async def claim(
        self, owner: str, *, max_active: int, lease_ttl: timedelta
    ) -> ClaimedInvestigation | None: ...

    async def heartbeat(self, investigation_id: UUID, owner: str, lease_ttl: timedelta) -> bool: ...

    async def release(self, investigation_id: UUID, owner: str) -> None: ...

    async def fail_if_unfinished(
        self, investigation_id: UUID, owner: str, problem: str
    ) -> bool: ...

    async def halt_if_unfinished(self, investigation_id: UUID, owner: str, reason: str) -> bool: ...

    async def recover_expired(
        self, *, limit: int = 100, halt_since: HaltSince | None = None
    ) -> RecoveryReport: ...


class PostgresQueueRepository:
    """`QueueRepository` as `roottrail_app` (each call is its own transaction)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def claim(
        self, owner: str, *, max_active: int, lease_ttl: timedelta
    ) -> ClaimedInvestigation | None:
        """Claim the next investigation, or `None` (queue empty, cap reached, or all stopped)."""
        async with self._engine.begin() as conn:
            await conn.execute(_LOCK, {"key": QUEUE_LOCK_KEY})
            active = int((await conn.execute(_COUNT_ACTIVE)).scalar_one())
            if active >= max_active:
                return None
            picked = (await conn.execute(_NEXT)).scalar_one_or_none()
            if picked is None:
                return None
            row = (
                await conn.execute(
                    _START, {"id": picked, "owner": owner, "ttl": lease_ttl.total_seconds()}
                )
            ).one()
            return ClaimedInvestigation(
                id=row[0],
                service_id=row[1],
                severity_rank=int(row[2]),
                first_alert_at=row[3],
                started_at=row[4],
                lease_owner=owner,
                lease_expires_at=row[5],
            )

    async def heartbeat(self, investigation_id: UUID, owner: str, lease_ttl: timedelta) -> bool:
        """Extend the lease; `False` when this worker no longer owns the investigation.

        A finished investigation (e.g. `COMPLETED`, still delivering) whose lease this worker has
        not released yet is still owned: `True`, and its lease is left as it is."""
        async with self._engine.begin() as conn:
            result = await conn.execute(
                _HEARTBEAT,
                {"id": investigation_id, "owner": owner, "ttl": lease_ttl.total_seconds()},
            )
            return result.first() is not None

    async def release(self, investigation_id: UUID, owner: str) -> None:
        """Clear the lease of an investigation that has left `RUNNING`/`REPORTING`."""
        async with self._engine.begin() as conn:
            await conn.execute(_RELEASE, {"id": investigation_id, "owner": owner})

    async def fail_if_unfinished(self, investigation_id: UUID, owner: str, problem: str) -> bool:
        """`FAILED` (outcome `FAILED`) if the run ended without finishing the investigation."""
        async with self._engine.begin() as conn:
            result = await conn.execute(
                _FAIL_OWNED,
                {
                    "id": investigation_id,
                    "owner": owner,
                    "outcome": Outcome.FAILED.value,
                    "limitation": limitation(problem, "the investigation ended without an RCA"),
                },
            )
            return result.first() is not None

    async def halt_if_unfinished(self, investigation_id: UUID, owner: str, reason: str) -> bool:
        """`HALTED` (kill switch, `reason`) if this owner's run ended without a final status."""
        async with self._engine.begin() as conn:
            result = await conn.execute(
                _HALT_OWNED,
                {"id": investigation_id, "owner": owner, "limitation": halt_limitation(reason)},
            )
            return result.first() is not None

    async def recover_expired(
        self, *, limit: int = 100, halt_since: HaltSince | None = None
    ) -> RecoveryReport:
        """Re-queue (once) or fail investigations whose worker stopped heartbeating; halt those
        whose lease expired inside the caller's unconfirmed kill-switch window (`halt_since`)."""
        requeued: list[UUID] = []
        failed: list[UUID] = []
        halted: list[UUID] = []
        async with self._engine.begin() as conn:
            rows = (await conn.execute(_EXPIRED, {"limit": limit})).all()
            # Read after the SELECT: a call that hung on an unreachable database sees the window
            # its worker noticed meanwhile.
            since = halt_since() if halt_since is not None and rows else None
            for investigation_id, status, requeued_before, expired_at in rows:
                if since is not None and expired_at >= since:
                    await conn.execute(
                        _HALT_EXPIRED,
                        {
                            "id": investigation_id,
                            "limitation": halt_limitation(KILL_SWITCH_UNCONFIRMED),
                        },
                    )
                    halted.append(investigation_id)
                    continue
                if status == InvestigationStatus.RUNNING.value and not requeued_before:
                    await conn.execute(_REQUEUE, {"id": investigation_id})
                    requeued.append(investigation_id)
                    continue
                await conn.execute(
                    _FAIL_EXPIRED,
                    {
                        "id": investigation_id,
                        "outcome": Outcome.FAILED.value,
                        "limitation": limitation(
                            LEASE_EXPIRED,
                            "the worker running the investigation stopped; it was not re-run",
                        ),
                    },
                )
                failed.append(investigation_id)
        return RecoveryReport(requeued=tuple(requeued), failed=tuple(failed), halted=tuple(halted))
