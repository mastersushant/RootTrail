"""Seeding helpers of the KPI tests (T132, T132a): rows written directly as `roottrail_app`.

Every test seeds its own services in a random far-future month no other test writes to, so the
per-service figures are exact and storm windows (classified over all onboarded services) are not
disturbed by other tests' alerts.
"""

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
import pytest

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres

_UNVERIFIED = frozenset({"UNVERIFIED_KILL_SWITCH", "UNVERIFIED_DEADLINE"})
_ENDED = frozenset({"COMPLETED", "HALTED", "FAILED", "PURGED"})


@dataclass
class Seeder:
    """Inserts services, investigations, RCA deliveries, alerts and grades."""

    conn: psycopg.Connection[Any]

    @staticmethod
    def random_month() -> date:
        """A month between 2200 and 2999 (other tests write near now or around 2098-2125)."""
        n = uuid.uuid4().int % (800 * 12)
        return date(2200 + n // 12, n % 12 + 1, 1)

    @staticmethod
    def month_start(month: date) -> datetime:
        return datetime(month.year, month.month, 1, tzinfo=UTC)

    @staticmethod
    def next_month(month: date) -> date:
        return date(month.year + month.month // 12, month.month % 12 + 1, 1)

    def service(self, *groups: str, prefix: str = "kpi") -> tuple[uuid.UUID, str]:
        service_id = uuid.uuid4()
        key = f"{prefix}-{service_id.hex[:12]}"
        self.conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls, owning_groups) "
            "VALUES (%s, %s, 'KPI', 'chan', 30000, 10, %s)",
            (service_id, key, list(groups)),
        )
        return service_id, key

    def investigation(
        self,
        service_id: uuid.UUID,
        opened_at: datetime,
        *,
        status: str = "COMPLETED",
        outcome: str | None = "RCA",
        verification: str | None = "VERIFIED",
        reason: str | None = None,
        cost: str | None = "1.0",
    ) -> uuid.UUID:
        investigation_id = uuid.uuid4()
        usage: dict[str, Any] = {"wall_clock_ms": 1000, "tool_calls": 2}
        if cost is not None:
            usage["cost_units"] = cost
        self.conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
            "not_investigated_reason, verification_status, excluded_from_accuracy, severity_rank, "
            "group_opened_at, first_alert_at, started_at, completed_at, purged_at, usage) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 2, %s, %s, %s, %s, %s, %s)",
            (
                investigation_id,
                service_id,
                status,
                outcome if status in _ENDED else None,
                reason,
                verification,
                verification in _UNVERIFIED,
                opened_at,
                opened_at,
                None if status == "NOT_INVESTIGATED" else opened_at,
                opened_at + timedelta(minutes=5) if status in _ENDED else None,
                opened_at + timedelta(days=400) if status == "PURGED" else None,
                json.dumps(usage),
            ),
        )
        return investigation_id

    def delivery(
        self,
        investigation_id: uuid.UUID,
        delivered_at: datetime | None,
        *,
        version: int = 1,
        mode: str = "SHADOW",
        status: str = "DELIVERED",
    ) -> None:
        """An RCA version (created if missing) and one delivery attempt of it."""
        self.conn.execute(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, "
            "rendered_markdown, rendered_json) VALUES (%s, %s, 'RCA', 'md', '{}') "
            "ON CONFLICT DO NOTHING",
            (investigation_id, version),
        )
        self.conn.execute(
            "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
            "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, "
            "external_post_id, delivered_at) VALUES (%s, %s, %s, 'MATTERMOST', 'chan', %s, "
            "(SELECT count(*) + 1 FROM roottrail.delivery_attempt "
            "WHERE investigation_id = %s AND rca_version = %s), %s, %s, %s)",
            (
                uuid.uuid4(),
                investigation_id,
                version,
                mode,
                investigation_id,
                version,
                status,
                "post" if status == "DELIVERED" else None,
                delivered_at,
            ),
        )

    def alert(
        self,
        service_id: uuid.UUID,
        investigation_id: uuid.UUID | None,
        received_at: datetime,
        *,
        disposition: str = "INVESTIGATED",
        membership: str | None = "PRIMARY",
        notifications: int = 1,
        acknowledged_at: datetime | None = None,
        ack_source: str | None = None,
        resolved_at: datetime | None = None,
    ) -> uuid.UUID:
        alert_id = uuid.uuid4()
        self.conn.execute(
            "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
            "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
            "ends_at, first_received_at, last_seen_at, dedup_open, notification_count, "
            "membership, intake_disposition, acknowledged_at, ack_source) "
            "VALUES (%s, %s, 'ALERTMANAGER', 'am', %s, %s, 'KpiAlert', 'HIGH', 2, %s, %s, %s, "
            "%s, %s, false, %s, %s, %s, %s, %s)",
            (
                alert_id,
                uuid.uuid4().hex * 2,
                investigation_id,
                service_id,
                "FIRING" if resolved_at is None else "RESOLVED",
                received_at,
                resolved_at,
                received_at,
                received_at + timedelta(minutes=notifications),
                notifications,
                membership if investigation_id is not None else None,
                disposition,
                acknowledged_at,
                ack_source,
            ),
        )
        return alert_id

    def grade(
        self,
        investigation_id: uuid.UUID,
        at: datetime,
        verdict: str | None,
        *,
        usefulness: str | None = None,
    ) -> uuid.UUID:
        grade_id = uuid.uuid4()
        self.conn.execute(
            "INSERT INTO roottrail.grade (id, investigation_id, verdict, actual_root_cause, "
            "usefulness, grader, channel, created_at) VALUES (%s, %s, %s, %s, %s, 'alice', "
            "'WEB', %s)",
            (
                grade_id,
                investigation_id,
                verdict,
                "something else" if verdict not in (None, "CORRECT") else None,
                usefulness,
                at,
            ),
        )
        return grade_id


@pytest.fixture
def seeder(postgres: RoottrailPostgres) -> Iterator[Seeder]:
    with postgres.connect(DbRole.APP) as conn:
        yield Seeder(conn)
