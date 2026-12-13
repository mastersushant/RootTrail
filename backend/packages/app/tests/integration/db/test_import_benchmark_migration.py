"""T168: revision 0014 `import_run`, `historical_incident`, `benchmark_case`, `benchmark_run`,
`benchmark_result` (data-model.md ImportRun, HistoricalIncident, BenchmarkCase, BenchmarkRun /
BenchmarkResult). Needs Docker.
"""

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import psycopg
import pytest
from psycopg import errors

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_domain.model import (
    BenchmarkCaseOrigin,
    BenchmarkGateStatus,
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    ImportRunStatus,
    Replayability,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 13, tzinfo=UTC)
SHA = hashlib.sha256(b"bundle").hexdigest()
OPEN_BATCH = uuid.UUID("01938a00-0000-7000-8000-000000000001")


def _service(conn: psycopg.Connection[Any]) -> uuid.UUID:
    service_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
        "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'B', 'chan', 30000, 10)",
        (service_id, f"bench-{service_id.hex[:12]}"),
    )
    return service_id


def _import_run(conn: psycopg.Connection[Any]) -> uuid.UUID:
    run_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.import_run (id, started_by, started_role, dry_run, bundle, "
        "bundle_sha256) VALUES (%s, 'olga', 'OPERATOR', false, %s, %s)",
        (run_id, b"zip", SHA),
    )
    return run_id


def _incident(conn: psycopg.Connection[Any], run_id: uuid.UUID, source_id: str) -> uuid.UUID:
    incident_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.historical_incident (id, import_run_id, source_system, source_id, "
        "service_id, title, started_at, root_cause_category, content_sha256) "
        "VALUES (%s, %s, 'jira', %s, %s, 'Checkout down', %s, 'DEPLOY', %s)",
        (incident_id, run_id, source_id, _service(conn), NOW, SHA),
    )
    return incident_id


def _case(conn: psycopg.Connection[Any], incident_id: uuid.UUID | None) -> uuid.UUID:
    case_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.benchmark_case (id, origin, historical_incident_id, service_key, "
        "replayability, label_category) VALUES (%s, %s, %s, 'checkout', 'LABEL_ONLY', 'DEPLOY')",
        (case_id, "IMPORTED" if incident_id else "SYNTHETIC", incident_id),
    )
    return case_id


def _run(
    conn: psycopg.Connection[Any], suite: str = "PILOT", batch: uuid.UUID | None = None
) -> uuid.UUID:
    run_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.benchmark_run (id, suite, release_version, "
        "model_routing_version, memory_promotion_batch_id) VALUES (%s, %s, '1.4.0', 'mr-1', %s)",
        (run_id, suite, batch),
    )
    return run_id


def _finish(conn: psycopg.Connection[Any], run_id: uuid.UUID, gate: str) -> None:
    conn.execute(
        "UPDATE roottrail.benchmark_run SET status = 'COMPLETED', finished_at = %s, "
        "metrics = %s, gate_status = %s WHERE id = %s",
        (NOW, json.dumps({"top1": 0.5}), gate, run_id),
    )


ENUMS: list[tuple[str, str, type[StrEnum]]] = [
    ("import_run", "import_run_status_check", ImportRunStatus),
    ("benchmark_case", "benchmark_case_origin_check", BenchmarkCaseOrigin),
    ("benchmark_case", "benchmark_case_replayability_check", Replayability),
    ("benchmark_run", "benchmark_run_suite_check", BenchmarkSuite),
    ("benchmark_run", "benchmark_run_status_check", BenchmarkRunStatus),
    ("benchmark_run", "benchmark_run_gate_status_check", BenchmarkGateStatus),
]


@pytest.mark.parametrize(("table", "constraint", "enum"), ENUMS, ids=[c for _, c, _ in ENUMS])
def test_status_checks_match_the_domain_enums(
    postgres: RoottrailPostgres, table: str, constraint: str, enum: type[StrEnum]
) -> None:
    with postgres.connect() as conn:
        (definition,) = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = %s::regclass AND conname = %s",
            (f"roottrail.{table}", constraint),
        ).fetchone() or ("",)
    assert set(re.findall(r"'([A-Z_]+)'::text", str(definition))) == {e.value for e in enum}


def test_memory_scope_check_matches_the_domain_enum(postgres: RoottrailPostgres) -> None:
    with postgres.connect() as conn:
        rows = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'roottrail.benchmark_run'::regclass AND contype = 'c' "
            "AND pg_get_constraintdef(oid) LIKE '%memory_scope = ANY%'"
        ).fetchall()
    assert len(rows) == 1
    values = set(re.findall(r"'([A-Z_]+)'::text", str(rows[0][0])))
    assert values == {e.value for e in BenchmarkMemoryScope}


def test_import_run_queue_and_lifecycle(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        run_id = _import_run(conn)
        (status, claimed) = conn.execute(
            "SELECT status, claimed_at FROM roottrail.import_run WHERE id = %s", (run_id,)
        ).fetchone() or (None, None)
        assert (status, claimed) == ("VALIDATING", None)
        with pytest.raises(errors.CheckViolation):  # the bundle is cleared when the run ends
            conn.execute(
                "UPDATE roottrail.import_run SET status = 'COMPLETED', finished_at = %s "
                "WHERE id = %s",
                (NOW, run_id),
            )
        conn.execute(
            "UPDATE roottrail.import_run SET status = 'COMPLETED', finished_at = %s, "
            "bundle = NULL, promotion_batch_id = %s, claimed_at = %s, claimed_by = 'w1' "
            "WHERE id = %s",
            (NOW, OPEN_BATCH, NOW, run_id),
        )
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DELETE FROM roottrail.import_run WHERE id = %s", (run_id,))
    with postgres.connect() as conn:
        (index,) = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'roottrail' "
            "AND indexname = 'import_run_queued_idx'"
        ).fetchone() or ("",)
    assert "claimed_at IS NULL" in str(index)


def test_historical_incident_is_unique_by_source_and_linked_from_memory(
    postgres: RoottrailPostgres,
) -> None:
    with postgres.connect(DbRole.APP) as conn:
        run_id = _import_run(conn)
        incident_id = _incident(conn, run_id, f"INC-{uuid.uuid4().hex[:8]}")
        source_id = conn.execute(
            "SELECT source_id FROM roottrail.historical_incident WHERE id = %s", (incident_id,)
        ).fetchone()
        assert source_id is not None
        with pytest.raises(errors.UniqueViolation):
            _incident(conn, run_id, str(source_id[0]))
        with pytest.raises(errors.CheckViolation):  # a snapshot ref needs the snapshot
            conn.execute(
                "UPDATE roottrail.historical_incident SET evidence_snapshot_ref = %s WHERE id = %s",
                (f"historical_incident:{incident_id}", incident_id),
            )
        with pytest.raises(errors.ForeignKeyViolation):
            conn.execute(
                "INSERT INTO roottrail.incident_memory_entry (id, provenance, "
                "historical_incident_id, service_id, occurred_at, grade_verdict, "
                "promotion_batch_id) SELECT %s, 'IMPORTED', %s, service_id, now(), NULL, %s "
                "FROM roottrail.historical_incident WHERE id = %s",
                (uuid.uuid4(), uuid.uuid4(), OPEN_BATCH, incident_id),
            )


def test_benchmark_case_upsert_keys_and_retention(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        incident_id = _incident(conn, _import_run(conn), f"INC-{uuid.uuid4().hex[:8]}")
        case_id = _case(conn, incident_id)
        with pytest.raises(errors.UniqueViolation):
            _case(conn, incident_id)
        with pytest.raises(errors.CheckViolation):  # REPLAYABLE needs a fixture
            conn.execute(
                "UPDATE roottrail.benchmark_case SET replayability = 'REPLAYABLE' WHERE id = %s",
                (case_id,),
            )
        with pytest.raises(errors.CheckViolation):  # IMPORTED needs its incident
            conn.execute(
                "INSERT INTO roottrail.benchmark_case (id, origin, service_key, replayability) "
                "VALUES (%s, 'IMPORTED', 'checkout', 'LABEL_ONLY')",
                (uuid.uuid4(),),
            )
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DELETE FROM roottrail.benchmark_case WHERE id = %s", (case_id,))
    with postgres.connect(DbRole.RETENTION) as conn:
        conn.execute(
            "UPDATE roottrail.benchmark_case SET evidence_fixture = NULL, "
            "replayability = 'LABEL_ONLY', updated_at = now() WHERE id = %s",
            (case_id,),
        )
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(
                "UPDATE roottrail.benchmark_case SET label_root_cause = 'x' WHERE id = %s",
                (case_id,),
            )


def test_benchmark_run_gate_transitions(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        passed = _run(conn)
        with pytest.raises(errors.CheckViolation):  # PASSED needs a completed run
            conn.execute(
                "UPDATE roottrail.benchmark_run SET gate_status = 'PASSED' WHERE id = %s",
                (passed,),
            )
        _finish(conn, passed, "PASSED")
        with pytest.raises(errors.RaiseException, match="gate_status"):  # PASSED is final
            conn.execute(
                "UPDATE roottrail.benchmark_run SET gate_status = 'FAILED' WHERE id = %s",
                (passed,),
            )
        with pytest.raises(errors.RaiseException, match="reopened"):
            conn.execute(
                "UPDATE roottrail.benchmark_run SET status = 'RUNNING', finished_at = NULL "
                "WHERE id = %s",
                (passed,),
            )
        failed = _run(conn)
        _finish(conn, failed, "FAILED")
        with pytest.raises(errors.RaiseException, match="gate_status"):
            conn.execute(
                "UPDATE roottrail.benchmark_run SET gate_status = 'PASSED' WHERE id = %s",
                (failed,),
            )
        with pytest.raises(errors.CheckViolation):  # WAIVED needs the waiver
            conn.execute(
                "UPDATE roottrail.benchmark_run SET gate_status = 'WAIVED' WHERE id = %s",
                (failed,),
            )
        conn.execute(
            "UPDATE roottrail.benchmark_run SET gate_status = 'WAIVED', waiver = %s, "
            "baseline_run_id = %s, published_at = now(), report = '{}' WHERE id = %s",
            (json.dumps({"reason": "ok", "approvals": []}), passed, failed),
        )
        with pytest.raises(errors.InsufficientPrivilege):  # identity columns are fixed
            conn.execute(
                "UPDATE roottrail.benchmark_run SET release_version = 'x' WHERE id = %s",
                (failed,),
            )
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DELETE FROM roottrail.benchmark_run WHERE id = %s", (failed,))


def test_memory_promotion_runs_carry_their_batch(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        with pytest.raises(errors.CheckViolation):
            _run(conn, "MEMORY_PROMOTION")
        with pytest.raises(errors.CheckViolation):
            _run(conn, "PILOT", OPEN_BATCH)
        run_id = _run(conn, "MEMORY_PROMOTION", OPEN_BATCH)
        with pytest.raises(errors.ForeignKeyViolation):
            conn.execute(
                "UPDATE roottrail.memory_promotion_batch SET benchmark_run_id = %s WHERE id = %s",
                (uuid.uuid4(), OPEN_BATCH),
            )
        conn.execute(
            "UPDATE roottrail.memory_promotion_batch SET benchmark_run_id = %s, "
            "baseline_run_id = %s WHERE id = %s",
            (run_id, run_id, OPEN_BATCH),
        )
        conn.execute(
            "UPDATE roottrail.memory_promotion_batch SET benchmark_run_id = NULL, "
            "baseline_run_id = NULL WHERE id = %s",
            (OPEN_BATCH,),
        )


def test_benchmark_results_are_append_only(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        run_id = _run(conn)
        case_id = _case(conn, None)
        conn.execute(
            "INSERT INTO roottrail.benchmark_result (run_id, case_id, top1_match, top3_match, "
            "outcome) VALUES (%s, %s, true, true, 'RCA')",
            (run_id, case_id),
        )
        with pytest.raises(errors.UniqueViolation):
            conn.execute(
                "INSERT INTO roottrail.benchmark_result (run_id, case_id, outcome) "
                "VALUES (%s, %s, 'RCA')",
                (run_id, case_id),
            )
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(
                "UPDATE roottrail.benchmark_result SET top1_match = false WHERE run_id = %s",
                (run_id,),
            )
    with postgres.connect() as conn, pytest.raises(errors.RaiseException):
        conn.execute(
            "UPDATE roottrail.benchmark_result SET top1_match = false WHERE run_id = %s",
            (run_id,),
        )
