"""T160: the worker's RCA amendments for late members and auto-resolve (R4).

`RcaAmender` sends what the store wrote: the posted RCA is updated to the new `RcaReport.version`
(`RcaPublisher.amend`) and one thread reply names the late alerts and/or the auto-resolved note
(`RcaPublisher.reply`); a re-sent version gets no second reply. `amend_report` copies the latest
version and appends. The SQL store runs against Postgres in the app's correlation tests.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AlertStatus, Severity
from roottrail_investigation.correlation import Amendment, LateAlert, RcaAmender, amend_report

T0: Final = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
INV: Final = UUID("00000000-0000-7000-8000-0000000000aa")
LATE: Final = LateAlert(
    UUID("00000000-0000-7000-8000-0000000000bb"),
    "DiskPressure @channel",
    Severity.WARNING,
    AlertStatus.FIRING,
    T0 - timedelta(minutes=2),
)


class FakeStore:
    def __init__(self, amendments: dict[UUID, Amendment | None]) -> None:
        self.amendments = amendments
        self.calls: list[tuple[datetime, datetime, int]] = []

    async def pending(
        self, completed_since: datetime, settled_before: datetime, limit: int
    ) -> Sequence[UUID]:
        self.calls.append((completed_since, settled_before, limit))
        return list(self.amendments)

    async def write_amendment(
        self, investigation_id: UUID, now: datetime, settled_before: datetime
    ) -> Amendment | None:
        del now, settled_before
        return self.amendments.pop(investigation_id)


class FakePublisher:
    def __init__(self) -> None:
        self.amended: list[tuple[UUID, int]] = []
        self.replies: list[tuple[UUID, str]] = []

    async def publish(self, investigation_id: UUID, rca_version: int) -> None:
        raise AssertionError("amendments never publish a new post")

    async def amend(self, investigation_id: UUID, rca_version: int) -> None:
        self.amended.append((investigation_id, rca_version))

    async def reply(self, investigation_id: UUID, message: str) -> None:
        self.replies.append((investigation_id, message))


async def test_amendment_updates_the_post_and_replies_once() -> None:
    other = UUID(int=7)
    store = FakeStore(
        {
            INV: Amendment(INV, 2, (LATE,), auto_resolved=True),
            other: Amendment(other, 3),  # a written version whose update was not sent
            UUID(int=8): None,  # locked by another replica
        }
    )
    publisher = FakePublisher()
    sent = await RcaAmender(store, publisher, FixedClock(T0)).run_once()

    assert sent == 2
    assert publisher.amended == [(INV, 2), (other, 3)]
    ((target, message),) = publisher.replies
    assert target == INV
    assert "RCA version 2" in message
    assert "1 late alert" in message
    assert "DiskPressure" in message
    assert "@channel" not in message, "mentions are defused"
    assert "resolved while the investigation ran" in message
    assert store.calls == [(T0 - timedelta(days=1), T0 - timedelta(minutes=1), 20)]


def test_amend_report_appends_to_the_latest_version() -> None:
    latest = {
        "version": 2,
        "outcome": "RCA",
        "alerts": [{"id": "x", "name": "First"}],
        "lateAlertIds": ["x"],
        "hypotheses": [{"id": "h1", "rank": 1}],
        "autoResolved": False,
    }
    report, markdown = amend_report(latest, "### RCA\n", Amendment(INV, 3, (LATE,)), T0)

    assert report["version"] == 3
    assert [a["name"] for a in report["alerts"]] == ["First", "DiskPressure @\u200bchannel"]
    assert report["alerts"][1]["membership"] == "LATE"
    assert report["lateAlertIds"] == ["x", str(LATE.id)]
    assert report["hypotheses"] == latest["hypotheses"], "the RCA content is kept"
    assert report["autoResolved"] is False
    assert report["amendments"] == [
        {"version": 3, "at": T0.isoformat(), "lateAlertIds": [str(LATE.id)], "autoResolved": False}
    ]
    assert markdown.startswith("### RCA\n\n**Update (version 3)**\n- Late alert: DiskPressure")
    assert latest["version"] == 2, "the input is not changed"


def test_reply_without_news_is_none() -> None:
    assert Amendment(INV, 2).reply() is None
    two = Amendment(INV, 2, (LATE, LATE))
    assert "2 late alerts" in (two.reply() or "")
