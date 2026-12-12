"""T137: revision 0010 `kpi_snapshot`: insert-once rows, one overall row per month.

Needs Docker.
"""

import uuid
from datetime import date

import psycopg
import pytest
from psycopg import errors

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres

pytestmark = pytest.mark.integration


def _insert(conn: psycopg.Connection, period: date, service_id: uuid.UUID | None = None) -> None:
    conn.execute(
        "INSERT INTO roottrail.kpi_snapshot (id, period, service_id, alerts, top1_accuracy, "
        "ack_source_counts) VALUES (%s, %s, %s, 3, 0.5, '{\"UNACKNOWLEDGED\": 3}')",
        (uuid.uuid4(), period, service_id),
    )


def test_kpi_snapshot_rows_are_kept_insert_once(postgres: RoottrailPostgres) -> None:
    period = date(2400 + uuid.uuid4().int % 500, 1, 1)
    with postgres.connect(DbRole.APP) as conn:
        _insert(conn, period)
        with pytest.raises(errors.UniqueViolation):  # one overall row per month
            _insert(conn, period)
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(
                "UPDATE roottrail.kpi_snapshot SET alerts = 4 WHERE period = %s", (period,)
            )
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DELETE FROM roottrail.kpi_snapshot WHERE period = %s", (period,))
        with pytest.raises(errors.CheckViolation):  # periods are months
            _insert(conn, date(2400, 1, 2))
        with pytest.raises(errors.CheckViolation):  # fractions are within [0, 1]
            conn.execute(
                "INSERT INTO roottrail.kpi_snapshot (id, period, auto_triage_rate) "
                "VALUES (%s, %s, 1.5)",
                (uuid.uuid4(), date(2401, 1, 1)),
            )
    with postgres.connect(DbRole.RETENTION) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute("DELETE FROM roottrail.kpi_snapshot WHERE period = %s", (period,))
    with postgres.connect() as conn, pytest.raises(errors.RaiseException):  # even the owner
        conn.execute("UPDATE roottrail.kpi_snapshot SET alerts = 4 WHERE period = %s", (period,))
