"""``KillSwitchListener``: keeps a ``KillSwitchState`` current (research R11).

A dedicated psycopg 3 async connection ``LISTEN``s on ``roottrail_kill_switch``; every notification
and every poll tick (default 2 s, the fallback for dropped connections) re-reads the whole
``kill_switch`` table, so a lost or malformed notification can never leave a stale "released"
state. Any failure marks the state as failed (``UNCONFIRMED``, fail closed) until a later read
succeeds; the connection is then re-established.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Final, Protocol, Self

import psycopg

from roottrail_safety.killswitch.kill_switch_state import KillSwitchState

__all__ = ["CHANNEL", "KillSwitchListener", "SnapshotSource"]

CHANNEL: Final = "roottrail_kill_switch"
_SNAPSHOT_SQL: Final = "SELECT scope, active FROM roottrail.kill_switch"
_RECONNECT_DELAY_S: Final = 1.0

_log = logging.getLogger(__name__)


class SnapshotSource(Protocol):
    """A live connection that yields table snapshots and waits for notifications."""

    async def read(self) -> dict[str, bool]: ...

    async def wait_for_notify(self, timeout_s: float) -> None:
        """Return after a notification or after ``timeout_s``; raise if the connection broke."""
        ...

    async def close(self) -> None: ...


class _PsycopgSource:
    def __init__(self, conn: psycopg.AsyncConnection[tuple[str, bool]]) -> None:
        self._conn = conn

    @classmethod
    async def connect(cls, conninfo: str) -> Self:
        conn: psycopg.AsyncConnection[tuple[str, bool]] = await psycopg.AsyncConnection.connect(
            conninfo, autocommit=True
        )
        await conn.execute(f"LISTEN {CHANNEL}")
        return cls(conn)

    async def read(self) -> dict[str, bool]:
        cursor = await self._conn.execute(_SNAPSHOT_SQL)
        return {str(scope): bool(active) for scope, active in await cursor.fetchall()}

    async def wait_for_notify(self, timeout_s: float) -> None:
        async for _ in self._conn.notifies(timeout=timeout_s, stop_after=1):
            return

    async def close(self) -> None:
        await self._conn.close()


class KillSwitchListener:
    def __init__(
        self,
        state: KillSwitchState,
        connect: Callable[[], Awaitable[SnapshotSource]],
        *,
        poll_interval_s: float = 2.0,
    ) -> None:
        self._state = state
        self._connect = connect
        self._poll_interval_s = poll_interval_s

    @classmethod
    def from_conninfo(
        cls, state: KillSwitchState, conninfo: str, *, poll_interval_s: float = 2.0
    ) -> Self:
        """``conninfo`` is a libpq connection string for the ``roottrail_app`` role."""

        async def connect() -> SnapshotSource:
            return await _PsycopgSource.connect(conninfo)

        return cls(state, connect, poll_interval_s=poll_interval_s)

    async def run(self) -> None:
        """Run until cancelled."""
        while True:
            source: SnapshotSource | None = None
            try:
                source = await self._connect()
                while True:
                    self._state.apply_snapshot(await source.read())
                    await source.wait_for_notify(self._poll_interval_s)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - any failure fails closed, then reconnect
                self._state.mark_read_failed()
                _log.warning("kill-switch read failed", extra={"error": type(exc).__name__})
            finally:
                if source is not None:
                    with suppress(Exception):  # closing a broken connection
                        await source.close()
            await asyncio.sleep(_RECONNECT_DELAY_S)
