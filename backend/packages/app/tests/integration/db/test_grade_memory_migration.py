"""T136: revision 0009 (grades, incident memory, memory promotion batches) (needs Docker).

`grade` is append-only for the app (grants and an UPDATE trigger) and keeps its row rules; exactly
one memory promotion batch is `OPEN`; memory entries are created `PENDING`, their content is never
updated by the app, and the retrieval index is the partial HNSW index of data-model.md;
`hypothesis.from_memory_entry_id` references `incident_memory_entry`, checked at commit.
"""

import uuid
from datetime import UTC, datetime
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import errors, sql

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def seeded(postgres: RoottrailPostgres) -> dict[str, uuid.UUID]:
    """A service and a completed investigation, written as the app."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Grade', 'chan', 30000, 40)",
            (service_id, f"grade-{service_id.hex[:8]}"),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, severity_rank, "
            "group_opened_at, first_alert_at, completed_at) "
            "VALUES (%s, %s, 'COMPLETED', 'RCA', 1, %s, %s, %s)",
            (investigation_id, service_id, now, now, now),
        )
    return {"service": service_id, "investigation": investigation_id}


def _open_batch(conn: psycopg.Connection) -> uuid.UUID:
    row = conn.execute(
        "SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN'"
    ).fetchone()
    assert row is not None
    return row[0]


def _insert(table: str, columns: list[str]) -> sql.Composed:
    return sql.SQL("INSERT INTO {t} ({c}) VALUES ({v})").format(
        t=sql.Identifier("roottrail", table),
        c=sql.SQL(", ").join(sql.Identifier(c) for c in columns),
        v=sql.SQL(", ").join(sql.Placeholder() for _ in columns),
    )


def _grade(conn: psycopg.Connection, investigation_id: uuid.UUID, **values: Any) -> uuid.UUID:
    grade_id = uuid.uuid4()
    columns = {"verdict": "CORRECT", "grader": "alice", "channel": "WEB", **values}
    conn.execute(
        _insert("grade", ["id", "investigation_id", *columns]),
        (grade_id, investigation_id, *columns.values()),
    )
    return grade_id


def _entry(conn: psycopg.Connection, seeded: dict[str, uuid.UUID], **values: Any) -> uuid.UUID:
    entry_id = uuid.uuid4()
    columns = {
        "provenance": "GRADED_INVESTIGATION",
        "investigation_id": seeded["investigation"],
        "service_id": seeded["service"],
        "occurred_at": datetime.now(UTC),
        "root_cause": "bad deploy",
        "grade_verdict": "WRONG",
        "promotion_batch_id": _open_batch(conn),
        **values,
    }
    conn.execute(_insert("incident_memory_entry", ["id", *columns]), (entry_id, *columns.values()))
    return entry_id


def test_one_open_batch_is_seeded_and_unique(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        rows = conn.execute(
            "SELECT count(*) FROM roottrail.memory_promotion_batch WHERE status = 'OPEN'"
        ).fetchone()
        assert rows == (1,)
        with pytest.raises(errors.UniqueViolation):
            conn.execute(
                "INSERT INTO roottrail.memory_promotion_batch (id, status) VALUES (%s, 'OPEN')",
                (uuid.uuid4(),),
            )
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute("DELETE FROM roottrail.memory_promotion_batch")


def test_grade_rows_and_generated_top1(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    investigation_id = seeded["investigation"]
    with postgres.connect(DbRole.APP) as conn:
        correct = _grade(conn, investigation_id)
        wrong = _grade(
            conn,
            investigation_id,
            verdict="WRONG",
            actual_root_cause="disk full",
            actual_category="CAPACITY",
            supersedes_id=correct,
            postmortem_url="https://wiki.example/pm/1",
            postmortem_text="what happened",
        )
        useful = _grade(conn, investigation_id, verdict=None, usefulness="USEFUL")
        rows = dict(
            conn.execute(
                "SELECT id, top1_correct FROM roottrail.grade WHERE id = ANY(%s)",
                ([correct, wrong, useful],),
            ).fetchall()
        )
    assert rows == {correct: True, wrong: False, useful: None}


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"verdict": "WRONG"}, id="actual-cause-required-unless-correct"),
        pytest.param({"verdict": "WRONG", "actual_root_cause": "  "}, id="blank-actual-cause"),
        pytest.param({"verdict": None}, id="neither-verdict-nor-usefulness"),
        pytest.param(
            {"verdict": None, "usefulness": "USEFUL", "actual_root_cause": "x"},
            id="usefulness-only-with-details",
        ),
        pytest.param(
            {"verdict": None, "usefulness": "USEFUL", "postmortem_text": "x"},
            id="usefulness-only-with-postmortem",
        ),
        pytest.param({"postmortem_url": "ftp://example/pm"}, id="postmortem-url-scheme"),
        pytest.param({"actual_root_cause": "x" * 8001}, id="actual-cause-too-long"),
        pytest.param({"postmortem_text": "x" * 40001}, id="postmortem-text-too-long"),
        pytest.param({"grader": " "}, id="grader-required"),
        pytest.param({"channel": "SLACK"}, id="channel"),
    ],
)
def test_grade_rules(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID], values: dict[str, Any]
) -> None:
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.CheckViolation):
        _grade(conn, seeded["investigation"], **values)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE roottrail.grade SET grader = grader",
        "DELETE FROM roottrail.grade",
        "TRUNCATE roottrail.grade",
    ],
)
def test_grade_is_append_only_for_the_app(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID], statement: LiteralString
) -> None:
    with postgres.connect(DbRole.APP) as conn:
        _grade(conn, seeded["investigation"])
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute(statement)


def test_grade_update_trigger_stops_the_owner_and_retention_deletes(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    with postgres.connect(DbRole.APP) as conn:
        grade_id = _grade(conn, seeded["investigation"])
    with postgres.connect(DbRole.MIGRATOR) as conn, pytest.raises(errors.RaiseException):
        conn.execute("UPDATE roottrail.grade SET grader = 'x' WHERE id = %s", (grade_id,))
    with postgres.connect(DbRole.RETENTION) as conn:
        assert conn.execute("DELETE FROM roottrail.grade WHERE id = %s", (grade_id,)).rowcount == 1


def test_memory_entries_are_created_pending(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    with postgres.connect(DbRole.APP) as conn:
        entry_id = _entry(conn, seeded)
        row = conn.execute(
            "SELECT status, embedding, updated_at = created_at "
            "FROM roottrail.incident_memory_entry WHERE id = %s",
            (entry_id,),
        ).fetchone()
        assert row == ("PENDING", None, True)
    for values in ({"status": "ACTIVE"}, {"promoted_at": datetime.now(UTC)}):
        with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.RaiseException):
            _entry(conn, seeded, **values)


def test_app_updates_only_status_promotion_and_embedding(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    vector = "[" + ",".join(["0.01"] * 1024) + "]"
    with postgres.connect(DbRole.APP) as conn:
        old = _entry(conn, seeded)
        new = _entry(conn, seeded, supersedes_entry_id=old, root_cause="config drift")
        conn.execute(
            "UPDATE roottrail.incident_memory_entry SET embedding = %s::vector, "
            "embedding_model = 'embed-v1', updated_at = now() WHERE id = %s",
            (vector, new),
        )
        conn.execute(
            "UPDATE roottrail.incident_memory_entry SET status = 'ACTIVE', promoted_at = now() "
            "WHERE id = %s",
            (new,),
        )
        conn.execute(
            "UPDATE roottrail.incident_memory_entry SET status = 'SUPERSEDED' WHERE id = %s",
            (old,),
        )
    for statement in (
        "UPDATE roottrail.incident_memory_entry SET root_cause = 'edited' WHERE id = %s",
        "UPDATE roottrail.incident_memory_entry SET postmortem_text = 'x' WHERE id = %s",
        "DELETE FROM roottrail.incident_memory_entry WHERE id = %s",
    ):
        with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.InsufficientPrivilege):
            conn.execute(statement, (new,))


@pytest.mark.parametrize(
    "values",
    [
        pytest.param(
            {"provenance": "INVESTIGATION_OUTCOME", "grade_verdict": None},
            id="outcome-entry-has-no-root-cause",
        ),
        pytest.param({"grade_verdict": None}, id="graded-entry-needs-verdict"),
        pytest.param(
            {"provenance": "IMPORTED", "investigation_id": None}, id="imported-needs-incident"
        ),
        pytest.param({"postmortem_url": "javascript:alert(1)"}, id="postmortem-url-scheme"),
        pytest.param({"embedding": "[" + ",".join(["0"] * 1024) + "]"}, id="embedding-model"),
    ],
)
def test_memory_entry_rules(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID], values: dict[str, Any]
) -> None:
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.CheckViolation):
        _entry(conn, seeded, **values)


def test_retrieval_index_is_partial_hnsw(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.MIGRATOR) as conn:
        row = conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE schemaname = 'roottrail' "
            "AND indexname = 'incident_memory_entry_embedding_idx'"
        ).fetchone()
    assert row is not None
    definition = str(row[0])
    assert "USING hnsw (embedding vector_cosine_ops)" in definition
    assert "status = 'ACTIVE'::text" in definition
    assert "provenance <> 'INVESTIGATION_OUTCOME'::text" in definition


def test_hypothesis_memory_lead_is_a_deferred_foreign_key(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    insert = (
        "INSERT INTO roottrail.hypothesis (id, investigation_id, rca_version, rank, claim, "
        "category, score_raw, score_adjusted, confidence_band, verifier_verdict, "
        "from_memory_entry_id) VALUES (%s, %s, %s, 1, 'c', 'DEPLOY', 0.8, 0.8, 'HIGH', "
        "'SUPPORTED', %s)"
    )
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, "
            "rendered_markdown, rendered_json) VALUES (%s, 7, 'RCA', '#', '{}'), "
            "(%s, 8, 'RCA', '#', '{}')",
            (seeded["investigation"], seeded["investigation"]),
        )
        entry_id = _entry(conn, seeded)
        conn.execute(insert, (uuid.uuid4(), seeded["investigation"], 7, entry_id))
        # Deferred: the statement succeeds, the commit fails.
        inserted = False
        # The commit at the end of the block raises, not the INSERT.
        with pytest.raises(errors.ForeignKeyViolation), conn.transaction():  # noqa: PT012
            conn.execute(insert, (uuid.uuid4(), seeded["investigation"], 8, uuid.uuid4()))
            inserted = True
        assert inserted


@pytest.mark.parametrize(
    ("table", "readable"),
    [("grade", True), ("incident_memory_entry", True), ("memory_promotion_batch", False)],
)
def test_auditor_is_select_only(postgres: RoottrailPostgres, table: str, *, readable: bool) -> None:
    # Revision 0018 (T186a) grants SELECT on grade and incident_memory_entry, nothing else.
    ident = sql.Identifier("roottrail", table)
    with postgres.connect(DbRole.AUDITOR) as conn:
        if readable:
            conn.execute(sql.SQL("SELECT 1 FROM {t} LIMIT 1").format(t=ident))
        else:
            with pytest.raises(errors.InsufficientPrivilege):
                conn.execute(sql.SQL("SELECT 1 FROM {t}").format(t=ident))
    for statement in ("DELETE FROM {t}", "UPDATE {t} SET id = id"):
        with postgres.connect(DbRole.AUDITOR) as conn, pytest.raises(errors.InsufficientPrivilege):
            conn.execute(sql.SQL(statement).format(t=ident))
