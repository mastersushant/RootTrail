"""A shared Postgres `LISTEN` connection that dispatches notification payloads to subscribers.

One dedicated psycopg async connection (autocommit) per process listens on a set of channels; on a
connection failure it reconnects with a back-off. Subscribers must not rely on it alone: every user
of a listener also polls (`roottrail.worker-call.poll-interval`), so a lost notification only
delays, never loses, a hand-off.
"""

import asyncio
import contextlib
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Final

import psycopg
import structlog
from psycopg import sql

_log = structlog.get_logger(__name__)
_RECONNECT_DELAY: Final = 1.0

Handler = Callable[[str], None]


class NotificationListener:
    """`LISTEN` on `channels`; call `start()` once and `stop()` at shutdown."""

    def __init__(self, conninfo: str, channels: Sequence[str]) -> None:
        self._conninfo = conninfo
        self._channels = tuple(channels)
        self._handlers: dict[str, list[Handler]] = defaultdict(list)
        self._task: asyncio.Task[None] | None = None
        self._listening = asyncio.Event()

    def add_handler(self, channel: str, handler: Handler) -> None:
        if channel not in self._channels:
            msg = f"not listening on {channel!r}"
            raise ValueError(msg)
        self._handlers[channel].append(handler)

    def remove_handler(self, channel: str, handler: Handler) -> None:
        with contextlib.suppress(ValueError):
            self._handlers[channel].remove(handler)

    @property
    def listening(self) -> bool:
        return self._listening.is_set()

    async def wait_listening(self, timeout: float) -> bool:  # noqa: ASYNC109 - plain bound wait
        try:
            await asyncio.wait_for(self._listening.wait(), timeout=timeout)
        except TimeoutError:
            return False
        return True

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="pg-listener")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._listening.clear()

    async def _run(self) -> None:
        while True:
            try:
                await self._listen_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect on any connection failure
                _log.warning("pg_listener_reconnect", error=type(exc).__name__)
            self._listening.clear()
            await asyncio.sleep(_RECONNECT_DELAY)

    async def _listen_once(self) -> None:
        async with await psycopg.AsyncConnection.connect(self._conninfo, autocommit=True) as conn:
            for channel in self._channels:
                await conn.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))
            self._listening.set()
            async for notify in conn.notifies():
                for handler in tuple(self._handlers.get(notify.channel, ())):
                    try:
                        handler(notify.payload)
                    except Exception as exc:  # noqa: BLE001 - one bad handler must not stop others
                        _log.warning("pg_listener_handler_failed", error=type(exc).__name__)
