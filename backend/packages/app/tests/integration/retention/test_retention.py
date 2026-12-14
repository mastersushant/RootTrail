"""T178: the retention task through `roottrail-worker job retention --clock-offset` (test profile).

FR-026, FR-035, SC-011, research R16. The module runs on its own PostgreSQL container: the purge is
database-wide (it tombstones every old investigation and drops every old partition), so it must not
run against the session database the other tests share.

The partition drops are bounded by the *database* clock, whatever the job's clock says:
`roottrail.drop_partitions_before` refuses a cutoff later than `now() - min_retention` (365 days,
migrator-owned, revision 0004). A `--clock-offset` therefore shifts the row-wise purges, the
tombstones and the audit-days cutoff, while partitions are dropped only once they are older than
365 days by the database clock. So the trace and evidence rows of the purged investigation are
seeded in a partition 380 days old, and the audit events that must be dropped at "+7 y + 31 d" are
seeded 1,000 days old (kept at +366 d: 1,366 < 2,557 days; dropped at +2,588 d).

Phase 1 (+366 d): the investigation's trace, evidence, grade, RCA, hypotheses, citations,
deliveries, similar-incident links and alerts are purged; the investigation is a `PURGED`
tombstone that keeps its ids, timestamps, outcome and KPI fields; the graded benchmark case loses
its evidence fixture and becomes `LABEL_ONLY`; memory entries, KPI snapshots (written before the
purge) and every audit event are kept, without content; expired callback nonces and completed
worker calls are deleted; the audit chain verifies.

Phase 2 (+7 y + 31 d): the old audit partition is dropped after a `RETENTION_PURGE` anchor event
recording its range, row count and last hash, and the remaining chain verifies from that anchor.

Start-up rejects `roottrail.retention.audit-days` below 365, and `--clock-offset` is refused
outside the local and test profiles.
"""

import asyncio
import json
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_app.config import Settings
from roottrail_app.config.safety_config_validator import SafetyConfigError
from roottrail_app.jobs import JOBS
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres, selector_event_loop_factory
from roottrail_app.worker.runtime import WorkerRuntime
from roottrail_app.worker_main import build_parser, main, run_job
from roottrail_domain.model import AuditAction, Role
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    AuditEvent,
    AuditEvents,
    AuditEventStore,
    ChainVerifier,
    KillSwitchAudit,
    TraceRetentionPurger,
)
from roottrail_safety.trace.chain_building import build_audit_event

pytestmark = pytest.mark.integration

CANARY = "CANARY-ROOT-CAUSE-7f3a"
OLD_TRACE_AGE = timedelta(days=380)
OLD_AUDIT_AGE = timedelta(days=1000)
OLD_AUDIT_EVENTS = 3
HASH = "a" * 64


@dataclass(frozen=True, slots=True)
class World:
    service: uuid.UUID
    investigation: uuid.UUID
    memory_entry: uuid.UUID
    case: uuid.UUID
    standalone_alert: uuid.UUID
    old_audit_hashes: tuple[str, ...]
    old_audit_partition: str
    seeded_at: datetime


def _insert(conn: psycopg.Connection[Any], table: str, values: dict[str, Any]) -> None:
    conn.execute(
        sql.SQL("INSERT INTO {t} ({c}) VALUES ({v})").format(
            t=sql.Identifier("roottrail", table),
            c=sql.SQL(", ").join(sql.Identifier(c) for c in values),
            v=sql.SQL(", ").join(sql.Placeholder() for _ in values),
        ),
        tuple(values.values()),
    )


def _count(conn: psycopg.Connection[Any], query: LiteralString, *params: Any) -> int:
    row = conn.execute(query, params).fetchone()
    assert row is not None
    return int(row[0])


def _audit_row(event: AuditEvent) -> dict[str, Any]:
    data = event.model_dump()
    data["action"] = event.action.value
    data["actor_role"] = event.actor_role.value if event.actor_role else None
    data["classification"] = None
    for key in ("before", "after"):
        value = data[key]
        data[key] = None if value is None else json.dumps(value, sort_keys=True)
    return data


def _seed_audit(
    conn: psycopg.Connection[Any],
    scrubber: PipelineRedactor,
    at: datetime,
    count: int,
    prev: str | None,
) -> list[str]:
    """`count` chained kill-switch events from `at` on (written directly: the store stamps the
    database clock, and these must be old)."""
    hashes: list[str] = []
    for index in range(count):
        before = KillSwitchAudit(scope="GLOBAL", active=index % 2 == 1)
        after = KillSwitchAudit(scope="GLOBAL", active=index % 2 == 0, reason="drill")
        event = build_audit_event(
            AuditEvents.kill_switch_activated("ops", Role.OPERATOR, before, after),
            last_hash=prev,
            occurred_at=at + timedelta(minutes=index),
            scrubber=scrubber,
        )
        row = _audit_row(event)
        conn.execute(
            "INSERT INTO roottrail.audit_event (id, occurred_at, actor, actor_role, action, "
            "target_type, target_id, before, after, investigation_id, classification, approved, "
            "prev_hash, hash) VALUES (%(id)s, %(occurred_at)s, %(actor)s, %(actor_role)s, "
            "%(action)s, %(target_type)s, %(target_id)s, %(before)s::jsonb, %(after)s::jsonb, "
            "%(investigation_id)s, %(classification)s, %(approved)s, %(prev_hash)s, %(hash)s)",
            row,
        )
        prev = event.hash
        hashes.append(event.hash)
    return hashes


def _seed(postgres: RoottrailPostgres, scrubber: PipelineRedactor) -> World:
    now = datetime.now(UTC)
    old_trace = now - OLD_TRACE_AGE
    old_audit = now - OLD_AUDIT_AGE
    service = uuid.uuid4()
    investigation = uuid.uuid4()
    memory_entry = uuid.uuid4()
    case = uuid.uuid4()
    hypothesis = uuid.uuid4()
    evidence = uuid.uuid4()
    standalone_alert = uuid.uuid4()
    with postgres.connect() as conn:  # superuser: old partitions and backdated rows
        assert _count(conn, "SELECT count(*) FROM roottrail.audit_event") == 0
        for table, at in (
            ("trace_step", old_trace),
            ("evidence_item", old_trace),
            ("audit_event", old_audit),
        ):
            conn.execute(
                "SELECT roottrail.ensure_partitions(%s, %s, %s)",
                (table, at - timedelta(days=1), at + timedelta(days=1)),
            )
        old_hashes = _seed_audit(conn, scrubber, old_audit, OLD_AUDIT_EVENTS, None)
        _seed_audit(conn, scrubber, now - timedelta(minutes=5), 1, old_hashes[-1])
        partition = conn.execute(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'audit_event' "
            "ORDER BY c.relname LIMIT 1"
        ).fetchone()
        assert partition is not None

        _insert(
            conn,
            "service",
            {
                "id": service,
                "key": f"ret-{service.hex[:8]}",
                "display_name": "Retention",
                "shadow_channel_ref": "chan",
                "budget_max_tokens": 30000,
                "budget_max_tool_calls": 10,
            },
        )
        _insert(
            conn,
            "investigation",
            {
                "id": investigation,
                "service_id": service,
                "status": "COMPLETED",
                "outcome": "RCA",
                "verification_status": "VERIFIED",
                "severity_rank": 1,
                "group_opened_at": now - timedelta(hours=3),
                "first_alert_at": now - timedelta(hours=3),
                "queued_at": now - timedelta(hours=3),
                "started_at": now - timedelta(hours=3),
                "completed_at": now - timedelta(hours=2),
                "acknowledged_at": now - timedelta(hours=2, minutes=30),
                "ack_source": "MATTERMOST_ACKNOWLEDGE",
                "acknowledged_by": "alice",
                "resolver": "alice",
                "limitations": json.dumps([{"source": "logs", "impact": CANARY}]),
                "budget_snapshot": json.dumps({"maxTokens": 30000}),
                "usage": json.dumps({"toolCalls": 3, "costUnits": "1.5"}),
            },
        )
        _insert(
            conn,
            "alert",
            {
                "id": uuid.uuid4(),
                "alert_key": uuid.uuid4().hex * 2,
                "source_type": "ALERTMANAGER",
                "source_instance": "am",
                "investigation_id": investigation,
                "service_id": service,
                "name": "HighErrorRate",
                "severity": "CRITICAL",
                "severity_rank": 1,
                "annotations": json.dumps({"summary": CANARY}),
                "status": "FIRING",
                "starts_at": now - timedelta(hours=3),
                "first_received_at": now - timedelta(hours=3),
                "last_seen_at": now - timedelta(hours=3),
                "membership": "PRIMARY",
                "intake_disposition": "INVESTIGATED",
            },
        )
        _insert(
            conn,
            "alert",
            {
                "id": standalone_alert,
                "alert_key": uuid.uuid4().hex * 2,
                "source_type": "ALERTMANAGER",
                "source_instance": "am",
                "name": "Unrouted",
                "severity": "WARNING",
                "severity_rank": 3,
                "status": "FIRING",
                "starts_at": now - timedelta(hours=3),
                "first_received_at": now - timedelta(hours=3),
                "last_seen_at": now - timedelta(hours=3),
                "intake_disposition": "NOT_ONBOARDED",
            },
        )
        _insert(
            conn,
            "rca_report",
            {
                "investigation_id": investigation,
                "version": 1,
                "outcome": "RCA",
                "rendered_markdown": CANARY,
                "rendered_json": json.dumps({"summary": CANARY}),
            },
        )
        _insert(
            conn,
            "hypothesis",
            {
                "id": hypothesis,
                "investigation_id": investigation,
                "rca_version": 1,
                "rank": 1,
                "claim": CANARY,
                "category": "DEPLOY",
                "score_raw": 0.8,
                "score_adjusted": 0.8,
                "confidence_band": "HIGH",
                "verifier_verdict": "SUPPORTED",
            },
        )
        _insert(
            conn,
            "hypothesis_citation",
            {"hypothesis_id": hypothesis, "evidence_id": evidence, "role": "SUPPORTS"},
        )
        _insert(
            conn,
            "delivery_attempt",
            {
                "id": uuid.uuid4(),
                "investigation_id": investigation,
                "rca_version": 1,
                "channel_type": "MATTERMOST",
                "channel_ref": "chan",
                "posting_mode_at_delivery": "SHADOW",
                "attempt_no": 1,
                "status": "DELIVERED",
                "external_post_id": "post",
                "delivered_at": now - timedelta(hours=2),
            },
        )
        _insert(
            conn,
            "grade",
            {
                "id": uuid.uuid4(),
                "investigation_id": investigation,
                "verdict": "WRONG",
                "actual_root_cause": CANARY,
                "actual_category": "CAPACITY",
                "grader": "alice",
                "channel": "WEB",
            },
        )
        batch = conn.execute(
            "SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN'"
        ).fetchone()
        assert batch is not None
        _insert(
            conn,
            "incident_memory_entry",
            {
                "id": memory_entry,
                "provenance": "GRADED_INVESTIGATION",
                "investigation_id": investigation,
                "service_id": service,
                "occurred_at": now - timedelta(hours=3),
                "root_cause": "disk full",
                "grade_verdict": "WRONG",
                "promotion_batch_id": batch[0],
            },
        )
        _insert(
            conn,
            "similar_incident_link",
            {
                "investigation_id": investigation,
                "rca_version": 1,
                "memory_entry_id": memory_entry,
                "similarity": 0.9,
                "disposition": "NOT_ASSESSED",
            },
        )
        _insert(
            conn,
            "benchmark_case",
            {
                "id": case,
                "origin": "GRADED_INVESTIGATION",
                "investigation_id": investigation,
                "service_key": "checkout",
                "alert_fixture": json.dumps({"name": "HighErrorRate"}),
                "evidence_fixture": json.dumps({"E1": CANARY}),
                "replayability": "REPLAYABLE",
                "label_root_cause": "disk full",
                "label_category": "CAPACITY",
            },
        )
        _insert(
            conn,
            "callback_nonce",
            {
                "nonce": uuid.uuid4().hex,
                "investigation_id": investigation,
                "action": "ACKNOWLEDGE",
                "mattermost_user_id": "u" * 26,
                "expires_at": now + timedelta(hours=1),
            },
        )
        _insert(
            conn,
            "worker_call",
            {
                "id": uuid.uuid4(),
                "kind": "MCP_TOOL_CALL",
                "status": "SUCCEEDED",
                "requested_by": "alice",
                "service_id": service,
                "tool": "query_metrics",
                "request": json.dumps({}),
                "result": json.dumps({"rows": CANARY}),
                "created_at": now - timedelta(hours=2),
                "deadline_at": now - timedelta(hours=1),
                "started_at": now - timedelta(hours=2),
                "completed_at": now - timedelta(minutes=90),
                "lease_owner": "worker-1",
            },
        )
        _insert(
            conn,
            "trace_step",
            {
                "investigation_id": investigation,
                "seq": 1,
                "created_at": old_trace,
                "phase": "CONTEXT",
                "type": "NOTE",
                "actor": "system",
                "content": json.dumps({"note": CANARY}),
                "hash": HASH,
            },
        )
        _insert(
            conn,
            "evidence_item",
            {
                "id": evidence,
                "investigation_id": investigation,
                "label": "E1",
                "source_kind": "METRICS",
                "query": json.dumps({"q": "up"}),
                "status": "OK",
                "result_body": CANARY,
                "result_sha256": HASH,
                "created_at": old_trace,
            },
        )
    return World(
        service=service,
        investigation=investigation,
        memory_entry=memory_entry,
        case=case,
        standalone_alert=standalone_alert,
        old_audit_hashes=tuple(old_hashes),
        old_audit_partition=str(partition[0]),
        seeded_at=now,
    )


@pytest.fixture(scope="module")
def database() -> Iterator[RoottrailPostgres]:
    """Its own container: the purge is database-wide (see the module docstring)."""
    with RoottrailPostgres() as db:
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(db.migrate).result()
        yield db


@pytest.fixture
def worker_env(
    database: RoottrailPostgres, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> PipelineRedactor:
    key = tmp_path / "redaction-hmac"
    key.write_bytes(b"k" * 32)
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    monkeypatch.setenv("ROOTTRAIL__DB__URL", database.url(DbRole.APP))
    monkeypatch.setenv("ROOTTRAIL__DB__RETENTION_URL", database.url(DbRole.RETENTION))
    monkeypatch.setenv("ROOTTRAIL__REDACTION__HMAC_KEY_FILE", str(key))
    monkeypatch.delenv("ROOTTRAIL__RETENTION__AUDIT_DAYS", raising=False)
    return PipelineRedactor(HmacPseudonymiser(b"k" * 32))


def _verify_chain(database: RoottrailPostgres) -> None:
    async def verify() -> None:
        engine = database.engine(DbRole.RETENTION)
        try:
            async with engine.connect() as conn, AsyncSession(conn) as session:
                report = await TraceRetentionPurger.verify_audit_chain(session)
                assert report.ok, report.problems
                assert report.checked > 0
        finally:
            await engine.dispose()

    asyncio.run(verify(), loop_factory=selector_event_loop_factory())


def _verify_from_anchor(database: RoottrailPostgres, since: datetime, anchor: str) -> int:
    async def verify() -> int:
        engine = database.engine(DbRole.RETENTION)
        try:
            async with engine.connect() as conn, AsyncSession(conn) as session:
                events = await AuditEventStore.load_chain(session, since)
                report = ChainVerifier.verify_audit(events, anchor=anchor)
                assert report.ok, report.problems
                return len(events)
        finally:
            await engine.dispose()

    return asyncio.run(verify(), loop_factory=selector_event_loop_factory())


def test_retention_purges_after_one_year_and_audit_after_audit_days(
    database: RoottrailPostgres, worker_env: PipelineRedactor
) -> None:
    world = _seed(database, worker_env)
    with database.connect() as conn:
        audit_before = _count(
            conn, "SELECT count(*) FROM roottrail.audit_event WHERE action <> 'RETENTION_PURGE'"
        )

    # --- Phase 1: +366 days ----------------------------------------------------------------
    assert main(["job", "retention", "--clock-offset", "+366d"]) == 0

    with database.connect() as conn:
        inv = conn.execute(
            "SELECT status, purged_at, outcome, completed_at, acknowledged_at, ack_source, usage, "
            "resolver, acknowledged_by, limitations, budget_snapshot, service_id "
            "FROM roottrail.investigation WHERE id = %s",
            (world.investigation,),
        ).fetchone()
        assert inv is not None
        status, purged_at, outcome, completed_at, ack_at, ack_source, usage, *rest = inv
        resolver, acknowledged_by, limitations, budget_snapshot, service_id = rest
        assert status == "PURGED"
        assert purged_at is not None
        assert purged_at > world.seeded_at + timedelta(days=365)  # the job's (shifted) clock
        assert (outcome, ack_source, service_id) == ("RCA", "MATTERMOST_ACKNOWLEDGE", world.service)
        assert completed_at is not None
        assert ack_at is not None
        assert usage == {"toolCalls": 3, "costUnits": "1.5"}  # KPI fields are kept
        assert (resolver, acknowledged_by, budget_snapshot) == (None, None, None)
        assert limitations == []

        for query in (
            "SELECT count(*) FROM roottrail.rca_report WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.hypothesis WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.delivery_attempt WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.grade WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.similar_incident_link WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.alert WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.trace_step WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.evidence_item WHERE investigation_id = %s",
            "SELECT count(*) FROM roottrail.callback_nonce WHERE investigation_id = %s",
        ):
            assert _count(conn, query, world.investigation) == 0, query
        assert _count(conn, "SELECT count(*) FROM roottrail.hypothesis_citation") == 0
        assert (
            _count(
                conn, "SELECT count(*) FROM roottrail.alert WHERE id = %s", world.standalone_alert
            )
            == 0
        )
        assert _count(conn, "SELECT count(*) FROM roottrail.worker_call") == 0

        case = conn.execute(
            "SELECT evidence_fixture, replayability, label_root_cause, alert_fixture "
            "FROM roottrail.benchmark_case WHERE id = %s",
            (world.case,),
        ).fetchone()
        assert case == (None, "LABEL_ONLY", "disk full", {"name": "HighErrorRate"})
        assert (
            _count(
                conn,
                "SELECT count(*) FROM roottrail.incident_memory_entry WHERE id = %s",
                world.memory_entry,
            )
            == 1
        )
        # KPI snapshots are written before the purge and kept (R16).
        month = world.seeded_at.date().replace(day=1)
        assert (
            _count(
                conn,
                "SELECT count(*) FROM roottrail.kpi_snapshot WHERE period = %s "
                "AND service_id IS NULL",
                month,
            )
            == 1
        )

        # Audit events are all kept (only RETENTION_PURGE records were added), without content.
        assert (
            _count(
                conn,
                "SELECT count(*) FROM roottrail.audit_event WHERE action <> 'RETENTION_PURGE'",
            )
            == audit_before
        )
        purges = dict(
            conn.execute(
                "SELECT target_id, (after ->> 'row_count')::int FROM roottrail.audit_event "
                "WHERE action = 'RETENTION_PURGE'"
            ).fetchall()
        )
        assert purges.get("trace_step") == 1
        assert purges.get("evidence_item") == 1
        assert purges.get("investigation") == 1
        assert purges.get("grade") == 1
        assert "audit_event" not in purges
        assert (
            _count(
                conn,
                "SELECT count(*) FROM roottrail.audit_event WHERE before::text LIKE %s "
                "OR after::text LIKE %s",
                f"%{CANARY}%",
                f"%{CANARY}%",
            )
            == 0
        )
    _verify_chain(database)

    # --- Phase 2: +7 years + 31 days --------------------------------------------------------
    assert main(["job", "retention", "--clock-offset", "+7y+31d"]) == 0

    with database.connect() as conn:
        assert conn.execute(
            "SELECT to_regclass(%s)", (f"roottrail.{world.old_audit_partition}",)
        ).fetchone() == (None,)
        assert (
            _count(
                conn,
                "SELECT count(*) FROM roottrail.audit_event WHERE hash = ANY(%s)",
                list(world.old_audit_hashes),
            )
            == 0
        )
        anchor = conn.execute(
            "SELECT after FROM roottrail.audit_event WHERE action = %s AND target_id = "
            "'audit_event' ORDER BY occurred_at DESC, id DESC LIMIT 1",
            (AuditAction.RETENTION_PURGE.value,),
        ).fetchone()
        assert anchor is not None
        after: dict[str, Any] = anchor[0]
        assert after["row_count"] == OLD_AUDIT_EVENTS
        assert after["last_hash"] == world.old_audit_hashes[-1]
        range_end = datetime.fromisoformat(after["range_end"])
        # The current month is younger than the database's 365-day floor: it is kept.
        assert (
            _count(
                conn,
                "SELECT count(*) FROM roottrail.audit_event WHERE occurred_at >= %s",
                world.seeded_at - timedelta(minutes=10),
            )
            > 0
        )
        # The memory entry, the tombstone and the KPI snapshots outlive the audit drop too.
        assert (
            _count(
                conn,
                "SELECT count(*) FROM roottrail.investigation WHERE id = %s AND status = 'PURGED'",
                world.investigation,
            )
            == 1
        )
        assert _count(conn, "SELECT count(*) FROM roottrail.kpi_snapshot") >= 1

    assert _verify_from_anchor(database, range_end, world.old_audit_hashes[-1]) > 0
    _verify_chain(database)

    # A second run with nothing left to drop changes nothing and still verifies.
    assert main(["job", "retention", "--clock-offset", "+7y+31d"]) == 0
    _verify_chain(database)


def test_startup_rejects_audit_days_below_365(
    worker_env: PipelineRedactor, monkeypatch: pytest.MonkeyPatch
) -> None:
    del worker_env
    monkeypatch.setenv("ROOTTRAIL__RETENTION__AUDIT_DAYS", "364")
    settings = Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment
    with pytest.raises(SafetyConfigError, match="audit-days"):
        WorkerRuntime.build(settings)
    assert main(["job", "retention"]) != 0
    with pytest.raises(ValueError, match="365"):
        TraceRetentionPurger.validate_audit_retention(timedelta(days=364))


def test_clock_offset_is_refused_outside_local_and_test(
    capsys: pytest.CaptureFixture[str],
) -> None:
    job = JOBS["retention"]
    assert job.dev_only_options == ("clock_offset",)
    args = build_parser(JOBS).parse_args(["job", "retention", "--clock-offset", "+366d"])
    assert args.clock_offset == timedelta(days=366)
    pilot = Settings.model_validate({"ROOTTRAIL_PROFILE": "pilot"})
    assert run_job(job, pilot, args) == 2
    assert "only allowed" in capsys.readouterr().err
