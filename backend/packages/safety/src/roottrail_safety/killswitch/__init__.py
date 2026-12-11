"""Global and per-service kill switch, fail closed (research R11, FR-017, FR-038)."""

from roottrail_safety.killswitch.kill_switch_guard import KillSwitchEngaged, KillSwitchGuard
from roottrail_safety.killswitch.kill_switch_listener import (
    CHANNEL,
    KillSwitchListener,
    SnapshotSource,
)
from roottrail_safety.killswitch.kill_switch_service import (
    MAX_REASON_LENGTH,
    KillSwitchRecord,
    KillSwitchService,
    service_id_of,
)
from roottrail_safety.killswitch.kill_switch_state import (
    GLOBAL_SCOPE,
    POLL_INTERVAL,
    KillSwitchDecision,
    KillSwitchReason,
    KillSwitchSettings,
    KillSwitchSnapshot,
    KillSwitchState,
    service_scope,
)

__all__ = [
    "CHANNEL",
    "GLOBAL_SCOPE",
    "MAX_REASON_LENGTH",
    "POLL_INTERVAL",
    "KillSwitchDecision",
    "KillSwitchEngaged",
    "KillSwitchGuard",
    "KillSwitchListener",
    "KillSwitchReason",
    "KillSwitchRecord",
    "KillSwitchService",
    "KillSwitchSettings",
    "KillSwitchSnapshot",
    "KillSwitchState",
    "SnapshotSource",
    "service_id_of",
    "service_scope",
]
