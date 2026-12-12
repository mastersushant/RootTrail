"""Investigation-level human acknowledgement (FR-036, research R20, T115).

``AcknowledgementService`` implements the ``AcknowledgementRecorder`` port. In one transaction:

1. ``Investigation.human_action_at``/``_source``/``_by`` are set once (first wins): the Mattermost
   **Acknowledge** Confirm is ``MATTERMOST_ACKNOWLEDGE``; ``POST …/acknowledge``, grades,
   usefulness ratings and re-delivery requests are ``ROOTTRAIL_ACTION``;
2. ``Investigation.resolver`` (grade reminders, T145) is set from ``human_action_by`` when unset;
3. the member alerts' ``acknowledged_at``/``ack_source``/``acknowledged_by`` take the human action
   where it is earlier than theirs (they only ever move earlier; an earlier Alertmanager silence
   stays);
4. ``Investigation.acknowledged_at``/``ack_source``/``acknowledged_by`` are recomputed as the
   earliest member acknowledgement, and also only move earlier.

The silence side (``ack_tracker``, T143) feeds the same alert columns.
"""

from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from roottrail_domain.model import HumanActionSource

__all__ = ["AcknowledgementService", "recompute_investigation_acknowledgement"]

_SET_HUMAN_ACTION: Final = text(
    "UPDATE roottrail.investigation SET human_action_at = :at, human_action_source = :source, "
    "human_action_by = :actor WHERE id = :id AND human_action_at IS NULL RETURNING id"
)
_SET_RESOLVER: Final = text(
    "UPDATE roottrail.investigation SET resolver = human_action_by "
    "WHERE id = :id AND resolver IS NULL AND human_action_by IS NOT NULL"
)
_PROPAGATE: Final = text(
    "UPDATE roottrail.alert SET acknowledged_at = :at, ack_source = :source, "
    "acknowledged_by = :actor WHERE investigation_id = :id "
    "AND (acknowledged_at IS NULL OR acknowledged_at > :at)"
)
_EARLIEST: Final = text(
    "UPDATE roottrail.investigation AS i SET acknowledged_at = a.acknowledged_at, "
    "ack_source = a.ack_source, acknowledged_by = a.acknowledged_by "
    "FROM (SELECT acknowledged_at, ack_source, acknowledged_by FROM roottrail.alert "
    "      WHERE investigation_id = :id AND acknowledged_at IS NOT NULL "
    "      ORDER BY acknowledged_at, id LIMIT 1) AS a "
    "WHERE i.id = :id AND (i.acknowledged_at IS NULL OR i.acknowledged_at > a.acknowledged_at)"
)
_RESOLVER_FROM_ACK: Final = text(
    "UPDATE roottrail.investigation SET resolver = acknowledged_by "
    "WHERE id = :id AND resolver IS NULL AND acknowledged_by IS NOT NULL "
    "AND ack_source IN ('MATTERMOST_ACKNOWLEDGE', 'ROOTTRAIL_ACTION')"
)


async def recompute_investigation_acknowledgement(
    conn: AsyncConnection, investigation_id: UUID
) -> None:
    """Step 4, shared with the silence side (``ack_tracker``): the investigation's
    ``acknowledged_at``/``ack_source``/``acknowledged_by`` become the earliest member
    acknowledgement (only moving earlier), and ``resolver`` is taken from ``acknowledged_by`` when
    unset and that is an SSO or Mattermost identity, never a free-text silence ``createdBy``."""
    await conn.execute(_EARLIEST, {"id": investigation_id})
    await conn.execute(_RESOLVER_FROM_ACK, {"id": investigation_id})


class AcknowledgementService:
    """``AcknowledgementRecorder`` over the ``roottrail_app`` engine (one transaction a call)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def record(
        self,
        investigation_id: UUID,
        source: HumanActionSource,
        actor: str,
        at: datetime,
    ) -> bool:
        """``True`` if this call set the investigation's human action, ``False`` if one was
        already recorded (or the investigation does not exist)."""
        if not actor:
            msg = "an acknowledgement needs the acting identity"
            raise ValueError(msg)
        params = {"id": investigation_id, "at": at, "source": source.value, "actor": actor}
        async with self._engine.begin() as conn:
            row = (await conn.execute(_SET_HUMAN_ACTION, params)).first()
            await conn.execute(_SET_RESOLVER, {"id": investigation_id})
            if row is None:
                return False
            await conn.execute(_PROPAGATE, {**params, "source": source.ack_source.value})
            await recompute_investigation_acknowledgement(conn, investigation_id)
        return True
