"""T027: the Alembic revisions apply, the runtime role has no DDL and the append-only tables stay
append-only (grant and trigger) (R9, R10, R16) (needs Docker)."""

import argparse
import uuid
from datetime import UTC, datetime, timedelta
from typing import LiteralString

import psycopg
import pytest
from alembic.script import ScriptDirectory
from psycopg import errors, sql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config import Settings
from roottrail_app.jobs.migrate import MIGRATE_JOB, MIGRATOR_URL_ENV, alembic_config, head_revision
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres

pytestmark = pytest.mark.integration

APPEND_ONLY = ("trace_step", "evidence_item", "audit_event")
# A column every append-only table has, for no-op UPDATE statements.
NOOP_UPDATE: LiteralString = "UPDATE {t} SET investigation_id = investigation_id"


def _q(template: LiteralString, schema: str, table: str) -> sql.Composed:
    """`template` with `{t}` bound to the quoted identifier `schema.table`."""
    return sql.SQL(template).format(t=sql.Identifier(schema, table))


HASH = "a" * 64


@pytest.fixture(scope="module")
def seeded(postgres: RoottrailPostgres) -> dict[str, uuid.UUID]:
    """One service, investigation, trace step, evidence item and audit event, written as the app."""
    service_id, investigation_id, evidence_id, audit_id = (uuid.uuid4() for _ in range(4))
    now = datetime.now(UTC)
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Seed', 'chan', 30000, 40)",
            (service_id, f"seed-{service_id.hex[:8]}"),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, severity_rank, "
            "group_opened_at, first_alert_at) VALUES (%s, %s, 'QUEUED', 1, %s, %s)",
            (investigation_id, service_id, now, now),
        )
        conn.execute(
            "INSERT INTO roottrail.trace_step (investigation_id, seq, created_at, phase, type, "
            "actor, hash) VALUES (%s, 1, %s, 'CONTEXT', 'NOTE', 'system', %s)",
            (investigation_id, now, HASH),
        )
        conn.execute(
            "INSERT INTO roottrail.evidence_item (id, investigation_id, label, source_kind, query, "
            "status, created_at) VALUES (%s, %s, 'E1', 'METRICS', '{}', 'OK', %s)",
            (evidence_id, investigation_id, now),
        )
        conn.execute(
            "INSERT INTO roottrail.audit_event (id, occurred_at, actor, action, classification, "
            "approved, hash) VALUES (%s, %s, 'system', 'EXTERNAL_CALL', 'READ', NULL, %s)",
            (audit_id, now, HASH),
        )
    return {"service": service_id, "investigation": investigation_id}


def _version(conn: psycopg.Connection) -> str:
    row = conn.execute("SELECT version_num FROM roottrail.alembic_version").fetchone()
    assert row is not None
    return str(row[0])


def test_all_revisions_apply_and_current_is_head(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        assert _version(conn) == head_revision()
    # Upgrading again is a no-op (downgrade-free re-check).
    postgres.migrate()
    with postgres.connect(DbRole.APP) as conn:
        assert _version(conn) == head_revision()


def test_revision_chain_is_linear() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    assert len(script.get_heads()) == 1
    revisions = list(script.walk_revisions())
    assert all(rev.down_revision is None or isinstance(rev.down_revision, str) for rev in revisions)
    ids = {rev.revision for rev in revisions}
    assert {"0001", "0002", "0003", "0004", "0005", "0006"} <= ids


@pytest.mark.parametrize("schema", ["roottrail", "public"])
def test_app_role_cannot_create_tables(postgres: RoottrailPostgres, schema: str) -> None:
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute(_q("CREATE TABLE {t} (id int)", schema, "not_allowed"))


@pytest.mark.parametrize("role", [DbRole.APP, DbRole.RETENTION])
def test_runtime_roles_cannot_alter_or_drop(postgres: RoottrailPostgres, role: DbRole) -> None:
    with postgres.connect(role) as conn:
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("ALTER TABLE roottrail.service ADD COLUMN x int")
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("DROP TABLE roottrail.trace_step")


@pytest.mark.parametrize("table", APPEND_ONLY)
@pytest.mark.parametrize("statement", [NOOP_UPDATE, "DELETE FROM {t}"])
@pytest.mark.parametrize("role", [DbRole.APP, DbRole.RETENTION])
def test_append_only_grants(
    postgres: RoottrailPostgres,
    seeded: dict[str, uuid.UUID],
    table: str,
    statement: LiteralString,
    role: DbRole,
) -> None:
    del seeded
    with postgres.connect(role) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute(_q(statement, "roottrail", table))


@pytest.mark.parametrize("table", APPEND_ONLY)
@pytest.mark.parametrize(
    "statement",
    [NOOP_UPDATE, "DELETE FROM {t}", "TRUNCATE {t}"],
)
def test_append_only_triggers_stop_even_the_owner(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID], table: str, statement: LiteralString
) -> None:
    del seeded
    with postgres.connect(DbRole.MIGRATOR) as conn:
        with pytest.raises(errors.RaiseException, match="append-only"):
            conn.execute(_q(statement, "roottrail", table))
        row = conn.execute(_q("SELECT count(*) FROM {t}", "roottrail", table)).fetchone()
        assert row is not None
        assert row[0] >= 1


@pytest.mark.parametrize("table", APPEND_ONLY)
def test_partitions_are_not_directly_accessible(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID], table: str
) -> None:
    del seeded
    with postgres.connect(DbRole.MIGRATOR) as conn:
        row = conn.execute(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "WHERE i.inhparent = %s::regclass ORDER BY c.relname LIMIT 1",
            (f"roottrail.{table}",),
        ).fetchone()
    assert row is not None
    for role in (DbRole.APP, DbRole.RETENTION):
        with postgres.connect(role) as conn, pytest.raises(errors.InsufficientPrivilege):
            conn.execute(_q("SELECT 1 FROM {t}", "roottrail", str(row[0])))


def test_app_can_append_and_read(postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]) -> None:
    with postgres.connect(DbRole.APP) as conn:
        for table in APPEND_ONLY:
            row = conn.execute(_q("SELECT count(*) FROM {t}", "roottrail", table)).fetchone()
            assert row is not None
            assert row[0] >= 1
        conn.execute(
            "UPDATE roottrail.investigation SET status = 'RUNNING', lease_owner = 'w1', "
            "lease_expires_at = now() WHERE id = %s",
            (seeded["investigation"],),
        )


def test_rows_outside_any_partition_are_rejected(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    far_future = datetime.now(UTC) + timedelta(days=3 * 365)
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.CheckViolation):
        conn.execute(
            "INSERT INTO roottrail.trace_step (investigation_id, seq, created_at, phase, type, "
            "actor, prev_hash, hash) VALUES (%s, 99, %s, 'CONTEXT', 'NOTE', 'system', %s, %s)",
            (seeded["investigation"], far_future, HASH, HASH),
        )


def test_retention_maintains_partitions(postgres: RoottrailPostgres) -> None:
    year_ago = datetime.now(UTC) - timedelta(days=400)
    with postgres.connect(DbRole.RETENTION) as conn:
        created = conn.execute(
            "SELECT roottrail.ensure_partitions('trace_step', %s, %s)",
            (year_ago, year_ago + timedelta(days=14)),
        ).fetchone()
        assert created is not None
        assert created[0] >= 2
        again = conn.execute(
            "SELECT roottrail.ensure_partitions('trace_step', %s, %s)",
            (year_ago, year_ago + timedelta(days=14)),
        ).fetchone()
        assert again == (0,)
        dropped = conn.execute(
            "SELECT partition_name, range_start, range_end "
            "FROM roottrail.drop_partitions_before('trace_step', %s)",
            (year_ago + timedelta(days=21),),
        ).fetchall()
        assert len(dropped) >= 2
        assert all(end - start == timedelta(weeks=1) for _, start, end in dropped)
        assert all(end <= year_ago + timedelta(days=21) for _, _, end in dropped)
        with pytest.raises(errors.RaiseException, match="not a managed"):
            conn.execute("SELECT roottrail.ensure_partitions('service', now(), now() + '1 day')")
    # The current partitions survive.
    with postgres.connect(DbRole.APP) as conn:
        row = conn.execute("SELECT count(*) FROM roottrail.trace_step").fetchone()
        assert row is not None
        assert row[0] >= 1


def test_monthly_audit_partitions(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.RETENTION) as conn:
        conn.execute(
            "SELECT roottrail.ensure_partitions('audit_event', '2019-01-15', '2019-03-01')"
        )
        dropped = conn.execute(
            "SELECT partition_name, range_start, range_end "
            "FROM roottrail.drop_partitions_before('audit_event', '2019-03-01')"
        ).fetchall()
    assert [name for name, _, _ in dropped] == ["audit_event_p20190101", "audit_event_p20190201"]
    assert dropped[0][1] == datetime(2019, 1, 1, tzinfo=UTC)
    assert dropped[0][2] == datetime(2019, 2, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("table", "too_recent"),
    [
        # 365 days for every table: content retention (FR-026) and the minimum configurable
        # audit-days (FR-035); the configured audit-days itself is enforced by the retention job.
        ("trace_step", timedelta(days=364)),
        ("evidence_item", timedelta(days=0)),
        ("audit_event", timedelta(days=364)),
        ("audit_event", timedelta(days=30)),
    ],
)
def test_drop_partitions_before_enforces_the_minimum_retention(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID], table: str, too_recent: timedelta
) -> None:
    # SECURITY DEFINER: the retention role must not be able to drop data younger than the
    # migrator-owned floor, whatever cutoff it passes.
    with postgres.connect(DbRole.RETENTION) as conn:
        with pytest.raises(errors.RaiseException, match="minimum retention"):
            conn.execute(
                "SELECT * FROM roottrail.drop_partitions_before(%s, now() - %s)",
                (table, too_recent),
            )
        with pytest.raises(errors.RaiseException, match="minimum retention"):
            conn.execute("SELECT * FROM roottrail.drop_partitions_before(%s, 'infinity')", (table,))
    with postgres.connect(DbRole.APP) as conn:
        row = conn.execute(_q("SELECT count(*) FROM {t}", "roottrail", table)).fetchone()
        assert row is not None
        assert row[0] >= 1


def test_minimum_retention_is_migrator_owned(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.RETENTION) as conn:
        rows = dict(
            conn.execute(
                "SELECT table_name, min_retention FROM roottrail.partition_granularity"
            ).fetchall()
        )
        assert rows == {
            "trace_step": timedelta(days=365),
            "evidence_item": timedelta(days=365),
            "audit_event": timedelta(days=365),
        }
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute(
                "UPDATE roottrail.partition_granularity SET min_retention = interval '1 day'"
            )


def test_legal_cutoff_drops_old_audit_partitions_only(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    legal = datetime.now(UTC) - timedelta(days=366)
    with postgres.connect(DbRole.RETENTION) as conn:
        conn.execute(
            "SELECT roottrail.ensure_partitions('audit_event', %s, %s)",
            (legal - timedelta(days=62), legal),
        )
        dropped = conn.execute(
            "SELECT range_end FROM roottrail.drop_partitions_before('audit_event', %s)", (legal,)
        ).fetchall()
    assert dropped
    assert all(end <= legal for (end,) in dropped)
    with postgres.connect(DbRole.APP) as conn:
        row = conn.execute("SELECT count(*) FROM roottrail.audit_event").fetchone()
        assert row is not None
        assert row[0] >= 1


@pytest.mark.parametrize(("tool_calls", "accepted"), [(3, False), (4, True)])
def test_service_budget_needs_at_least_four_tool_calls(
    postgres: RoottrailPostgres, *, tool_calls: int, accepted: bool
) -> None:
    # Verifier reserve (3) + one main-phase call (roottrail_safety.budget).
    service_id = uuid.uuid4()
    insert = (
        "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
        "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Budget', 'chan', 30000, %s)"
    )
    params = (service_id, f"budget-{service_id.hex[:8]}", tool_calls)
    with postgres.connect(DbRole.APP) as conn:
        if accepted:
            conn.execute(insert, params)
        else:
            with pytest.raises(errors.CheckViolation):
                conn.execute(insert, params)


def test_app_cannot_run_partition_functions(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute("SELECT roottrail.drop_partitions_before('trace_step', now())")


@pytest.mark.parametrize("table", ["service", "audit_event", "alembic_version", "kill_switch"])
def test_auditor_cannot_read_unaudited_tables(postgres: RoottrailPostgres, table: str) -> None:
    # Revision 0018 (T186a) grants SELECT on the seven audited tables only; nothing implicit.
    with postgres.connect(DbRole.AUDITOR) as conn, pytest.raises(errors.InsufficientPrivilege):
        conn.execute(_q("SELECT 1 FROM {t}", "roottrail", table))


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("trace_step", "created_at"),
        ("evidence_item", "created_at"),
        ("rca_report", "created_at"),
        ("alert", "last_seen_at"),
    ],
)
def test_auditor_reads_audited_tables_only(
    postgres: RoottrailPostgres, table: str, column: str
) -> None:
    ident = sql.Identifier("roottrail", table)
    with postgres.connect(DbRole.AUDITOR) as conn:
        conn.execute(sql.SQL("SELECT 1 FROM {t} LIMIT 1").format(t=ident))
    for statement in (
        sql.SQL("DELETE FROM {t}").format(t=ident),
        sql.SQL("UPDATE {t} SET {c} = {c}").format(t=ident, c=sql.Identifier(column)),
        sql.SQL("INSERT INTO {t} DEFAULT VALUES").format(t=ident),
    ):
        with postgres.connect(DbRole.AUDITOR) as conn, pytest.raises(errors.InsufficientPrivilege):
            conn.execute(statement)


def test_global_kill_switch_row_is_seeded_and_kept(postgres: RoottrailPostgres) -> None:
    with postgres.connect(DbRole.APP) as conn:
        row = conn.execute(
            "SELECT active FROM roottrail.kill_switch WHERE scope = 'GLOBAL'"
        ).fetchone()
        assert row == (False,)
        with pytest.raises(errors.RaiseException, match="GLOBAL"):
            conn.execute("DELETE FROM roottrail.kill_switch WHERE scope = 'GLOBAL'")


def test_alert_dedup_scope(postgres: RoottrailPostgres) -> None:
    key = uuid.uuid4().hex * 2
    insert = (
        "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, name, "
        "severity, severity_rank, status, starts_at, first_received_at, last_seen_at, "
        "intake_disposition, dedup_open) VALUES (%s, %s, 'ALERTMANAGER', 'am', 'X', 'CRITICAL', "
        "1, 'FIRING', now(), now(), now(), 'NOT_ONBOARDED', %s)"
    )
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(insert, (uuid.uuid4(), key, True))
        with pytest.raises(errors.UniqueViolation):
            conn.execute(insert, (uuid.uuid4(), key, True))
        conn.execute("UPDATE roottrail.alert SET dedup_open = false WHERE alert_key = %s", (key,))
        conn.execute(insert, (uuid.uuid4(), key, True))


@pytest.mark.parametrize(
    ("statement", "params_kind"),
    [
        # A reason only with NOT_INVESTIGATED.
        (
            "INSERT INTO roottrail.investigation (id, service_id, status, not_investigated_reason, "
            "severity_rank, group_opened_at, first_alert_at) "
            "VALUES (%s, %s, 'QUEUED', 'CAPPED', 1, now(), now())",
            "investigation",
        ),
        # excluded_from_accuracy exactly when UNVERIFIED_*.
        (
            "INSERT INTO roottrail.investigation (id, service_id, status, verification_status, "
            "severity_rank, group_opened_at, first_alert_at) "
            "VALUES (%s, %s, 'RUNNING', 'UNVERIFIED_DEADLINE', 1, now(), now())",
            "investigation",
        ),
        # Credentials are never a connection_ref.
        (
            "INSERT INTO roottrail.service_data_source (id, service_id, kind, connector_type, "
            "connection_ref, scope) VALUES (%s, %s, 'METRICS', 'prometheus', "
            "'https://user:pw@prom', '{}')",
            "service",
        ),
        # Kind and connector type must match.
        (
            "INSERT INTO roottrail.service_data_source (id, service_id, kind, connector_type, "
            "connection_ref, scope) VALUES (%s, %s, 'LOGS', 'prometheus', 'prom', '{}')",
            "service",
        ),
    ],
)
def test_constraints_reject_invalid_rows(
    postgres: RoottrailPostgres,
    seeded: dict[str, uuid.UUID],
    statement: LiteralString,
    params_kind: str,
) -> None:
    del params_kind
    with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.CheckViolation):
        conn.execute(statement, (uuid.uuid4(), seeded["service"]))


async def test_app_connects_through_sqlalchemy_async(app_engine: AsyncEngine) -> None:
    async with app_engine.connect() as conn:
        version = (
            await conn.execute(text("SELECT version_num FROM roottrail.alembic_version"))
        ).scalar_one()
        role = (await conn.execute(text("SELECT current_user"))).scalar_one()
    assert version == head_revision()
    assert role == "roottrail_app"


def test_migrate_job_runs_against_the_database(
    postgres: RoottrailPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MIGRATOR_URL_ENV, postgres.url(DbRole.MIGRATOR))
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    settings = Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment
    assert MIGRATE_JOB.run(settings, argparse.Namespace()) == 0
    with postgres.connect(DbRole.APP) as conn:
        assert _version(conn) == head_revision()


def test_retention_purges_expired_callback_nonces(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    """Revision 0007a: `roottrail_retention` deletes nonces one day after `expires_at`."""
    expired, fresh = uuid.uuid4().hex, uuid.uuid4().hex
    now = datetime.now(UTC)
    with postgres.connect(DbRole.APP) as conn:
        for nonce, expires_at in ((expired, now - timedelta(days=2)), (fresh, now)):
            conn.execute(
                "INSERT INTO roottrail.callback_nonce (nonce, investigation_id, action, "
                "mattermost_user_id, expires_at) VALUES (%s, %s, 'ACKNOWLEDGE', 'mm-user', %s)",
                (nonce, seeded["investigation"], expires_at),
            )
    with postgres.connect(DbRole.RETENTION) as conn:
        deleted = conn.execute(
            "DELETE FROM roottrail.callback_nonce WHERE expires_at < now() - interval '1 day' "
            "AND nonce IN (%s, %s)",
            (expired, fresh),
        ).rowcount
        assert deleted == 1
        with pytest.raises(errors.InsufficientPrivilege):
            conn.execute("UPDATE roottrail.callback_nonce SET used_at = now(), used_by = 'x'")


def test_app_role_can_only_mark_a_nonce_used_once(
    postgres: RoottrailPostgres, seeded: dict[str, uuid.UUID]
) -> None:
    """Revision 0007b (security review L5): `roottrail_app` cannot delete nonces, may update only
    `used_at`/`used_by`, and a used nonce can never be changed (also not by the owner)."""
    nonce = uuid.uuid4().hex
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.callback_nonce (nonce, investigation_id, action, "
            "mattermost_user_id, expires_at) VALUES (%s, %s, 'ACKNOWLEDGE', 'mm-user', now())",
            (nonce, seeded["investigation"]),
        )
        assert (
            conn.execute(
                "UPDATE roottrail.callback_nonce SET used_at = now(), used_by = 'mm-user' "
                "WHERE nonce = %s AND used_at IS NULL",
                (nonce,),
            ).rowcount
            == 1
        )
    for statement in (
        "DELETE FROM roottrail.callback_nonce WHERE nonce = %s",
        "UPDATE roottrail.callback_nonce SET expires_at = now() WHERE nonce = %s",
        "UPDATE roottrail.callback_nonce SET mattermost_user_id = 'other' WHERE nonce = %s",
    ):
        with postgres.connect(DbRole.APP) as conn, pytest.raises(errors.InsufficientPrivilege):
            conn.execute(statement, (nonce,))
    for role in (DbRole.APP, DbRole.MIGRATOR):
        with postgres.connect(role) as conn, pytest.raises(errors.RaiseException):
            conn.execute(
                "UPDATE roottrail.callback_nonce SET used_at = NULL, used_by = NULL "
                "WHERE nonce = %s",
                (nonce,),
            )
