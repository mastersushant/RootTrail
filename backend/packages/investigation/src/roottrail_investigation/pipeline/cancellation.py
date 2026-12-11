"""Cancellation of a running investigation (mechanics only, R1/R11; who cancels is T106).

The SPI's ``ExecutionContext`` deliberately has no cancel token: an in-flight connector or model
call is stopped by asyncio task cancellation. ``CancelToken`` is the pipeline-side handle the
worker holds per running investigation: ``cancel(reason)`` records the reason (``KILL_SWITCH``,
``KILL_SWITCH_UNCONFIRMED``, ...) and the pipeline, which watches the token, cancels its own work
task, so the in-flight call is interrupted, then finalises the investigation as ``HALTED``.
"""

import asyncio

__all__ = ["CancelToken", "InvestigationCancelled"]


class InvestigationCancelled(Exception):  # noqa: N818 - names the event, like the SPI errors
    """Raised at a step boundary once the token is cancelled."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"investigation cancelled: {reason}")
        self.reason = reason


class CancelToken:
    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._reason: str | None = None

    def cancel(self, reason: str) -> None:
        """Idempotent; the first reason wins."""
        if self._reason is None:
            self._reason = reason[:100] or "CANCELLED"
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        return self._reason

    async def wait(self) -> None:
        await self._event.wait()

    def raise_if_cancelled(self) -> None:
        """The step-boundary check."""
        if self._reason is not None:
            raise InvestigationCancelled(self._reason)
