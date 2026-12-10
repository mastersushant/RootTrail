"""``KillSwitchGuard``: the check before every model/connector call, dequeue and intake (R11)."""

import uuid

from roottrail_safety.killswitch.kill_switch_state import (
    KillSwitchDecision,
    KillSwitchReason,
    KillSwitchState,
)

__all__ = ["KillSwitchEngaged", "KillSwitchGuard"]


class KillSwitchEngaged(Exception):  # noqa: N818 - names the state, as the spec does
    """Agent activity is halted (active switch, or state unconfirmed: fail closed)."""

    def __init__(self, reason: KillSwitchReason, service_id: uuid.UUID | None) -> None:
        super().__init__(f"kill switch: {reason.value}")
        self.reason = reason
        self.service_id = service_id


class KillSwitchGuard:
    def __init__(self, state: KillSwitchState) -> None:
        self._state = state

    def decision(self, service_id: uuid.UUID | None = None) -> KillSwitchDecision:
        return self._state.decision(service_id)

    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        return self._state.decision(service_id).blocked

    def check(self, service_id: uuid.UUID | None = None) -> None:
        """Raise ``KillSwitchEngaged`` unless activity for ``service_id`` is confirmed allowed."""
        decision = self._state.decision(service_id)
        if decision.blocked:
            raise KillSwitchEngaged(decision.reason or KillSwitchReason.UNCONFIRMED, service_id)
