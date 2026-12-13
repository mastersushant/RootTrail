"""T063a: Alertmanager re-sends update the known alert, never insert or open work (FR-004, R4).

Alertmanager re-notifies a firing group every `repeat_interval`. A notification whose `alert_key`
has an open alert row updates that row (`notification_count` + 1, `last_seen_at`, `status`) and
never inserts a row or opens a second investigation; a resolved notification updates the status
(and end time) and closes the key's dedup scope, so a later firing notification with the same key
opens a new investigation (a key is never deduplicated forever). The SQL store is exercised by the
app's intake integration tests; here the intake transaction runs against an in-memory `IntakeStore`.
"""

import contextlib
import json
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from uuid import UUID

import pytest

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    AlertMembership,
    AlertSourceType,
    AlertStatus,
    AuditAction,
    IntakeDisposition,
    InvestigationStatus,
    MatcherOp,
)
from roottrail_investigation.correlation import (
    UNROUTED_CORRELATION_WINDOW,
    CurrentGroup,
    Deduplicator,
    HourlyCap,
    NewAlert,
    NewInvestigation,
    OpenAlert,
    Repeat,
    alert_key,
    service_lock_key,
)
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    IntakeDispositionResult,
    IntakeStore,
    RouteMatcher,
    RoutingRule,
    SourcePolicy,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventDraft

PAYLOADS: Final = Path(__file__).parents[1] / "intake" / "payloads"
T0: Final = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
PODINFO: Final = UUID("00000000-0000-7000-8000-0000000000aa")


@dataclass
class StoredAlert:
    row: NewAlert
    status: AlertStatus
    ends_at: datetime | None
    last_seen_at: datetime
    notification_count: int = 1
    dedup_open: bool = True


_ENDED: Final = frozenset(
    {
        InvestigationStatus.COMPLETED,
        InvestigationStatus.HALTED,
        InvestigationStatus.FAILED,
        InvestigationStatus.NOT_INVESTIGATED,
        InvestigationStatus.PURGED,
    }
)
_JOINABLE: Final = frozenset(
    {
        InvestigationStatus.QUEUED,
        InvestigationStatus.RUNNING,
        InvestigationStatus.NOT_INVESTIGATED,
    }
)


@dataclass
class StoredInvestigation:
    row: NewInvestigation
    severity_rank: int
    first_alert_at: datetime
    status: InvestigationStatus = InvestigationStatus.QUEUED
    completed_at: datetime | None = None
    auto_resolved: bool = False


class InMemoryIntakeStore:
    """Committed state plus the locks and notifications of the current transaction."""

    def __init__(self, rules: Sequence[RoutingRule]) -> None:
        self.rules = list(rules)
        self.alerts: dict[UUID, StoredAlert] = {}
        self.investigations: dict[UUID, StoredInvestigation] = {}
        self.locks: list[int] = []
        self.source_locks: list[str] = []
        self.audit: list[AuditEventDraft] = []
        self.notifications = 0
        self.max_investigations_per_hour = 20
        self.windows: dict[UUID, timedelta] = {}

    def window(self, service_id: UUID | None) -> timedelta:
        if service_id is None:
            return UNROUTED_CORRELATION_WINDOW
        return self.windows.get(service_id, timedelta(seconds=600))

    def finish(
        self,
        investigation_id: UUID,
        at: datetime,
        status: InvestigationStatus = InvestigationStatus.COMPLETED,
    ) -> None:
        stored = self.investigations[investigation_id]
        stored.status = status
        stored.completed_at = at

    async def close_expired(self, alert_key: str, now: datetime) -> None:
        for stored in self.alerts.values():
            if stored.row.alert_key != alert_key or not stored.dedup_open:
                continue
            window = self.window(stored.row.service_id)
            investigation_id = stored.row.investigation_id
            if investigation_id is None:
                expired = stored.last_seen_at < now - window
            else:
                group = self.investigations[investigation_id]
                ended = group.completed_at or group.row.group_opened_at
                expired = group.status in _ENDED and ended < now - window
            if expired:
                stored.dedup_open = False

    async def current_group(self, service_id: UUID, now: datetime) -> CurrentGroup | None:
        since = now - self.window(service_id)
        candidates = [
            i
            for i in self.investigations.values()
            if i.row.service_id == service_id
            and (
                (i.status in _JOINABLE and i.row.group_opened_at > since)
                or i.status is InvestigationStatus.REPORTING
                or (
                    i.status is InvestigationStatus.COMPLETED
                    and i.completed_at is not None
                    and i.completed_at > since
                )
            )
        ]
        if not candidates:
            return None
        latest = max(candidates, key=lambda i: (i.row.group_opened_at, i.row.id))
        return CurrentGroup(
            latest.row.id, latest.status, latest.row.not_investigated_reason, latest.severity_rank
        )

    async def mark_auto_resolved(self, investigation_id: UUID) -> bool:
        group = self.investigations[investigation_id]
        if group.status not in {InvestigationStatus.RUNNING, InvestigationStatus.REPORTING}:
            return False
        members = [a for a in self.alerts.values() if a.row.investigation_id == investigation_id]
        if not all(a.status is AlertStatus.RESOLVED for a in members):
            return False
        group.auto_resolved = True
        return True

    async def load_routing_rules(self) -> Sequence[RoutingRule]:
        return self.rules

    async def lock_service(self, service_id: UUID | None) -> None:
        self.locks.append(service_lock_key(service_id))

    async def lock_source(self, source_instance: str) -> None:
        self.source_locks.append(source_instance)

    async def count_new_investigations(self, source_instance: str, since: datetime) -> int:
        return sum(
            1
            for a in self.alerts.values()
            if a.row.source_instance == source_instance
            and a.row.membership is AlertMembership.PRIMARY
            and a.row.received_at > since
        )

    async def append_audit(self, draft: AuditEventDraft) -> None:
        self.audit.append(draft)

    async def find_open_alert(self, alert_key: str) -> OpenAlert | None:
        for stored in self.alerts.values():
            if stored.row.alert_key == alert_key and stored.dedup_open:
                return self._view(stored)
        return None

    async def find_closed_alert(self, alert_key: str) -> OpenAlert | None:
        closed = [
            a for a in self.alerts.values() if a.row.alert_key == alert_key and not a.dedup_open
        ]
        if not closed:
            return None
        return self._view(max(closed, key=lambda a: (a.row.received_at, a.row.id)))

    @staticmethod
    def _view(stored: StoredAlert) -> OpenAlert:
        return OpenAlert(
            id=stored.row.id,
            investigation_id=stored.row.investigation_id,
            service_id=stored.row.service_id,
            intake_disposition=stored.row.intake_disposition,
            status=stored.status,
            notification_count=stored.notification_count,
        )

    async def record_repeat(
        self,
        alert_id: UUID,
        *,
        status: AlertStatus,
        ends_at: datetime | None,
        seen_at: datetime | None,
        count: bool,
        close: bool = False,
    ) -> None:
        stored = self.alerts[alert_id]
        stored.status = status
        stored.ends_at = ends_at
        if close:
            stored.dedup_open = False
        if seen_at is not None:
            stored.last_seen_at = seen_at
        if count:
            stored.notification_count += 1

    async def hourly_cap(self, service_id: UUID, since: datetime) -> HourlyCap:
        started = sum(
            1
            for i in self.investigations.values()
            if i.row.service_id == service_id and i.row.queued_at and i.row.queued_at > since
        )
        return HourlyCap(self.max_investigations_per_hour, started)

    async def insert_investigation(self, investigation: NewInvestigation) -> None:
        self.investigations[investigation.id] = StoredInvestigation(
            investigation,
            investigation.severity_rank,
            investigation.first_alert_at,
            InvestigationStatus.QUEUED
            if investigation.not_investigated_reason is None
            else InvestigationStatus.NOT_INVESTIGATED,
        )

    async def join_investigation(
        self, investigation_id: UUID, *, severity_rank: int, starts_at: datetime
    ) -> None:
        stored = self.investigations[investigation_id]
        stored.severity_rank = min(stored.severity_rank, severity_rank)
        stored.first_alert_at = min(stored.first_alert_at, starts_at)

    async def insert_alert(self, alert: NewAlert) -> None:
        if any(a.row.alert_key == alert.alert_key and a.dedup_open for a in self.alerts.values()):
            msg = "alert_key_open_uidx violated"
            raise AssertionError(msg)
        self.alerts[alert.id] = StoredAlert(alert, alert.status, alert.ends_at, alert.received_at)

    async def notify_queued(self) -> None:
        self.notifications += 1


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(T0)


@pytest.fixture
def store() -> InMemoryIntakeStore:
    matcher = RouteMatcher(label="service", op=MatcherOp.EQUAL, value="podinfo")
    return InMemoryIntakeStore(
        [RoutingRule(service_id=PODINFO, priority=1, matchers=(matcher,), service_key="podinfo")]
    )


@pytest.fixture
def intake(store: InMemoryIntakeStore, clock: FixedClock) -> AlertIntakeService:
    @contextlib.asynccontextmanager
    async def unit_of_work() -> AsyncGenerator[IntakeStore]:
        yield store

    return AlertIntakeService(unit_of_work, clock)


@pytest.fixture
def normaliser(clock: FixedClock) -> AlertmanagerNormaliser:
    return AlertmanagerNormaliser(PipelineRedactor(HmacPseudonymiser(b"k" * 32)), clock)


def notification(name: str) -> bytes:
    return (PAYLOADS / name).read_bytes()


async def test_resend_of_firing_alert_updates_the_row_and_opens_nothing(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    body = notification("alertmanager_firing.json")
    first = await intake.ingest(normaliser.normalise(body, "local-alertmanager"))

    assert [r.disposition for r in first] == [IntakeDispositionResult.INVESTIGATED] * 2
    assert len(store.alerts) == 2
    assert len(store.investigations) == 1
    assert store.notifications == 1

    # repeat_interval later, Alertmanager re-sends the same group.
    for repeat in range(1, 4):
        seen = clock.advance(timedelta(hours=1))
        again = await intake.ingest(normaliser.normalise(body, "local-alertmanager"))

        assert [r.disposition for r in again] == [IntakeDispositionResult.DEDUPLICATED] * 2
        assert [r.alert_id for r in again] == [r.alert_id for r in first]
        assert {r.investigation_id for r in again} == {first[0].investigation_id}
        assert len(store.alerts) == 2, "a re-send never inserts a row"
        assert len(store.investigations) == 1, "a re-send never opens an investigation"
        assert store.notifications == 1, "nothing new is enqueued"
        for stored in store.alerts.values():
            assert stored.notification_count == 1 + repeat
            assert stored.last_seen_at == seen
            assert stored.status is AlertStatus.FIRING


async def test_resolved_notification_updates_status_only(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    await intake.ingest(
        normaliser.normalise(notification("alertmanager_firing.json"), "local-alertmanager")
    )
    error_rate = next(a for a in store.alerts.values() if a.row.name == "DemoHighErrorRate")
    before = replace(error_rate)

    clock.advance(timedelta(minutes=20))
    results = await intake.ingest(
        normaliser.normalise(notification("alertmanager_resolved.json"), "local-alertmanager")
    )

    assert [r.disposition for r in results] == [IntakeDispositionResult.DEDUPLICATED]
    assert results[0].alert_id == error_rate.row.id
    assert error_rate.status is AlertStatus.RESOLVED
    assert error_rate.ends_at == datetime(2026, 12, 10, 9, 20, tzinfo=UTC)
    assert error_rate.notification_count == before.notification_count
    assert error_rate.last_seen_at == before.last_seen_at
    assert error_rate.dedup_open is True, "the scope follows the investigation, not the status"
    assert len(store.alerts) == 2
    assert len(store.investigations) == 1

    # A re-sent resolve (e.g. from a second Alertmanager replica) changes nothing.
    again = await intake.ingest(
        normaliser.normalise(notification("alertmanager_resolved.json"), "local-alertmanager")
    )
    assert [r.disposition for r in again] == [IntakeDispositionResult.DEDUPLICATED]
    assert again[0].alert_id == error_rate.row.id
    assert len(store.alerts) == 2
    assert len(store.investigations) == 1


async def test_refire_after_the_window_following_the_end_is_a_recurrence(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    """A key is not deduplicated forever (T158): its scope is the investigation's run plus the
    correlation window after it ended; the next firing after that is new work."""
    firing = notification("alertmanager_firing.json")
    first = await intake.ingest(normaliser.normalise(firing, "local-alertmanager"))
    clock.advance(timedelta(minutes=20))
    await intake.ingest(
        normaliser.normalise(notification("alertmanager_resolved.json"), "local-alertmanager")
    )

    # Still queued two hours later: a re-fire is the same alert (dedup while queued/running).
    clock.advance(timedelta(hours=2))
    queued = await intake.ingest(normaliser.normalise(firing, "local-alertmanager"))
    assert [r.disposition for r in queued] == [IntakeDispositionResult.DEDUPLICATED] * 2
    assert {r.alert_id for r in queued} == {r.alert_id for r in first}
    error_rate_id = next(
        r.alert_id for r in first if store.alerts[r.alert_id].row.name == "DemoHighErrorRate"
    )
    assert store.alerts[error_rate_id].status is AlertStatus.FIRING, "it fires again"

    # Ended; inside the window a re-fire still updates the row.
    assert first[0].investigation_id is not None
    store.finish(first[0].investigation_id, clock.now())
    clock.advance(timedelta(minutes=9))
    inside = await intake.ingest(normaliser.normalise(firing, "local-alertmanager"))
    assert [r.disposition for r in inside] == [IntakeDispositionResult.DEDUPLICATED] * 2

    clock.advance(timedelta(minutes=2))
    refired = await intake.ingest(normaliser.normalise(firing, "local-alertmanager"))
    assert [r.disposition for r in refired] == [IntakeDispositionResult.INVESTIGATED] * 2
    assert not {r.alert_id for r in refired} & {r.alert_id for r in first}
    assert {r.investigation_id for r in refired} != {first[0].investigation_id}
    assert len(store.investigations) == 2
    assert store.notifications == 2
    assert [a.dedup_open for a in store.alerts.values()] == [False, False, True, True]


async def test_same_fingerprint_from_another_source_is_a_different_alert(
    intake: AlertIntakeService, normaliser: AlertmanagerNormaliser, store: InMemoryIntakeStore
) -> None:
    body = notification("alertmanager_resolved.json")
    await intake.ingest(normaliser.normalise(body, "alertmanager-a"))
    second = await intake.ingest(normaliser.normalise(body, "alertmanager-b"))

    assert second[0].disposition is IntakeDispositionResult.INVESTIGATED
    assert len(store.alerts) == 2


async def test_new_alerts_of_one_notification_form_one_group(
    intake: AlertIntakeService, normaliser: AlertmanagerNormaliser, store: InMemoryIntakeStore
) -> None:
    results = await intake.ingest(
        normaliser.normalise(notification("alertmanager_firing.json"), "local-alertmanager")
    )

    (investigation,) = store.investigations.values()
    assert investigation.row.service_id == PODINFO
    assert investigation.severity_rank == 1, "the most severe member's rank"
    # min(starts_at) of the members: DemoHighLatency (the joining member) started first.
    assert investigation.first_alert_at == datetime(2026, 12, 10, 8, 57, tzinfo=UTC)
    assert investigation.row.group_opened_at == T0
    memberships = [store.alerts[r.alert_id].row.membership for r in results]
    assert memberships == [AlertMembership.PRIMARY, AlertMembership.CORRELATED]
    assert store.locks == [service_lock_key(PODINFO)]


async def test_unrouted_alert_is_recorded_not_onboarded(
    intake: AlertIntakeService, normaliser: AlertmanagerNormaliser, store: InMemoryIntakeStore
) -> None:
    body = json.loads(notification("alertmanager_resolved.json"))
    body["alerts"][0]["labels"]["service"] = "unknown"
    results = await intake.ingest(normaliser.normalise(json.dumps(body), "am"))

    assert results[0].disposition is IntakeDispositionResult.NOT_ONBOARDED
    assert results[0].investigation_id is None
    stored = store.alerts[results[0].alert_id]
    assert stored.row.intake_disposition is IntakeDisposition.NOT_ONBOARDED
    assert stored.row.service_id is None
    assert stored.row.membership is None
    assert not store.investigations
    assert store.notifications == 0


async def test_deduplicator_on_its_own(store: InMemoryIntakeStore) -> None:
    key = alert_key(AlertSourceType.ALERTMANAGER, "am", "fp")
    assert len(key) == 64
    assert key != alert_key(AlertSourceType.GRAFANA, "am", "fp")
    deduplicator = Deduplicator()
    assert await deduplicator.deduplicate(store, key, Repeat(AlertStatus.FIRING, None, T0)) is None


# --- security review M3: per-source flood guard and service allow-list -----------------------


def _firing(index: int) -> str:
    """A one-alert notification with its own fingerprint, so each opens a new group."""
    body = json.loads(notification("alertmanager_resolved.json"))
    body["status"] = "firing"
    alert = body["alerts"][0]
    alert["status"] = "firing"
    alert["fingerprint"] = f"{index:016x}"
    alert.pop("endsAt", None)
    return json.dumps(body)


async def test_new_investigations_per_source_are_capped_per_rolling_hour(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    policy = SourcePolicy(max_new_investigations_per_hour=3)
    dispositions: list[IntakeDispositionResult] = []
    for i in range(5):
        clock.advance(timedelta(minutes=11))  # past the correlation window: each opens a group
        results = await intake.ingest(normaliser.normalise(_firing(i), "am"), policy)
        dispositions.append(results[0].disposition)
    assert (
        dispositions
        == [IntakeDispositionResult.INVESTIGATED] * 3 + [IntakeDispositionResult.RATE_LIMITED] * 2
    )
    assert len(store.investigations) == 3
    limited = [
        a
        for a in store.alerts.values()
        if a.row.intake_disposition is IntakeDisposition.RATE_LIMITED
    ]
    assert len(limited) == 2
    assert all(a.row.service_id == PODINFO and a.row.investigation_id is None for a in limited)
    assert all(a.row.membership is None for a in limited)
    assert [d.action for d in store.audit] == [AuditAction.ALERT_SOURCE_RATE_LIMITED] * 2
    assert store.source_locks == ["am"] * 5

    # Another source has its own budget.
    clock.advance(timedelta(minutes=11))
    other = await intake.ingest(normaliser.normalise(_firing(10), "am-2"), policy)
    assert other[0].disposition is IntakeDispositionResult.INVESTIGATED
    assert store.alerts[other[0].alert_id].row.membership is AlertMembership.PRIMARY

    # The window rolls: an hour after the first investigations the source may open more.
    clock.advance(timedelta(minutes=61))
    later = await intake.ingest(normaliser.normalise(_firing(20), "am"), policy)
    assert later[0].disposition is IntakeDispositionResult.INVESTIGATED


async def test_members_of_an_already_opened_group_are_not_limited(
    intake: AlertIntakeService, normaliser: AlertmanagerNormaliser, store: InMemoryIntakeStore
) -> None:
    policy = SourcePolicy(max_new_investigations_per_hour=1)
    results = await intake.ingest(
        normaliser.normalise(notification("alertmanager_firing.json"), "am"), policy
    )
    assert [r.disposition for r in results] == [IntakeDispositionResult.INVESTIGATED] * 2
    assert len(store.investigations) == 1
    assert not store.audit


async def test_source_service_allow_list_limits_routing(
    intake: AlertIntakeService, normaliser: AlertmanagerNormaliser, store: InMemoryIntakeStore
) -> None:
    body = notification("alertmanager_resolved.json")
    elsewhere = SourcePolicy(max_new_investigations_per_hour=30, services=frozenset({"checkout"}))
    refused = await intake.ingest(normaliser.normalise(body, "am"), elsewhere)
    assert refused[0].disposition is IntakeDispositionResult.NOT_ONBOARDED

    allowed = SourcePolicy(max_new_investigations_per_hour=30, services=frozenset({"podinfo"}))
    accepted = await intake.ingest(normaliser.normalise(body, "am-2"), allowed)
    assert accepted[0].disposition is IntakeDispositionResult.INVESTIGATED


# --- T158/T159/T160: dedup scope, correlation windows, late members, auto-resolve -------------


def _alert(fingerprint: str, severity: str = "warning", *, resolved: bool = False) -> str:
    """A one-alert podinfo notification with its own fingerprint and severity."""
    body = json.loads(notification("alertmanager_resolved.json"))
    alert = body["alerts"][0]
    alert["fingerprint"] = fingerprint
    alert["labels"]["severity"] = severity
    alert["labels"]["alertname"] = f"Alert{fingerprint}"
    if not resolved:
        body["status"] = "firing"
        alert["status"] = "firing"
        alert.pop("endsAt", None)
    return json.dumps(body)


class _Blocked:
    def is_blocked(self, service_id: UUID | None = None) -> bool:
        del service_id
        return True


async def test_related_alerts_of_later_notifications_join_the_open_group(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    first = await intake.ingest(normaliser.normalise(_alert("a1", "warning"), "am"))
    clock.advance(timedelta(minutes=1))
    second = await intake.ingest(normaliser.normalise(_alert("a2", "critical"), "am"))
    clock.advance(timedelta(minutes=1))
    third = await intake.ingest(normaliser.normalise(_alert("a3", "info"), "am"))

    (investigation,) = store.investigations.values()
    assert {r[0].investigation_id for r in (first, second, third)} == {investigation.row.id}
    assert [store.alerts[r[0].alert_id].row.membership for r in (first, second, third)] == [
        AlertMembership.PRIMARY,
        AlertMembership.CORRELATED,
        AlertMembership.CORRELATED,
    ]
    assert investigation.severity_rank == 1, "the highest member's severity"
    assert store.notifications == 1, "joining never enqueues again"

    # The group window is anchored at group_opened_at and is per service.
    store.windows[PODINFO] = timedelta(minutes=5)
    clock.advance(timedelta(minutes=4))
    later = await intake.ingest(normaliser.normalise(_alert("a4"), "am"))
    assert later[0].investigation_id != investigation.row.id
    assert store.alerts[later[0].alert_id].row.membership is AlertMembership.PRIMARY


async def test_late_member_and_higher_severity_follow_up(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    first = await intake.ingest(normaliser.normalise(_alert("b1", "high"), "am"))
    original = first[0].investigation_id
    assert original is not None
    clock.advance(timedelta(minutes=15))  # past the group window: it ran meanwhile
    store.finish(original, clock.now())

    clock.advance(timedelta(minutes=3))
    late = await intake.ingest(normaliser.normalise(_alert("b2", "high"), "am"))
    assert late[0].investigation_id == original
    assert late[0].disposition is IntakeDispositionResult.INVESTIGATED
    stored = store.alerts[late[0].alert_id].row
    assert stored.membership is AlertMembership.LATE
    assert store.investigations[original].status is InvestigationStatus.COMPLETED
    assert store.notifications == 1, "a late member is not re-investigated"

    critical = await intake.ingest(normaliser.normalise(_alert("b3", "critical"), "am"))
    follow_up = critical[0].investigation_id
    assert follow_up is not None
    assert follow_up != original
    assert store.investigations[follow_up].row.follow_up_of == original
    assert store.alerts[critical[0].alert_id].row.membership is AlertMembership.PRIMARY
    assert store.notifications == 2

    # Past the window after the end, a related alert opens an unrelated group.
    clock.advance(timedelta(minutes=8))
    store.finish(follow_up, clock.now() - timedelta(minutes=11))
    fresh = await intake.ingest(normaliser.normalise(_alert("b4", "info"), "am"))
    assert fresh[0].investigation_id not in {original, follow_up}
    assert store.investigations[fresh[0].investigation_id or original].row.follow_up_of is None


async def test_late_alert_while_reporting_is_a_late_member(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    first = await intake.ingest(normaliser.normalise(_alert("c1"), "am"))
    original = first[0].investigation_id
    assert original is not None
    store.investigations[original].status = InvestigationStatus.REPORTING
    clock.advance(timedelta(minutes=30))
    late = await intake.ingest(normaliser.normalise(_alert("c2"), "am"))
    assert late[0].investigation_id == original
    assert store.alerts[late[0].alert_id].row.membership is AlertMembership.LATE


async def test_stopped_arrival_never_joins_an_investigated_group(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    """Phase 4: the kill-switch snapshot taken on arrival decides; a stopped alert goes to a
    `STOPPED` group, and later stopped alerts within the window join that group."""
    first = await intake.ingest(normaliser.normalise(_alert("d1"), "am"))
    clock.advance(timedelta(minutes=1))
    stopped = await intake.ingest(normaliser.normalise(_alert("d2"), "am"), arrival=_Blocked())
    assert stopped[0].disposition is IntakeDispositionResult.STOPPED
    assert stopped[0].investigation_id != first[0].investigation_id
    clock.advance(timedelta(minutes=1))
    again = await intake.ingest(normaliser.normalise(_alert("d3"), "am"), arrival=_Blocked())
    assert again[0].investigation_id == stopped[0].investigation_id
    assert store.alerts[again[0].alert_id].row.membership is AlertMembership.CORRELATED
    assert store.alerts[again[0].alert_id].row.intake_disposition is IntakeDisposition.STOPPED

    # Released: a new alert does not join the STOPPED group but the open investigated one.
    clock.advance(timedelta(minutes=1))
    released = await intake.ingest(normaliser.normalise(_alert("d4"), "am"))
    assert released[0].disposition is IntakeDispositionResult.INVESTIGATED
    assert released[0].investigation_id not in {stopped[0].investigation_id}
    assert len(store.investigations) == 3, "the released alert opens a new queued group"


async def test_capped_group_absorbs_related_alerts(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    store.max_investigations_per_hour = 0
    capped = await intake.ingest(normaliser.normalise(_alert("e1"), "am"))
    assert capped[0].disposition is IntakeDispositionResult.CAPPED
    clock.advance(timedelta(minutes=2))
    joined = await intake.ingest(normaliser.normalise(_alert("e2"), "am"))
    assert joined[0].disposition is IntakeDispositionResult.CAPPED
    assert joined[0].investigation_id == capped[0].investigation_id
    assert len(store.investigations) == 1


async def test_joining_an_existing_group_is_not_rate_limited(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    policy = SourcePolicy(max_new_investigations_per_hour=1)
    await intake.ingest(normaliser.normalise(_alert("f1"), "am"), policy)
    clock.advance(timedelta(minutes=1))
    joined = await intake.ingest(normaliser.normalise(_alert("f2"), "am"), policy)
    assert joined[0].disposition is IntakeDispositionResult.INVESTIGATED
    assert not store.audit
    clock.advance(timedelta(minutes=11))
    limited = await intake.ingest(normaliser.normalise(_alert("f3"), "am"), policy)
    assert limited[0].disposition is IntakeDispositionResult.RATE_LIMITED
    assert len(store.investigations) == 1


async def test_group_resolving_while_running_sets_auto_resolved(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    await intake.ingest(normaliser.normalise(_alert("g1"), "am"))
    await intake.ingest(normaliser.normalise(_alert("g2"), "am"))
    (investigation,) = store.investigations.values()

    # Resolved while still queued: not "during the run".
    await intake.ingest(normaliser.normalise(_alert("g1", resolved=True), "am"))
    investigation.status = InvestigationStatus.RUNNING
    clock.advance(timedelta(minutes=1))
    assert investigation.auto_resolved is False
    await intake.ingest(normaliser.normalise(_alert("g2", resolved=True), "am"))
    assert investigation.auto_resolved is True


async def test_not_onboarded_scope_closes_after_the_default_window(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    body = json.loads(_alert("h1"))
    body["alerts"][0]["labels"]["service"] = "unknown"
    unrouted = json.dumps(body)
    first = await intake.ingest(normaliser.normalise(unrouted, "am"))
    clock.advance(UNROUTED_CORRELATION_WINDOW - timedelta(seconds=1))
    again = await intake.ingest(normaliser.normalise(unrouted, "am"))
    assert again[0].alert_id == first[0].alert_id
    clock.advance(UNROUTED_CORRELATION_WINDOW + timedelta(seconds=1))
    later = await intake.ingest(normaliser.normalise(unrouted, "am"))
    assert later[0].alert_id != first[0].alert_id
    assert later[0].disposition is IntakeDispositionResult.NOT_ONBOARDED
    assert store.alerts[first[0].alert_id].notification_count == 2
    assert store.alerts[first[0].alert_id].dedup_open is False
    assert not store.investigations
