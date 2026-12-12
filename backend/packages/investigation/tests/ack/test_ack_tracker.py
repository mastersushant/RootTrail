"""T134: the silence side of acknowledgement tracking (FR-036, research R20).

Matcher evaluation (Alertmanager semantics), active and expired silences, ``silenced_at =
max(silence.startsAt, alert.starts_at)``, the earliest covering silence, redaction of what is
stored (``createdBy``) and of equality matchers (so they compare like the redacted alert labels),
and a poll that never raises for a failing source. ``acknowledged_at = least(silenced_at,
human_action_at)``, its only-earlier rule and the investigation recompute are SQL in
``SqlAckTrackerStore``, covered against Postgres by the app's integration test
``tests/integration/ack/test_ack_tracker_sql.py``.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from roottrail_connectors.spi import SourceUnavailable
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import Silence, SilenceMatcher, SilenceSnapshot
from roottrail_investigation.ack.ack_tracker import (
    AckTracker,
    SilenceMatch,
    UnsilencedAlert,
    covering_silence,
    matcher_matches,
    silence_matches,
)
from roottrail_investigation.intake.normalising import intake_scope
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SOURCE = "local-alertmanager"
REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
LABELS = {"alertname": "PodinfoHighErrorRate", "namespace": "podinfo", "severity": "critical"}


def _m(name: str, value: str, *, regex: bool = False, equal: bool = True) -> SilenceMatcher:
    return SilenceMatcher(name=name, value=value, is_regex=regex, is_equal=equal)


def _silence(
    silence_id: str = "s1",
    *,
    matchers: Sequence[SilenceMatcher] = (_m("alertname", "PodinfoHighErrorRate"),),
    starts: datetime = NOW - timedelta(minutes=30),
    ends: datetime = NOW + timedelta(hours=1),
    state: str = "active",
    created_by: str = "alice",
) -> Silence:
    return Silence(
        id=silence_id,
        source_instance=SOURCE,
        matchers=tuple(matchers),
        starts_at=starts,
        ends_at=ends,
        created_by=created_by,
        state=state,
    )


def _alert(
    *,
    labels: Mapping[str, str] = LABELS,
    starts: datetime = NOW - timedelta(minutes=10),
    ends: datetime | None = None,
    investigation_id: UUID | None = None,
) -> UnsilencedAlert:
    return UnsilencedAlert(
        id=uuid4(),
        investigation_id=investigation_id,
        labels=dict(labels),
        starts_at=starts,
        ends_at=ends,
    )


# --- matcher evaluation ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("matcher", "expected"),
    [
        (_m("alertname", "PodinfoHighErrorRate"), True),
        (_m("alertname", "Other"), False),
        (_m("alertname", "Other", equal=False), True),
        (_m("alertname", "PodinfoHighErrorRate", equal=False), False),
        (_m("namespace", "pod.*", regex=True), True),
        (_m("namespace", "pod", regex=True), False),  # anchored: a full match is required
        (_m("namespace", "info", regex=True), False),
        (_m("namespace", "pod.*", regex=True, equal=False), False),
        (_m("namespace", "payments|billing", regex=True, equal=False), True),
        (_m("team", ""), True),  # a missing label has the empty value
        (_m("team", "", equal=False), False),
        (_m("team", ".*", regex=True), True),
        (_m("team", ".+", regex=True), False),
        (_m("namespace", "([unclosed", regex=True), False),  # invalid regex never matches
        (_m("namespace", "([unclosed", regex=True, equal=False), False),
    ],
)
def test_matcher_semantics(matcher: SilenceMatcher, *, expected: bool) -> None:
    assert matcher_matches(matcher, LABELS) is expected


def test_all_matchers_must_match() -> None:
    both = _silence(matchers=(_m("alertname", "PodinfoHighErrorRate"), _m("namespace", "podinfo")))
    assert silence_matches(both, LABELS)
    one_off = _silence(matchers=(_m("alertname", "PodinfoHighErrorRate"), _m("namespace", "x")))
    assert not silence_matches(one_off, LABELS)


def test_a_silence_without_matchers_matches_nothing() -> None:
    assert not silence_matches(_silence(matchers=()), LABELS)


# --- covering silence and silenced_at ---------------------------------------------------------


def test_silence_started_before_the_alert_gives_the_alert_start() -> None:
    alert = _alert(starts=NOW - timedelta(minutes=10))
    match = covering_silence(alert, [_silence(starts=NOW - timedelta(hours=1))], NOW)
    assert match == SilenceMatch(
        silenced_at=NOW - timedelta(minutes=10), silence_ref=f"{SOURCE}:s1", created_by="alice"
    )


def test_silence_started_after_the_alert_gives_the_silence_start() -> None:
    alert = _alert(starts=NOW - timedelta(minutes=10))
    match = covering_silence(alert, [_silence(starts=NOW - timedelta(minutes=4))], NOW)
    assert match is not None
    assert match.silenced_at == NOW - timedelta(minutes=4)


def test_expired_silence_that_overlapped_the_alert_counts() -> None:
    alert = _alert(starts=NOW - timedelta(minutes=50))
    expired = _silence(
        state="expired", starts=NOW - timedelta(minutes=40), ends=NOW - timedelta(minutes=20)
    )
    match = covering_silence(alert, [expired], NOW)
    assert match is not None
    assert match.silenced_at == NOW - timedelta(minutes=40)


def test_expired_before_the_alert_started_does_not_count() -> None:
    alert = _alert(starts=NOW - timedelta(minutes=10))
    old = _silence(state="expired", starts=NOW - timedelta(hours=3), ends=NOW - timedelta(hours=2))
    assert covering_silence(alert, [old], NOW) is None


def test_silence_starting_after_the_alert_resolved_does_not_count() -> None:
    alert = _alert(starts=NOW - timedelta(hours=1), ends=NOW - timedelta(minutes=30))
    later = _silence(starts=NOW - timedelta(minutes=20))
    assert covering_silence(alert, [later], NOW) is None


def test_pending_or_future_silence_does_not_count() -> None:
    alert = _alert()
    pending = _silence(state="pending", starts=NOW + timedelta(minutes=5))
    assert covering_silence(alert, [pending], NOW) is None
    future_active = _silence(starts=NOW + timedelta(minutes=5))
    assert covering_silence(alert, [future_active], NOW) is None


def test_non_matching_silence_does_not_count() -> None:
    other = _silence(matchers=(_m("alertname", "SomethingElse"),))
    assert covering_silence(_alert(), [other], NOW) is None


def test_earliest_covering_silence_wins() -> None:
    alert = _alert(starts=NOW - timedelta(hours=2))
    late = _silence("late", starts=NOW - timedelta(minutes=5), created_by="carol")
    early = _silence("early", starts=NOW - timedelta(minutes=50), created_by="bob")
    match = covering_silence(alert, [late, early], NOW)
    assert match is not None
    assert match.silence_ref == f"{SOURCE}:early"
    assert match.created_by == "bob"


# --- the poll -------------------------------------------------------------------------------------


@dataclass
class FakeSilenceSource:
    snapshots: dict[str, SilenceSnapshot] = field(default_factory=dict[str, SilenceSnapshot])
    failing: set[str] = field(default_factory=set[str])
    calls: list[str] = field(default_factory=list[str])

    async def silences(self, source_instance: str) -> SilenceSnapshot:
        self.calls.append(source_instance)
        if source_instance in self.failing:
            raise SourceUnavailable("alertsource: source unreachable")
        return self.snapshots.get(source_instance, SilenceSnapshot())


@dataclass
class Recorded:
    alert_id: UUID
    silenced_at: datetime
    silence_ref: str
    created_by: str


@dataclass
class FakeStore:
    alerts: dict[str, list[UnsilencedAlert]] = field(
        default_factory=dict[str, list[UnsilencedAlert]]
    )
    recorded: list[Recorded] = field(default_factory=list[Recorded])
    since_seen: list[datetime] = field(default_factory=list[datetime])

    async def unsilenced_alerts(
        self, source_instance: str, since: datetime, limit: int
    ) -> Sequence[UnsilencedAlert]:
        self.since_seen.append(since)
        return self.alerts.get(source_instance, [])[:limit]

    async def record_silence(
        self, alert_id: UUID, *, silenced_at: datetime, silence_ref: str, created_by: str
    ) -> bool:
        self.recorded.append(Recorded(alert_id, silenced_at, silence_ref, created_by))
        return True


def _tracker(
    source: FakeSilenceSource, store: FakeStore, sources: Sequence[str] = (SOURCE,)
) -> AckTracker:
    return AckTracker(source, store, REDACTOR, FixedClock(NOW), sources)


async def test_poll_records_covered_alerts_of_the_last_24_hours() -> None:
    covered = _alert(starts=NOW - timedelta(minutes=10))
    uncovered = _alert(labels={"alertname": "Other"})
    store = FakeStore(alerts={SOURCE: [covered, uncovered]})
    source = FakeSilenceSource({SOURCE: SilenceSnapshot(silences=(_silence(),))})
    assert await _tracker(source, store).run_once() == 1
    assert store.since_seen == [NOW - timedelta(hours=24)]
    assert [r.alert_id for r in store.recorded] == [covered.id]
    assert store.recorded[0].silenced_at == NOW - timedelta(minutes=10)
    assert store.recorded[0].silence_ref == f"{SOURCE}:s1"


async def test_no_unsilenced_alerts_means_no_read() -> None:
    source = FakeSilenceSource({SOURCE: SilenceSnapshot(silences=(_silence(),))})
    assert await _tracker(source, FakeStore()).run_once() == 0
    assert source.calls == []


async def test_created_by_is_redacted_before_it_is_stored() -> None:
    email = "bob.oncall@example.test"
    store = FakeStore(alerts={SOURCE: [_alert()]})
    source = FakeSilenceSource({SOURCE: SilenceSnapshot(silences=(_silence(created_by=email),))})
    await _tracker(source, store).run_once()
    stored = store.recorded[0].created_by
    assert email not in stored
    assert stored == REDACTOR.redact_text(email, intake_scope(SOURCE)).value


async def test_equality_matchers_compare_against_redacted_labels() -> None:
    """Alert labels are stored redacted (intake); a matcher on a sensitive value must match the
    pseudonymised label, so equality matchers are redacted the same way before matching."""
    raw = {"alertname": "LoginFailures", "user": "eve@example.test"}
    stored = REDACTOR.redact_json(dict(raw), intake_scope(SOURCE)).value
    assert isinstance(stored, dict)
    labels = {k: str(v) for k, v in stored.items()}
    assert labels["user"] != raw["user"]
    store = FakeStore(alerts={SOURCE: [_alert(labels=labels)]})
    silence = _silence(matchers=(_m("alertname", "LoginFailures"), _m("user", raw["user"])))
    source = FakeSilenceSource({SOURCE: SilenceSnapshot(silences=(silence,))})
    assert await _tracker(source, store).run_once() == 1


async def test_a_failing_source_is_skipped_and_the_others_still_polled() -> None:
    other = "grafana"
    store = FakeStore(alerts={SOURCE: [_alert()], other: [_alert()]})
    source = FakeSilenceSource(
        {
            other: SilenceSnapshot(
                silences=(_silence().model_copy(update={"source_instance": other}),)
            )
        },
        failing={SOURCE},
    )
    assert await _tracker(source, store, (SOURCE, other)).run_once() == 1
    assert source.calls == [SOURCE, other]
    assert store.recorded[0].silence_ref == f"{other}:s1"


async def test_tick_never_raises() -> None:
    class BrokenStore(FakeStore):
        async def unsilenced_alerts(
            self, source_instance: str, since: datetime, limit: int
        ) -> Sequence[UnsilencedAlert]:
            raise RuntimeError("database down")

    tracker = _tracker(FakeSilenceSource(), BrokenStore())
    await tracker.tick()  # logged, not raised: an exception would stop the worker's scheduler
