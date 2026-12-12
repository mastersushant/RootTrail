"""T135/T145 against Postgres: ``SqlGradeReminderStore`` (FR-029).

Due = ended investigation with a delivered RCA, all member alerts resolved at least 24 h ago (and
within the look-back), no grade with a verdict, no ``reminder_sent_at``. The thread offered is the
latest delivered RCA post in the service's shadow channel, never the incident channel. ``claim``
sets ``reminder_sent_at`` once (and not for a graded investigation); ``release`` undoes only its
own claim. Needs ``roottrail.grade`` (revision 0009).
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Final

import psycopg.errors
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing.grading import park
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_delivery.mattermost.callback_support import SqlResolverChatUsers
from roottrail_delivery.mattermost.grade_reminder_job import SqlGradeReminderStore

pytestmark = pytest.mark.integration

SHADOW: Final = "shadowchannel0000000000000"
INCIDENT: Final = "incidentchannel00000000000"
DELAY: Final = timedelta(hours=24)
LOOKBACK: Final = timedelta(days=7)


def seed(
    postgres: RoottrailPostgres,
    *,
    resolved_ago: timedelta | None = timedelta(hours=25),
    delivered_in: tuple[str, ...] = (SHADOW,),
    resolver: str | None = None,
    status: str = "COMPLETED",
) -> uuid.UUID:
    """A service and one investigation with two alerts (``resolved_ago=None``: one still firing)."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    opened = now - timedelta(hours=40)
    ended = status in {"COMPLETED", "HALTED", "FAILED"}
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "incident_channel_ref, budget_max_tokens, budget_max_tool_calls, owning_groups, "
            "enabled) VALUES (%s, %s, 'Reminders', %s, %s, 40000, 10, %s, true)",
            (service_id, f"rem-{uuid.uuid4().hex[:10]}", SHADOW, INCIDENT, ["team-a"]),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, severity_rank, "
            "group_opened_at, first_alert_at, queued_at, started_at, completed_at, resolver) "
            "VALUES (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s)",
            (
                investigation_id,
                service_id,
                status,
                "RCA" if ended else None,
                opened,
                opened,
                opened,
                opened,
                opened + timedelta(minutes=5) if ended else None,
                resolver,
            ),
        )
        for index in range(2):
            still_firing = resolved_ago is None and index == 1
            ends = (
                None if still_firing else now - (resolved_ago or DELAY) - timedelta(minutes=index)
            )
            conn.execute(
                "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
                "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
                "ends_at, first_received_at, last_seen_at, membership, intake_disposition) "
                "VALUES (%s, %s, 'ALERTMANAGER', 'am', %s, %s, 'A', 'CRITICAL', 1, %s, %s, %s, "
                "%s, %s, %s, 'INVESTIGATED')",
                (
                    uuid.uuid4(),
                    uuid.uuid4().hex * 2,
                    investigation_id,
                    service_id,
                    "FIRING" if still_firing else "RESOLVED",
                    opened,
                    ends,
                    opened,
                    opened,
                    "PRIMARY" if index == 0 else "CORRELATED",
                ),
            )
        if delivered_in:
            conn.execute(
                "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, summary, "
                "rendered_markdown, rendered_json, sources_checked, manual_next_steps, "
                "created_at) VALUES (%s, 1, 'RCA', '{}', '# RCA', '{}', '[]', '[]', now())",
                (investigation_id,),
            )
        for attempt, channel in enumerate(delivered_in, start=1):
            conn.execute(
                "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
                "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, "
                "external_post_id, delivered_at) VALUES (%s, %s, 1, 'MATTERMOST', %s, %s, %s, "
                "'DELIVERED', %s, %s)",
                (
                    uuid.uuid4(),
                    investigation_id,
                    channel,
                    "SHADOW" if channel == SHADOW else "ASSIST",
                    attempt,
                    f"post{attempt:022d}",
                    opened + timedelta(minutes=10 + attempt),
                ),
            )
    return investigation_id


def grade(postgres: RoottrailPostgres, investigation_id: uuid.UUID, verdict: str | None) -> None:
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.grade (id, investigation_id, verdict, usefulness, grader, "
            "channel) VALUES (%s, %s, %s, %s, 'alice', 'WEB')",
            (uuid.uuid4(), investigation_id, verdict, None if verdict else "USEFUL"),
        )


async def _due_ids(store: SqlGradeReminderStore, now: datetime) -> set[uuid.UUID]:
    return {c.investigation_id for c in await store.due(now, DELAY, LOOKBACK, 1000)}


async def test_due_selection(app_engine: AsyncEngine, postgres: RoottrailPostgres) -> None:
    store = SqlGradeReminderStore(app_engine)
    due = seed(postgres, resolver="rrrrrrrrrrrrrrrrrrrrrrrrrr")
    too_recent = seed(postgres, resolved_ago=timedelta(hours=23))
    too_old = seed(postgres, resolved_ago=timedelta(days=8))
    firing = seed(postgres, resolved_ago=None)
    undelivered = seed(postgres, delivered_in=())
    running = seed(postgres, status="RUNNING")
    try:
        graded = seed(postgres)
        grade(postgres, graded, "CORRECT")
        usefulness_only = seed(postgres)
        grade(postgres, usefulness_only, None)

        ids = await _due_ids(store, datetime.now(UTC))

        assert due in ids
        assert usefulness_only in ids  # a usefulness rating is not a grade
        for excluded in (too_recent, too_old, firing, undelivered, running, graded):
            assert excluded not in ids
        candidate = next(
            c
            for c in await store.due(datetime.now(UTC), DELAY, LOOKBACK, 1000)
            if c.investigation_id == due
        )
        assert candidate.resolver == "rrrrrrrrrrrrrrrrrrrrrrrrrr"
        assert candidate.thread_channel_ref == SHADOW
        assert candidate.thread_post_id == f"post{1:022d}"

    finally:
        park(postgres, running)  # a RUNNING row without a lease would fill the concurrency cap


async def test_thread_is_never_the_incident_channel(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    store = SqlGradeReminderStore(app_engine)
    assist_only = seed(postgres, delivered_in=(INCIDENT,))
    both = seed(postgres, delivered_in=(SHADOW, INCIDENT))  # incident post is the latest
    by_id = {
        c.investigation_id: c for c in await store.due(datetime.now(UTC), DELAY, LOOKBACK, 1000)
    }
    assert by_id[assist_only].thread_channel_ref is None
    assert by_id[assist_only].thread_post_id is None
    assert by_id[both].thread_channel_ref == SHADOW
    assert by_id[both].thread_post_id == f"post{1:022d}"


async def test_claim_once_release_own_claim_and_never_when_graded(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    store = SqlGradeReminderStore(app_engine)
    investigation_id = seed(postgres)
    now = datetime.now(UTC)

    assert await store.claim(investigation_id, now)
    assert not await store.claim(investigation_id, now + timedelta(seconds=1))
    assert investigation_id not in await _due_ids(store, now)

    await store.release(investigation_id, now + timedelta(hours=1))  # not our claim: kept
    assert not await store.claim(investigation_id, now)
    await store.release(investigation_id, now)
    assert investigation_id in await _due_ids(store, now)

    grade(postgres, investigation_id, "CORRECT")
    assert not await store.claim(investigation_id, now)


async def test_resolver_chat_user_id_is_offered_and_only_stored_for_the_resolver(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    """Revision 0011: the resolver's own Mattermost id, stored by `SqlResolverChatUsers` when
    their Mattermost click is accepted, reaches the reminder; another clicker's id never does."""
    store = SqlGradeReminderStore(app_engine)
    chat_users = SqlResolverChatUsers(app_engine)
    investigation_id = seed(postgres, resolver="alice@corp.example")
    resolver_id, other_id = "a" * 26, "b" * 26

    await chat_users.remember(investigation_id, "bob@corp.example", other_id)
    await chat_users.remember(investigation_id, "alice@corp.example", resolver_id)
    await chat_users.remember(investigation_id, "bob@corp.example", other_id)

    by_id = {
        c.investigation_id: c for c in await store.due(datetime.now(UTC), DELAY, LOOKBACK, 1000)
    }
    assert by_id[investigation_id].resolver == "alice@corp.example"
    assert by_id[investigation_id].resolver_chat_user_id == resolver_id


def test_resolver_chat_user_id_must_be_a_mattermost_id(postgres: RoottrailPostgres) -> None:
    investigation_id = seed(postgres, resolver="alice@corp.example")
    with pytest.raises(psycopg.errors.CheckViolation), postgres.connect() as conn:
        conn.execute(
            "UPDATE roottrail.investigation SET resolver_chat_user_id = 'alice' WHERE id = %s",
            (investigation_id,),
        )
