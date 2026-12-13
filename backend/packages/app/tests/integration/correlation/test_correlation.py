"""T154: deduplication and correlation against Postgres (FR-004, SC-009, R4, US5).

The intake transaction (`AlertIntakeService` over `sql_intake_unit_of_work`, as `roottrail_app`)
with a driven clock:

- the same alert 5x is one row with `notification_count = 5`; a re-fire inside the correlation
  window after its investigation ended updates that row, after the window it is a new row and a
  new investigation (a recurrence); an alert without an investigation (`NOT_ONBOARDED`) leaves the
  dedup scope once `last_seen_at` is older than the default window;
- 3 related alerts within 2 minutes form one group (`PRIMARY` + 2 `CORRELATED`) whose
  `severity_rank` is the highest member's;
- concurrent deliveries create no duplicate groups and no duplicate rows (per-service lock);
- an alert arriving after completion inside the window is a `LATE` member, and the worker's
  `RcaAmender` writes RCA version 2 and sends one thread reply through `DeliveryService.reply`;
- a higher-severity late alert opens a new investigation with `follow_up_of`;
- a group that resolves while its investigation runs sets `auto_resolved`, and the amender notes it.

Every seeded or opened investigation is parked at the end (shared session database).
"""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.persistence.delivery_store import SqlDeliveryAttemptStore, SqlRcaMessageSource
from roottrail_app.persistence.repositories import SqlInvestigationRepository
from roottrail_app.testing.grading import park
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_delivery.delivery_service import DeliveryService
from roottrail_delivery.spi import ChannelRef, DeliveryReceipt, RcaMessage, UserRef
from roottrail_delivery.testing.fakes import StaticServiceCatalog
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    AlertSourceType,
    AlertStatus,
    BudgetLimits,
    ServiceSnapshot,
    Severity,
)
from roottrail_investigation.correlation import RcaAmender, SqlAmendmentStore
from roottrail_investigation.intake import (
    AlertIntakeService,
    IntakeDispositionResult,
    IntakeResult,
    NormalisedAlert,
    sql_intake_unit_of_work,
)

pytestmark = pytest.mark.integration

CHANNEL: Final = "correlationchannel00000000"
WINDOW: Final = timedelta(seconds=600)


class RecordingChat:
    platform = "mattermost"

    def __init__(self) -> None:
        self.updates: list[RcaMessage] = []
        self.replies: list[tuple[str, str]] = []

    async def post(self, channel: ChannelRef, message: RcaMessage) -> DeliveryReceipt:
        raise AssertionError("an amendment updates the posted RCA, it never posts a new one")

    async def update(self, original: DeliveryReceipt, message: RcaMessage) -> DeliveryReceipt:
        self.updates.append(message)
        return original

    async def reply(self, root: DeliveryReceipt, markdown: str) -> DeliveryReceipt:
        self.replies.append((root.post_id, markdown))
        return DeliveryReceipt(platform="mattermost", channel=root.channel, post_id="reply1")

    async def send_direct(self, user: UserRef, markdown: str) -> None:
        raise AssertionError("no direct messages expected")


@dataclass
class Harness:
    postgres: RoottrailPostgres
    engine: AsyncEngine
    clock: FixedClock
    intake: AlertIntakeService
    source: str = field(default_factory=lambda: f"am-{uuid.uuid4().hex[:10]}")
    services: dict[str, ServiceSnapshot] = field(default_factory=dict[str, ServiceSnapshot])

    def sql(self, statement: str, *params: object) -> list[dict[str, Any]]:
        with (
            self.postgres.connect() as conn,
            conn.cursor(row_factory=psycopg.rows.dict_row) as cur,
        ):
            cur.execute(statement, params)  # pyright: ignore[reportArgumentType]
            return list(cur.fetchall()) if cur.description else []

    def service(self, window_s: int = 600) -> str:
        """An onboarded service routed by `service=<key>`; returns its key."""
        service_id = uuid.uuid4()
        key = f"corr-{service_id.hex[:10]}"
        matchers = [{"label": "service", "op": "=", "value": key}]
        with self.postgres.connect(DbRole.APP) as conn:
            conn.execute(
                "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
                "budget_max_tokens, budget_max_tool_calls, correlation_window_s, enabled, "
                "owning_groups) "
                "VALUES (%s, %s, 'Correlation', %s, 30000, 10, %s, true, '{team-a}')",
                (service_id, key, CHANNEL, window_s),
            )
            conn.execute(
                "INSERT INTO roottrail.alert_routing_rule (id, service_id, priority, matchers) "
                "VALUES (%s, %s, 1, %s)",
                (uuid.uuid4(), service_id, json.dumps(matchers)),
            )
        self.services[key] = ServiceSnapshot(
            id=service_id,
            key=key,
            display_name="Correlation",
            shadow_channel_ref=CHANNEL,
            budget=BudgetLimits(
                wall_clock_s=600, max_tokens=30000, max_tool_calls=10, max_rounds=2
            ),
            correlation_window_s=window_s,
            enabled=True,
        )
        return key

    def alert(
        self,
        service: str,
        fingerprint: str,
        *,
        name: str = "HighErrorRate",
        severity: Severity = Severity.WARNING,
        status: AlertStatus = AlertStatus.FIRING,
    ) -> NormalisedAlert:
        now = self.clock.now()
        labels = {"alertname": name, "service": service, "severity": severity.value.lower()}
        return NormalisedAlert(
            source_type=AlertSourceType.ALERTMANAGER,
            source_instance=self.source,
            source_fingerprint=fingerprint,
            fingerprint_computed=False,
            name=name,
            status=status,
            severity=severity,
            starts_at=now - timedelta(minutes=1),
            ends_at=now if status is AlertStatus.RESOLVED else None,
            labels=labels,
            annotations={},
            source_url=None,
            match_labels=labels,
        )

    async def ingest(self, *alerts: NormalisedAlert) -> list[IntakeResult]:
        return await self.intake.ingest(list(alerts))

    def alerts(self) -> list[dict[str, Any]]:
        return self.sql(
            "SELECT id, alert_key, name, status, notification_count, dedup_open, membership, "
            "intake_disposition, investigation_id, last_seen_at FROM roottrail.alert "
            "WHERE source_instance = %s ORDER BY first_received_at, id",
            self.source,
        )

    def investigations(self, service: str) -> list[dict[str, Any]]:
        return self.sql(
            "SELECT id, status, severity_rank, follow_up_of, auto_resolved, group_opened_at "
            "FROM roottrail.investigation WHERE service_id = %s ORDER BY group_opened_at, id",
            self.services[service].id,
        )

    def complete(self, investigation_id: uuid.UUID, *, delivered: bool = True) -> None:
        """End the investigation now (clock) with RCA version 1, delivered as post `root1`."""
        report: dict[str, Any] = {
            "version": 1,
            "service": "svc",
            "outcome": "RCA",
            "alerts": [],
            "hypotheses": [],
            "autoResolved": False,
        }
        self.sql(
            "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA', "
            "lease_owner = NULL, lease_expires_at = NULL, started_at = %s, completed_at = %s "
            "WHERE id = %s",
            self.clock.now() - timedelta(minutes=1),
            self.clock.now(),
            investigation_id,
        )
        self.sql(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, "
            "rendered_markdown, rendered_json, created_at) VALUES (%s, 1, 'RCA', %s, %s, %s)",
            investigation_id,
            "### RootTrail: Root cause analysis\n",
            json.dumps(report),
            self.clock.now(),
        )
        if delivered:
            self.sql(
                "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
                "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, "
                "external_post_id, delivered_at, created_at) VALUES (%s, %s, 1, 'MATTERMOST', "
                "%s, 'SHADOW', 1, 'DELIVERED', 'root1', %s, %s)",
                uuid.uuid4(),
                investigation_id,
                CHANNEL,
                self.clock.now(),
                self.clock.now(),
            )

    def amender(self, chat: RecordingChat) -> RcaAmender:
        delivery = DeliveryService(
            chat,
            SqlDeliveryAttemptStore(self.engine),
            SqlRcaMessageSource(self.engine, "https://roottrail.test/i/{investigation_id}"),
            SqlInvestigationRepository(self.engine),
            StaticServiceCatalog(self.services.values()),
            self.clock,
        )
        return RcaAmender(SqlAmendmentStore(self.engine), delivery, self.clock)

    def park_all(self) -> None:
        ids = [
            row["id"]
            for key in self.services
            for row in self.investigations(key)
            if row["status"] in {"QUEUED", "RUNNING", "REPORTING"}
        ]
        if ids:
            park(self.postgres, *ids)


@pytest.fixture
async def harness(postgres: RoottrailPostgres, app_engine: AsyncEngine) -> AsyncIterator[Harness]:
    clock = FixedClock(datetime.now(UTC).replace(microsecond=0))
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    intake = AlertIntakeService(sql_intake_unit_of_work(sessions), clock)
    h = Harness(postgres, app_engine, clock, intake)
    try:
        yield h
    finally:
        h.park_all()


async def test_same_alert_five_times_then_recurrence_after_the_window(harness: Harness) -> None:
    h = harness
    svc = h.service()
    results: list[list[IntakeResult]] = []
    for _ in range(5):
        h.clock.advance(timedelta(seconds=20))
        results.append(await h.ingest(h.alert(svc, "aa01")))
    first = results[0][0]
    assert first.disposition is IntakeDispositionResult.INVESTIGATED
    assert [r[0].disposition for r in results[1:]] == [IntakeDispositionResult.DEDUPLICATED] * 4
    assert {r[0].alert_id for r in results} == {first.alert_id}
    (row,) = h.alerts()
    assert row["notification_count"] == 5
    assert len(h.investigations(svc)) == 1
    assert first.investigation_id is not None

    # The investigation ends; a re-fire inside the window updates the same row.
    h.complete(first.investigation_id)
    h.clock.advance(timedelta(minutes=5))
    inside = await h.ingest(h.alert(svc, "aa01"))
    assert inside[0].disposition is IntakeDispositionResult.DEDUPLICATED
    assert inside[0].alert_id == first.alert_id
    (row,) = h.alerts()
    assert row["notification_count"] == 6

    # More than the window after the end: a recurrence (new row, new investigation).
    h.clock.advance(timedelta(minutes=6))
    recurrence = await h.ingest(h.alert(svc, "aa01"))
    assert recurrence[0].disposition is IntakeDispositionResult.INVESTIGATED
    assert recurrence[0].alert_id != first.alert_id
    assert recurrence[0].investigation_id not in {None, first.investigation_id}
    old, new = h.alerts()
    assert (old["dedup_open"], new["dedup_open"]) == (False, True)
    assert old["alert_key"] == new["alert_key"]
    assert new["notification_count"] == 1
    assert len(h.investigations(svc)) == 2


async def test_not_onboarded_alert_leaves_the_dedup_scope_after_the_default_window(
    harness: Harness,
) -> None:
    h = harness
    first = await h.ingest(h.alert("not-onboarded", "bb01"))
    assert first[0].disposition is IntakeDispositionResult.NOT_ONBOARDED
    h.clock.advance(timedelta(minutes=9))
    again = await h.ingest(h.alert("not-onboarded", "bb01"))
    assert again[0].alert_id == first[0].alert_id  # last_seen_at moves on
    h.clock.advance(timedelta(minutes=9))
    still = await h.ingest(h.alert("not-onboarded", "bb01"))
    assert still[0].alert_id == first[0].alert_id

    h.clock.advance(WINDOW + timedelta(seconds=1))
    later = await h.ingest(h.alert("not-onboarded", "bb01"))
    assert later[0].disposition is IntakeDispositionResult.NOT_ONBOARDED
    assert later[0].alert_id != first[0].alert_id
    old, new = h.alerts()
    assert old["notification_count"] == 3
    assert (old["dedup_open"], new["dedup_open"]) == (False, True)


async def test_three_related_alerts_form_one_group(harness: Harness) -> None:
    h = harness
    svc = h.service()
    primary = await h.ingest(h.alert(svc, "cc01", name="HighLatency", severity=Severity.WARNING))
    h.clock.advance(timedelta(seconds=40))
    second = await h.ingest(h.alert(svc, "cc02", name="ErrorRate", severity=Severity.CRITICAL))
    h.clock.advance(timedelta(seconds=40))
    third = await h.ingest(h.alert(svc, "cc03", name="PodRestarts", severity=Severity.INFO))

    (investigation,) = h.investigations(svc)
    assert {r[0].investigation_id for r in (primary, second, third)} == {investigation["id"]}
    assert [a["membership"] for a in h.alerts()] == ["PRIMARY", "CORRELATED", "CORRELATED"]
    assert investigation["severity_rank"] == Severity.CRITICAL.rank, "from the highest member"
    assert investigation["status"] == "QUEUED"

    # Outside the group window (anchored at group_opened_at) a related alert opens a new group.
    h.clock.advance(WINDOW)
    later = await h.ingest(h.alert(svc, "cc04", name="ErrorRate"))
    assert later[0].investigation_id != investigation["id"]
    assert len(h.investigations(svc)) == 2


async def test_concurrent_deliveries_create_no_duplicate_groups(harness: Harness) -> None:
    h = harness
    svc = h.service()
    related = [h.alert(svc, f"dd{i:02x}", name=f"Alert{i}") for i in range(8)]
    same = [h.alert(svc, "ddff", name="Repeated") for _ in range(6)]

    outcomes = await asyncio.gather(*(h.ingest(a) for a in [*related, *same]))

    (investigation,) = h.investigations(svc)
    assert {o[0].investigation_id for o in outcomes} == {investigation["id"]}
    rows = h.alerts()
    assert len(rows) == 9, "one row per alert key"
    assert sorted(a["membership"] for a in rows).count("PRIMARY") == 1
    (repeated,) = [a for a in rows if a["name"] == "Repeated"]
    assert repeated["notification_count"] == 6


async def test_late_alert_after_completion_gets_a_thread_reply(harness: Harness) -> None:
    h = harness
    svc = h.service()
    first = await h.ingest(h.alert(svc, "ee01", severity=Severity.HIGH))
    investigation_id = first[0].investigation_id
    assert investigation_id is not None
    h.complete(investigation_id)

    h.clock.advance(timedelta(minutes=3))
    late = await h.ingest(h.alert(svc, "ee02", name="DiskPressure", severity=Severity.WARNING))
    assert late[0].disposition is IntakeDispositionResult.INVESTIGATED
    assert late[0].investigation_id == investigation_id, "attached without re-running"
    assert [a["membership"] for a in h.alerts()] == ["PRIMARY", "LATE"]
    (investigation,) = h.investigations(svc)
    assert investigation["status"] == "COMPLETED"

    chat = RecordingChat()
    amender = h.amender(chat)
    await amender.tick()

    versions = h.sql(
        "SELECT version, rendered_json, rendered_markdown FROM roottrail.rca_report "
        "WHERE investigation_id = %s ORDER BY version",
        investigation_id,
    )
    assert [v["version"] for v in versions] == [1, 2]
    amended = versions[1]["rendered_json"]
    assert amended["version"] == 2
    assert amended["lateAlertIds"] == [str(late[0].alert_id)]
    assert [a["name"] for a in amended["alerts"]] == ["DiskPressure"]
    assert "DiskPressure" in versions[1]["rendered_markdown"]
    assert len(chat.updates) == 1, "the posted RCA is updated to version 2"
    (reply,) = chat.replies
    assert reply[0] == "root1"
    assert "DiskPressure" in reply[1]
    attempts = h.sql(
        "SELECT rca_version, status FROM roottrail.delivery_attempt WHERE investigation_id = %s "
        "ORDER BY rca_version",
        investigation_id,
    )
    assert [(a["rca_version"], a["status"]) for a in attempts] == [
        (1, "DELIVERED"),
        (2, "DELIVERED"),
    ]

    # Nothing new: the next tick neither amends nor replies again.
    await amender.tick()
    assert len(chat.replies) == 1
    assert len(chat.updates) == 1


async def test_late_alert_waits_until_the_rca_is_delivered(harness: Harness) -> None:
    h = harness
    svc = h.service()
    first = await h.ingest(h.alert(svc, "ff01"))
    investigation_id = first[0].investigation_id
    assert investigation_id is not None
    h.complete(investigation_id, delivered=False)
    h.clock.advance(timedelta(minutes=1))
    await h.ingest(h.alert(svc, "ff02", name="Late"))

    chat = RecordingChat()
    await h.amender(chat).tick()
    assert chat.replies == []
    versions = h.sql(
        "SELECT version FROM roottrail.rca_report WHERE investigation_id = %s", investigation_id
    )
    assert [v["version"] for v in versions] == [1]


async def test_higher_severity_late_alert_opens_a_follow_up(harness: Harness) -> None:
    h = harness
    svc = h.service()
    first = await h.ingest(h.alert(svc, "gg01", severity=Severity.WARNING))
    original = first[0].investigation_id
    assert original is not None
    h.complete(original)

    h.clock.advance(timedelta(minutes=2))
    critical = await h.ingest(h.alert(svc, "gg02", name="Outage", severity=Severity.CRITICAL))

    follow_up = critical[0].investigation_id
    assert critical[0].disposition is IntakeDispositionResult.INVESTIGATED
    assert follow_up not in {None, original}
    rows = {r["id"]: r for r in h.investigations(svc)}
    assert rows[follow_up]["follow_up_of"] == original
    assert rows[follow_up]["status"] == "QUEUED"
    assert rows[follow_up]["severity_rank"] == Severity.CRITICAL.rank
    assert [a["membership"] for a in h.alerts()] == ["PRIMARY", "PRIMARY"]

    # Further related alerts join the follow-up, which is now the open group.
    h.clock.advance(timedelta(seconds=30))
    joined = await h.ingest(h.alert(svc, "gg03", name="Other", severity=Severity.INFO))
    assert joined[0].investigation_id == follow_up
    assert h.alerts()[-1]["membership"] == "CORRELATED"


async def test_group_resolving_while_running_is_auto_resolved(harness: Harness) -> None:
    h = harness
    svc = h.service()
    opened = await h.ingest(h.alert(svc, "hh01"), h.alert(svc, "hh02", name="Second"))
    investigation_id = opened[0].investigation_id
    assert investigation_id is not None
    h.sql(
        "UPDATE roottrail.investigation SET status = 'RUNNING', started_at = %s, "
        "lease_owner = 'correlation-test', lease_expires_at = now() + interval '5 minutes' "
        "WHERE id = %s",
        h.clock.now(),
        investigation_id,
    )
    h.clock.advance(timedelta(minutes=1))
    await h.ingest(h.alert(svc, "hh01", status=AlertStatus.RESOLVED))
    assert h.investigations(svc)[0]["auto_resolved"] is False, "one member still fires"
    resolved = await h.ingest(h.alert(svc, "hh02", name="Second", status=AlertStatus.RESOLVED))
    assert resolved[0].disposition is IntakeDispositionResult.DEDUPLICATED
    assert h.investigations(svc)[0]["auto_resolved"] is True
    assert {a["status"] for a in h.alerts()} == {"RESOLVED"}

    # The RCA was rendered before the note (resolved during REPORTING): once it is delivered,
    # the amender adds the note as version 2 and replies in the thread.
    h.complete(investigation_id)
    chat = RecordingChat()
    await h.amender(chat).tick()
    (reply,) = chat.replies
    assert "resolved" in reply[1].lower()
    (amended,) = h.sql(
        "SELECT rendered_json FROM roottrail.rca_report WHERE investigation_id = %s "
        "AND version = 2",
        investigation_id,
    )
    assert amended["rendered_json"]["autoResolved"] is True
