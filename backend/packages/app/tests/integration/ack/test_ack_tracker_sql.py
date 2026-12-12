"""T134/T143 against Postgres: ``SqlAckTrackerStore`` and the wired silences poll (FR-036, R20).

``Alert.silenced_at``/``silence_ref`` are set once; ``Alert.acknowledged_at = least(silenced_at,
investigation.human_action_at)`` and only moves earlier; the investigation takes the earliest
member acknowledgement (Phase 4 ``recompute_investigation_acknowledgement``) and its ``resolver``
is never a silence ``createdBy``. End to end, ``build_ack_tracker`` reads a respx-stubbed
Alertmanager through the read-only guard and audits the read as ``EXTERNAL_CALL``.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg.rows
import pytest
import respx
from psycopg.types.json import Jsonb
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config import Settings
from roottrail_app.config.ack_settings import AckTrackingSettings
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_app.wiring.silence_wiring import build_ack_tracker
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import HumanActionSource
from roottrail_investigation.ack import AcknowledgementService
from roottrail_investigation.ack.ack_tracker import SqlAckTrackerStore
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
AM_URL = "http://alertmanager.ack.test:9093"


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


def seed(
    postgres: RoottrailPostgres,
    *,
    source: str,
    alerts: int = 2,
    received_ago: timedelta = timedelta(minutes=20),
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A service, one COMPLETED investigation and its FIRING alerts of ``source``."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    received = now - received_ago
    alert_ids = [uuid.uuid4() for _ in range(alerts)]
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls, owning_groups, enabled) "
            "VALUES (%s, %s, 'Ack tracker', 'shadowchannel0000000000000', 40000, 10, %s, true)",
            (service_id, f"ackt-{uuid.uuid4().hex[:10]}", ["team-a"]),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, severity_rank, "
            "group_opened_at, first_alert_at, queued_at, started_at, completed_at) "
            "VALUES (%s, %s, 'COMPLETED', 'RCA', 1, %s, %s, %s, %s, %s)",
            (investigation_id, service_id, received, received, received, received, now),
        )
        for index, alert_id in enumerate(alert_ids):
            conn.execute(
                "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
                "investigation_id, service_id, name, severity, severity_rank, labels, status, "
                "starts_at, first_received_at, last_seen_at, membership, intake_disposition) "
                "VALUES (%s, %s, 'ALERTMANAGER', %s, %s, %s, 'PodinfoHighErrorRate', 'CRITICAL', "
                "1, %s, 'FIRING', %s, %s, %s, %s, 'INVESTIGATED')",
                (
                    alert_id,
                    uuid.uuid4().hex * 2,
                    source,
                    investigation_id,
                    service_id,
                    Jsonb({"alertname": "PodinfoHighErrorRate", "pod": f"podinfo-{index}"}),
                    received,
                    received,
                    received,
                    "PRIMARY" if index == 0 else "CORRELATED",
                ),
            )
    return investigation_id, alert_ids


def alert(postgres: RoottrailPostgres, alert_id: uuid.UUID) -> dict[str, Any]:
    return rows(
        postgres,
        "SELECT silenced_at, silence_ref, acknowledged_at, ack_source, acknowledged_by "
        "FROM roottrail.alert WHERE id = %s",
        alert_id,
    )[0]


def investigation(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> dict[str, Any]:
    return rows(
        postgres,
        "SELECT acknowledged_at, ack_source, acknowledged_by, resolver, human_action_at "
        "FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )[0]


def _source() -> str:
    return f"am-{uuid.uuid4().hex[:8]}"


async def test_unsilenced_alerts_of_the_window_only(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    source = _source()
    _, recent = seed(postgres, source=source)
    seed(postgres, source=source, alerts=1, received_ago=timedelta(hours=30))
    store = SqlAckTrackerStore(app_engine)
    found = await store.unsilenced_alerts(source, datetime.now(UTC) - timedelta(hours=24), 100)
    assert {a.id for a in found} == set(recent)
    assert found[0].labels["alertname"] == "PodinfoHighErrorRate"
    await store.record_silence(
        recent[0], silenced_at=datetime.now(UTC), silence_ref=f"{source}:s1", created_by="x"
    )
    found = await store.unsilenced_alerts(source, datetime.now(UTC) - timedelta(hours=24), 100)
    assert [a.id for a in found] == [recent[1]]


async def test_silence_sets_alert_and_investigation_ack_without_resolver(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    source = _source()
    investigation_id, (first, second) = seed(postgres, source=source)
    store = SqlAckTrackerStore(app_engine)
    at = datetime.now(UTC) - timedelta(minutes=10)

    assert await store.record_silence(
        first, silenced_at=at, silence_ref=f"{source}:s1", created_by="alice"
    )

    assert alert(postgres, first) == {
        "silenced_at": at,
        "silence_ref": f"{source}:s1",
        "acknowledged_at": at,
        "ack_source": "ALERTMANAGER_SILENCE",
        "acknowledged_by": "alice",
    }
    assert alert(postgres, second)["acknowledged_at"] is None
    inv = investigation(postgres, investigation_id)
    assert (inv["acknowledged_at"], inv["ack_source"], inv["acknowledged_by"]) == (
        at,
        "ALERTMANAGER_SILENCE",
        "alice",
    )
    assert inv["resolver"] is None  # never from a free-text silence createdBy

    # Set once: a second silence for the same alert changes nothing.
    assert not await store.record_silence(
        first, silenced_at=at - timedelta(minutes=5), silence_ref=f"{source}:s2", created_by="bob"
    )
    assert alert(postgres, first)["silence_ref"] == f"{source}:s1"

    # An earlier silence on another member alert moves the investigation earlier.
    earlier = at - timedelta(minutes=5)
    await store.record_silence(
        second, silenced_at=earlier, silence_ref=f"{source}:s3", created_by="carol"
    )
    inv = investigation(postgres, investigation_id)
    assert (inv["acknowledged_at"], inv["acknowledged_by"]) == (earlier, "carol")


async def test_an_earlier_human_action_stays_and_the_resolver_is_kept(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    source = _source()
    investigation_id, (first, _) = seed(postgres, source=source)
    human_at = datetime.now(UTC) - timedelta(minutes=15)
    await AcknowledgementService(app_engine).record(
        investigation_id, HumanActionSource.MATTERMOST_ACKNOWLEDGE, "dave", human_at
    )
    store = SqlAckTrackerStore(app_engine)

    await store.record_silence(
        first,
        silenced_at=human_at + timedelta(minutes=5),
        silence_ref=f"{source}:s1",
        created_by="alice",
    )

    row = alert(postgres, first)
    assert row["silenced_at"] == human_at + timedelta(minutes=5)
    assert (row["acknowledged_at"], row["ack_source"], row["acknowledged_by"]) == (
        human_at,
        "MATTERMOST_ACKNOWLEDGE",
        "dave",
    )
    inv = investigation(postgres, investigation_id)
    assert (inv["acknowledged_at"], inv["ack_source"], inv["resolver"]) == (
        human_at,
        "MATTERMOST_ACKNOWLEDGE",
        "dave",
    )


async def test_ack_is_least_of_silence_and_human_action_for_an_unacknowledged_alert(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    """A late alert joined after the human action was propagated: ``least()`` applies."""
    source = _source()
    investigation_id, (first,) = seed(postgres, source=source, alerts=1)
    human_at = datetime.now(UTC) - timedelta(minutes=15)
    with postgres.connect() as conn:  # human action recorded, not yet on this alert
        conn.execute(
            "UPDATE roottrail.investigation SET human_action_at = %s, "
            "human_action_source = 'ROOTTRAIL_ACTION', human_action_by = 'erin', resolver = 'erin' "
            "WHERE id = %s",
            (human_at, investigation_id),
        )
    store = SqlAckTrackerStore(app_engine)
    await store.record_silence(
        first,
        silenced_at=human_at + timedelta(minutes=3),
        silence_ref=f"{source}:s1",
        created_by="alice",
    )
    row = alert(postgres, first)
    assert (row["acknowledged_at"], row["ack_source"], row["acknowledged_by"]) == (
        human_at,
        "ROOTTRAIL_ACTION",
        "erin",
    )
    assert investigation(postgres, investigation_id)["acknowledged_at"] == human_at


async def test_a_silence_earlier_than_a_human_ack_moves_the_alert_earlier(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    source = _source()
    investigation_id, (first, _) = seed(postgres, source=source)
    human_at = datetime.now(UTC) - timedelta(minutes=5)
    await AcknowledgementService(app_engine).record(
        investigation_id, HumanActionSource.ROOTTRAIL_ACTION, "frank", human_at
    )
    silenced_at = human_at - timedelta(minutes=8)
    await SqlAckTrackerStore(app_engine).record_silence(
        first, silenced_at=silenced_at, silence_ref=f"{source}:s1", created_by="alice"
    )
    row = alert(postgres, first)
    assert (row["acknowledged_at"], row["ack_source"]) == (silenced_at, "ALERTMANAGER_SILENCE")
    inv = investigation(postgres, investigation_id)
    assert (inv["acknowledged_at"], inv["ack_source"]) == (silenced_at, "ALERTMANAGER_SILENCE")
    assert inv["resolver"] == "frank"  # set from the human action, untouched by the silence


# --- wired end to end ---------------------------------------------------------------------------


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        yield router


async def test_wired_poll_reads_through_the_guard_and_audits(
    app_engine: AsyncEngine,
    postgres: RoottrailPostgres,
    mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _source()
    investigation_id, (first, second) = seed(postgres, source=source)
    now = datetime.now(UTC)
    starts = now - timedelta(minutes=5)
    mock.get(f"{AM_URL}/api/v2/silences").respond(
        json=[
            {
                "id": "s-pod0",
                "status": {"state": "active"},
                "createdBy": "oncall@example.test",
                "comment": "investigating",
                "startsAt": starts.isoformat(),
                "endsAt": (now + timedelta(hours=1)).isoformat(),
                "matchers": [
                    {"name": "alertname", "value": "PodinfoHighErrorRate", "isRegex": False},
                    {"name": "pod", "value": "podinfo-0", "isRegex": False},
                ],
            }
        ]
    )
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    settings = Settings().model_copy(  # pyright: ignore[reportCallIssue]
        update={
            "alert_sources": {source: AlertSourceSettings.model_validate({"type": "ALERTMANAGER"})},
            "ack_tracking": AckTrackingSettings.model_validate(
                {"sources": {source: {"base-url": AM_URL}}}
            ),
        }
    )
    runtime = build_ack_tracker(settings, app_engine, REDACTOR, clock=FixedClock(now))
    assert runtime is not None
    try:
        assert await runtime.tracker.run_once() == 1
    finally:
        await runtime.aclose()

    row = alert(postgres, first)
    assert row["silence_ref"] == f"{source}:s-pod0"
    assert row["silenced_at"] == starts
    assert row["ack_source"] == "ALERTMANAGER_SILENCE"
    assert "oncall@example.test" not in (row["acknowledged_by"] or "")  # redacted
    assert alert(postgres, second)["silenced_at"] is None
    assert investigation(postgres, investigation_id)["resolver"] is None
    audits = rows(
        postgres,
        "SELECT action, classification, after FROM roottrail.audit_event "
        "WHERE action = 'EXTERNAL_CALL' AND after->>'connector' = 'alertsource' "
        "AND after->>'data_source' = %s",
        source,
    )
    assert len(audits) == 1
    assert audits[0]["classification"] == "READ"
    assert audits[0]["after"]["operation"] == "GET /api/v2/silences"


async def test_no_sources_builds_nothing(
    app_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    settings = Settings()  # pyright: ignore[reportCallIssue]
    assert build_ack_tracker(settings, app_engine, REDACTOR) is None
