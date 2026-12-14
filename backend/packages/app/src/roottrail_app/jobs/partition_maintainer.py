"""Daily partition maintenance: future partitions of the trace and audit tables (R16, T179).

`trace_step` and `evidence_item` are kept 12 weeks ahead and `audit_event` about 6 months ahead,
as revisions 0004 and 0005 created them, so inserts never find their partition missing. The
partitions are created through `TraceRetentionPurger.ensure_partitions` (the migrator-owned
`roottrail.ensure_partitions`, executable only by `roottrail_retention`) on the retention task's own
pool. Scheduled daily inside `roottrail-worker` and run by `roottrail-worker job retention` after
the purge.
"""

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from roottrail_domain.clock import Clock
from roottrail_safety.trace import TraceRetentionPurger

__all__ = [
    "PARTITION_MAINTAINER_INTERVAL",
    "PARTITION_MAINTAINER_TASK_NAME",
    "PartitionMaintainer",
]

PARTITION_MAINTAINER_TASK_NAME: Final = "partition-maintainer"
PARTITION_MAINTAINER_INTERVAL: Final = timedelta(days=1)

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PartitionMaintainer:
    purger: TraceRetentionPurger
    clock: Clock

    async def run(self) -> dict[str, int]:
        """Create the missing future partitions; returns how many were created per table."""
        created = await self.purger.ensure_partitions(self.clock.now())
        if any(created.values()):  # numbers only: the log redactor drops free-form fields
            _log.info("partitions created", extra={"partitions_created": sum(created.values())})
        return created
