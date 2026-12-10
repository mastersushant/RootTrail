"""Acknowledgement ports (FR-036, research R20)."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from roottrail_domain.model import HumanActionSource, SilenceSnapshot


class SilenceSource(Protocol):
    """Read-only reader of an alert source's silences (`roottrail_connectors.alertsource`)."""

    async def silences(self, source_instance: str) -> SilenceSnapshot:
        """Active and expired silences of the configured alert source `source_instance`.

        Raises the connector errors of the SPI (`SourceUnavailable`, `SourceTimeout`, ...).
        """
        ...


class AcknowledgementRecorder(Protocol):
    """Records the first investigation-level human acknowledgement (first wins, T115)."""

    async def record(
        self,
        investigation_id: UUID,
        source: HumanActionSource,
        actor: str,
        at: datetime,
    ) -> bool:
        """`True` if this call set the acknowledgement, `False` if one was already recorded."""
        ...


class NoOpAcknowledgementRecorder:
    """Default until T115: records nothing."""

    async def record(
        self,
        investigation_id: UUID,
        source: HumanActionSource,
        actor: str,
        at: datetime,
    ) -> bool:
        del investigation_id, source, actor, at
        return False
