"""Global and per-service kill switch, fail closed (research R11, FR-017, FR-038)."""

from roottrail_safety.killswitch.kill_switch_guard import KillSwitchEngaged, KillSwitchGuard
from roottrail_safety.killswitch.kill_switch_listener import (
    CHANNEL,
    KillSwitchListener,
    SnapshotSource,
)
from roottrail_safety.killswitch.kill_switch_state import (
    GLOBAL_SCOPE,
    POLL_INTERVAL,
    KillSwitchDecision,
    KillSwitchReason,
    KillSwitchSettings,
    KillSwitchState,
    service_scope,
)

__all__ = [
    "CHANNEL",
    "GLOBAL_SCOPE",
    "POLL_INTERVAL",
    "KillSwitchDecision",
    "KillSwitchEngaged",
    "KillSwitchGuard",
    "KillSwitchListener",
    "KillSwitchReason",
    "KillSwitchSettings",
    "KillSwitchState",
    "SnapshotSource",
    "service_scope",
]
