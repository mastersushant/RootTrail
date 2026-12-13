"""T150b: revision 0012 `assist_gate_waiver` (FR-045, data-model.md `AssistGateWaiver`).

At most one PENDING_APPROVAL and one ACTIVE waiver per service, an expiry index, status CHECK equal
to the domain enum, rows kept (no DELETE for `roottrail_app` or `roottrail_retention`), and ended
waivers never reopened. Needs Docker.
"""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg import errors

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_domain.model import AssistGateWaiverStatus

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 11, tzinfo=UTC)
APPROVAL = [
    {"subject": "tina", "group": "tech-lead", "reason": "low volume", "at": NOW.isoformat()}
]
BOTH = [*APPROVAL, {**APPROVAL[0], "subject": "paul", "group": "product-lead"}]
FIGURES = {
    "top1Accuracy": None,
    "gradedCount": 0,
    "requiredTop1Accuracy": 0.5,
    "requiredGraded": 20,
    "lookbackDays": 90,
}


def _service(conn: psycopg.Connection[Any]) -> uuid.UUID:
    service_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
        "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'W', 'chan', 30000, 10)",
        (service_id, f"waiver-{service_id.hex[:12]}"),
    )
    return service_id


def _pending(conn: psycopg.Connection[Any], service_id: uuid.UUID) -> uuid.UUID:
    waiver_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.assist_gate_waiver (id, service_id, approvals, requested_at) "
        "VALUES (%s, %s, %s, %s)",
        (waiver_id, service_id, json.dumps(APPROVAL), NOW),
    )
    return waiver_id


def _activate(conn: psycopg.Connection[Any], waiver_id: uuid.UUID) -> None:
    conn.execute(
        "UPDATE roottrail.assist_gate_waiver SET status = 'ACTIVE', activated_at = %s, "
        "expires_at = %s, gate_figures = %s, approvals = %s WHERE id = %s",
        (NOW, NOW + timedelta(days=90), json.dumps(FIGURES), json.dumps(BOTH), waiver_id),
    )


def test_one_pending_and_one_active_waiver_per_service(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        service_id = _service(conn)
        first = _pending(conn, service_id)
        with pytest.raises(errors.UniqueViolation):
            _pending(conn, service_id)
        _activate(conn, first)
        second = _pending(conn, service_id)  # a renewal may be pending while one is active
        with pytest.raises(errors.UniqueViolation):
            _activate(conn, second)
        conn.execute(
            "UPDATE roottrail.assist_gate_waiver SET status = 'SUPERSEDED', ended_at = %s, "
            "end_reason = %s WHERE id = %s",
            (NOW, str(second), first),
        )
        _activate(conn, second)


def test_rows_are_checked_kept_and_never_reopened(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        service_id = _service(conn)
        waiver_id = _pending(conn, service_id)
        with pytest.raises(errors.CheckViolation):  # ACTIVE needs activation, expiry and figures
            conn.execute(
                "UPDATE roottrail.assist_gate_waiver SET status = 'ACTIVE' WHERE id = %s",
                (waiver_id,),
            )
        with pytest.raises(errors.CheckViolation):  # ended needs ended_at and end_reason
            conn.execute(
                "UPDATE roottrail.assist_gate_waiver SET status = 'CANCELLED' WHERE id = %s",
                (waiver_id,),
            )
        with pytest.raises(errors.CheckViolation):  # one or two approvals
            conn.execute(
                "INSERT INTO roottrail.assist_gate_waiver (id, service_id, approvals, "
                "requested_at) VALUES (%s, %s, '[]', %s)",
                (uuid.uuid4(), _service(conn), NOW),
            )
        conn.execute(
            "UPDATE roottrail.assist_gate_waiver SET status = 'CANCELLED', ended_at = %s, "
            "end_reason = 'PENDING_TIMEOUT' WHERE id = %s",
            (NOW, waiver_id),
        )
        with pytest.raises(errors.RaiseException, match="ended"):  # terminal
            _activate(conn, waiver_id)
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DELETE FROM roottrail.assist_gate_waiver WHERE id = %s", (waiver_id,))
        with pytest.raises(errors.InsufficientPrivilege):  # identity columns are fixed
            conn.execute(
                "UPDATE roottrail.assist_gate_waiver SET requested_at = now() WHERE id = %s",
                (waiver_id,),
            )
    with postgres.connect(DbRole.RETENTION) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute("DELETE FROM roottrail.assist_gate_waiver WHERE id = %s", (waiver_id,))


def test_status_check_and_indexes(postgres: RoottrailPostgres) -> None:
    with postgres.connect() as conn:
        (definition,) = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'roottrail.assist_gate_waiver'::regclass "
            "AND conname = 'assist_gate_waiver_status_check'"
        ).fetchone() or ("",)
        rows = conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'roottrail' AND tablename = 'assist_gate_waiver'"
        ).fetchall()
        indexes = {str(name): str(sql) for name, sql in rows}
    assert set(re.findall(r"'([A-Z_]+)'::text", str(definition))) == {
        s.value for s in AssistGateWaiverStatus
    }
    assert "UNIQUE" in indexes["assist_gate_waiver_one_pending_uidx"]
    assert "PENDING_APPROVAL" in indexes["assist_gate_waiver_one_pending_uidx"]
    assert "UNIQUE" in indexes["assist_gate_waiver_one_active_uidx"]
    assert "ACTIVE" in indexes["assist_gate_waiver_one_active_uidx"]
    assert "expires_at" in indexes["assist_gate_waiver_expiry_idx"]
