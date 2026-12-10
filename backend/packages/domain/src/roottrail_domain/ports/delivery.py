"""Port from the pipeline to RCA delivery (`roottrail_delivery.DeliveryService`, T093/T160)."""

from typing import Protocol
from uuid import UUID


class RcaPublisher(Protocol):
    """Delivers RCAs to the channel chosen by the service's posting mode (FR-022, FR-023).

    Implementations record `DeliveryAttempt` rows and retry; they never raise for a delivery
    failure (the attempt is recorded as `FAILED`/`GAVE_UP` instead).
    """

    async def publish(self, investigation_id: UUID, rca_version: int) -> None:
        """Post RCA `rca_version` of the investigation as a new message."""
        ...

    async def amend(self, investigation_id: UUID, rca_version: int) -> None:
        """Update the posted RCA to `rca_version` (late members, auto-resolve; R4, T160)."""
        ...

    async def reply(self, investigation_id: UUID, message: str) -> None:
        """Reply in the posted RCA's thread (`message` is already redacted, plain text)."""
        ...
