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
    MatcherOp,
)
from roottrail_investigation.correlation import (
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


@dataclass
class StoredInvestigation:
    row: NewInvestigation
    severity_rank: int
    first_alert_at: datetime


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
            investigation, investigation.severity_rank, investigation.first_alert_at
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
    assert error_rate.dedup_open is False, "a resolve closes the key's dedup scope"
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


async def test_firing_again_after_a_resolve_opens_a_new_investigation(
    intake: AlertIntakeService,
    normaliser: AlertmanagerNormaliser,
    store: InMemoryIntakeStore,
    clock: FixedClock,
) -> None:
    """A key is not deduplicated forever: once its alert resolved, the next firing is new work."""
    firing = notification("alertmanager_firing.json")
    first = await intake.ingest(normaliser.normalise(firing, "local-alertmanager"))
    clock.advance(timedelta(minutes=20))
    await intake.ingest(
        normaliser.normalise(notification("alertmanager_resolved.json"), "local-alertmanager")
    )

    clock.advance(timedelta(hours=2))
    refired = await intake.ingest(normaliser.normalise(firing, "local-alertmanager"))

    by_name = {store.alerts[r.alert_id].row.name: r for r in refired}
    error_rate = by_name["DemoHighErrorRate"]
    assert error_rate.disposition is IntakeDispositionResult.INVESTIGATED
    assert error_rate.alert_id not in {r.alert_id for r in first}
    assert error_rate.investigation_id != first[0].investigation_id
    assert len(store.investigations) == 2
    assert store.notifications == 2
    # The member that never resolved is still deduplicated against its open row.
    latency = by_name["DemoHighLatency"]
    assert latency.disposition is IntakeDispositionResult.DEDUPLICATED
    assert latency.investigation_id == first[0].investigation_id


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
    dispositions = [
        (await intake.ingest(normaliser.normalise(_firing(i), "am"), policy))[0].disposition
        for i in range(5)
    ]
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
    other = await intake.ingest(normaliser.normalise(_firing(10), "am-2"), policy)
    assert other[0].disposition is IntakeDispositionResult.INVESTIGATED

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
