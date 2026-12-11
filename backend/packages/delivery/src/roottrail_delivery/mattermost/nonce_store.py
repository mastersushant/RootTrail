"""Single-use nonces of the state-changing callbacks (FR-039; table ``roottrail.callback_nonce``,
revision 0007).

A nonce is inserted only after its user-bound step (the ephemeral **Confirm**, or a grade dialog)
reached the user, and is consumed exactly once by one atomic ``UPDATE ... WHERE used_at IS NULL``
that also matches the signed binding (investigation, action, Mattermost user) and the expiry: of
two concurrent presses only one gets the row back.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

__all__ = ["IssuedNonce", "NonceStore", "SqlNonceStore"]

_INSERT: Final = text(
    "INSERT INTO roottrail.callback_nonce "
    "(nonce, investigation_id, action, mattermost_user_id, expires_at) "
    "VALUES (:nonce, :investigation_id, :action, :user_id, :expires_at)"
)
_USABLE: Final = text(
    "SELECT 1 FROM roottrail.callback_nonce WHERE nonce = :nonce AND used_at IS NULL "
    "AND expires_at > :now"
)
_CONSUME: Final = text(
    "UPDATE roottrail.callback_nonce SET used_at = :now, used_by = :used_by "
    "WHERE nonce = :nonce AND used_at IS NULL AND investigation_id = :investigation_id "
    "AND action = :action AND mattermost_user_id = :user_id AND expires_at > :now "
    "RETURNING nonce"
)


@dataclass(frozen=True, slots=True)
class IssuedNonce:
    nonce: str
    investigation_id: uuid.UUID
    action: str
    mattermost_user_id: str
    expires_at: datetime


class NonceStore(Protocol):
    async def issue(self, issued: IssuedNonce) -> None:
        """Store a nonce whose user-bound step has been sent."""
        ...

    async def usable(self, nonce: str, now: datetime) -> bool:
        """Whether the nonce exists, is unused and unexpired (a read-only pre-check)."""
        ...

    async def consume(self, issued: IssuedNonce, used_by: str, now: datetime) -> bool:
        """Mark the nonce used; ``False`` if it is unknown, used, expired or bound otherwise."""
        ...


class SqlNonceStore:
    """Each call is its own transaction on the ``roottrail_app`` engine."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def issue(self, issued: IssuedNonce) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                _INSERT,
                {
                    "nonce": issued.nonce,
                    "investigation_id": issued.investigation_id,
                    "action": issued.action,
                    "user_id": issued.mattermost_user_id,
                    "expires_at": issued.expires_at,
                },
            )

    async def usable(self, nonce: str, now: datetime) -> bool:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_USABLE, {"nonce": nonce, "now": now})).first()
        return row is not None

    async def consume(self, issued: IssuedNonce, used_by: str, now: datetime) -> bool:
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    _CONSUME,
                    {
                        "nonce": issued.nonce,
                        "investigation_id": issued.investigation_id,
                        "action": issued.action,
                        "user_id": issued.mattermost_user_id,
                        "used_by": used_by,
                        "now": now,
                    },
                )
            ).first()
        return row is not None
