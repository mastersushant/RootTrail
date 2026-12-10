"""Kill switch (FR-017, FR-038, R11): active scopes block guards; stale or failed reads are
UNCONFIRMED and treated as an active global switch; only a successful read recovers; startup
rejects a staleness of 10 s or more."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from roottrail_domain.clock import FixedClock
from roottrail_safety.killswitch import (
    GLOBAL_SCOPE,
    KillSwitchEngaged,
    KillSwitchGuard,
    KillSwitchListener,
    KillSwitchReason,
    KillSwitchSettings,
    KillSwitchState,
    SnapshotSource,
    service_scope,
)

SVC = uuid.uuid4()
OTHER = uuid.uuid4()


class FakeMonotonic:
    """A manually driven monotonic clock (seconds)."""

    def __init__(self) -> None:
        self.value = 1_000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, delta: timedelta) -> None:
        self.value += delta.total_seconds()


def _state() -> tuple[KillSwitchState, FakeMonotonic]:
    clock = FixedClock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    monotonic = FakeMonotonic()
    return KillSwitchState(clock, monotonic=monotonic), monotonic


def test_never_read_is_unconfirmed() -> None:
    state, _ = _state()
    with pytest.raises(KillSwitchEngaged) as raised:
        KillSwitchGuard(state).check(SVC)
    assert raised.value.reason is KillSwitchReason.UNCONFIRMED


def test_active_scopes_block() -> None:
    state, _ = _state()
    guard = KillSwitchGuard(state)
    state.apply_snapshot({GLOBAL_SCOPE: False, service_scope(SVC): True})
    assert guard.decision(SVC).reason is KillSwitchReason.ACTIVE_SERVICE
    assert not guard.is_blocked(OTHER)
    guard.check(OTHER)
    state.apply_snapshot({GLOBAL_SCOPE: True})
    assert guard.decision(OTHER).reason is KillSwitchReason.ACTIVE_GLOBAL
    assert guard.is_blocked(None)
    state.apply_snapshot({GLOBAL_SCOPE: False})
    guard.check(SVC)


def test_staleness_fails_closed_as_global() -> None:
    state, clock = _state()
    guard = KillSwitchGuard(state)
    state.apply_snapshot({})
    clock.advance(timedelta(seconds=6))
    guard.check(SVC)  # exactly at the limit: still confirmed
    clock.advance(timedelta(milliseconds=1))
    assert guard.decision(SVC).reason is KillSwitchReason.UNCONFIRMED
    assert guard.is_blocked(OTHER)
    assert guard.is_blocked(None)


def test_failed_read_blocks_until_a_successful_read() -> None:
    state, clock = _state()
    guard = KillSwitchGuard(state)
    state.apply_snapshot({})
    state.mark_read_failed()
    assert guard.decision(SVC).reason is KillSwitchReason.UNCONFIRMED
    clock.advance(timedelta(seconds=1))
    assert guard.is_blocked(SVC)  # time passing alone never recovers
    state.apply_snapshot({})
    assert not guard.is_blocked(SVC)


def test_wall_clock_step_back_does_not_keep_the_state_confirmed() -> None:
    """Staleness is measured on the monotonic clock: a backwards NTP step of the wall clock must
    not keep an old read "confirmed" (fail open)."""
    wall = FixedClock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    monotonic = FakeMonotonic()
    state = KillSwitchState(wall, monotonic=monotonic)
    state.apply_snapshot({GLOBAL_SCOPE: False})
    wall.set(datetime(2026, 12, 10, 11, 0, tzinfo=UTC))  # the wall clock steps back one hour
    monotonic.advance(timedelta(minutes=30))  # 30 minutes with no successful read
    assert state.decision().reason is KillSwitchReason.UNCONFIRMED


def test_wall_clock_jump_forward_does_not_matter() -> None:
    wall = FixedClock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    monotonic = FakeMonotonic()
    state = KillSwitchState(wall, monotonic=monotonic)
    state.apply_snapshot({})
    wall.advance(timedelta(hours=1))
    assert not state.decision().blocked
    assert state.confirmed_at == datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def test_negative_monotonic_age_is_unconfirmed() -> None:
    state, monotonic = _state()
    state.apply_snapshot({})
    monotonic.value -= 1.0
    assert state.decision().reason is KillSwitchReason.UNCONFIRMED


def test_default_monotonic_source_is_used() -> None:
    state = KillSwitchState(FixedClock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC)))
    state.apply_snapshot({})
    assert not state.decision().blocked


@pytest.mark.parametrize("seconds", [10, 11, 2, 1])
def test_startup_rejects_invalid_staleness(seconds: int) -> None:
    with pytest.raises(ValidationError):
        KillSwitchSettings(max_staleness=timedelta(seconds=seconds))


def test_default_and_custom_staleness() -> None:
    assert KillSwitchSettings().max_staleness == timedelta(seconds=6)
    assert KillSwitchSettings(max_staleness=timedelta(seconds=9.5)).max_staleness.seconds == 9


class FakeSource:
    def __init__(self, rows: dict[str, bool], *, fail_read: bool = False) -> None:
        self.rows = rows
        self.fail_read = fail_read
        self.closed = False

    async def read(self) -> dict[str, bool]:
        if self.fail_read:
            msg = "connection lost"
            raise OSError(msg)
        return dict(self.rows)

    async def wait_for_notify(self, timeout_s: float) -> None:
        await asyncio.sleep(timeout_s)

    async def close(self) -> None:
        self.closed = True


async def test_listener_applies_snapshots_and_fails_closed_on_errors() -> None:
    state, _ = _state()
    sources = [FakeSource({service_scope(SVC): True}), FakeSource({}, fail_read=True)]
    connects = iter(sources)

    async def connect() -> SnapshotSource:
        return next(connects, sources[-1])

    listener = KillSwitchListener(state, connect, poll_interval_s=0.01)
    task = asyncio.create_task(listener.run())
    await asyncio.sleep(0.005)
    assert state.decision(SVC).reason is KillSwitchReason.ACTIVE_SERVICE
    sources[0].fail_read = True  # the next poll fails
    await asyncio.sleep(0.05)
    assert state.decision(OTHER).reason is KillSwitchReason.UNCONFIRMED
    assert sources[0].closed
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
