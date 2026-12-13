"""T175d: revision 0015 adds `BENCHMARK_GATE_WAIVER_APPROVED` to `audit_event.action`.

On its own database (it downgrades): 0014 refuses the action, 0015 accepts it; the downgrade
restores the previous list while no such event exists and refuses once one does (audit events are
append-only). The action list matching the domain enum is test_schema_enums. Needs Docker.
"""

import hashlib
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from alembic import command
from psycopg import errors

from roottrail_app.jobs.migrate import alembic_config
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres

pytestmark = pytest.mark.integration

ACTION = "BENCHMARK_GATE_WAIVER_APPROVED"


@pytest.fixture(scope="module")
def database() -> Iterator[RoottrailPostgres]:
    with RoottrailPostgres() as db:
        db.migrate("0014")
        yield db


def _actions(db: RoottrailPostgres) -> set[str]:
    with db.connect() as conn:
        (definition,) = conn.execute(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'roottrail.audit_event'::regclass "
            "AND conname = 'audit_event_action_check'"
        ).fetchone() or ("",)
    return set(re.findall(r"'([A-Z_]+)'::text", str(definition)))


def _append(db: RoottrailPostgres) -> None:
    with db.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.audit_event (id, occurred_at, actor, action, target_type, "
            "target_id, hash) VALUES (%s, %s, 'tina', %s, 'benchmark_run', %s, %s)",
            (
                uuid.uuid4(),
                datetime.now(UTC),
                ACTION,
                str(uuid.uuid4()),
                hashlib.sha256(b"event").hexdigest(),
            ),
        )


def _downgrade(db: RoottrailPostgres) -> None:
    command.downgrade(alembic_config(db.url(DbRole.MIGRATOR)), "0014")


def test_upgrade_adds_the_action_and_downgrade_restores_the_list(
    database: RoottrailPostgres,
) -> None:
    before = _actions(database)
    assert ACTION not in before
    assert len(before) == 20
    with pytest.raises(errors.CheckViolation):
        _append(database)

    database.migrate("0015")
    assert _actions(database) == before | {ACTION}

    _downgrade(database)  # no such event yet
    assert _actions(database) == before

    database.migrate("0015")
    _append(database)
    with pytest.raises(Exception, match="cannot be downgraded"):
        _downgrade(database)
    assert _actions(database) == before | {ACTION}
