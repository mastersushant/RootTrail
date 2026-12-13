"""T166a: the memory promotion gate against Postgres, with a stub suite runner (FR-042, US6-5, R22).

- closing the `OPEN` batch moves it to `EVALUATING` and opens a new one; an empty batch is
  `PROMOTED` without a run;
- no regression: batch `PROMOTED`, entries `ACTIVE` with `promoted_at`, every older live entry of
  the same investigation `SUPERSEDED` (not only the one `supersedes_entry_id` names);
- a drop beyond `roottrail.memory.promotion.tolerance`: batch and entries `REJECTED`, the report
  holds the per-metric deltas; a drop within it still promotes;
- a failed (halted) run promotes nothing and moves the entries to the new open batch; so does a
  stale `EVALUATING` batch found by the worker's bookkeeping;
- entries still without an embedding are embedded before the run;
- waiver approvals (`POST /api/v1/admin/memory-batches/{id}/waiver-approvals`): 403 outside the
  approver groups and for AUDITOR, 422 on a batch that is not `REJECTED`, the first approval keeps
  the batch `REJECTED`, 409 for the same user or group, the other group's approval by a different
  user promotes it;
- every decision writes exactly one `MEMORY_PROMOTION_DECIDED` audit event, without memory content.

The stub runner writes the paired `benchmark_run` rows (revision 0014) like the real one.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final, LiteralString

import httpx
import psycopg
import psycopg.rows
import psycopg.types.json
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.admin.memory_batches import build_memory_batches
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import OffsetClock, SystemClock
from roottrail_domain.dual_approval import ApproverGroups
from roottrail_domain.model import (
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    PromotionBatchStatus,
)
from roottrail_knowledge.benchmark.memory_promotion_service import (
    MemoryPromotionService,
    PromotionDecision,
)
from roottrail_knowledge.benchmark.ports import BenchmarkRunRecord
from roottrail_knowledge.memory import MemoryEmbeddingTask
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

REDACTOR: Final = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
TECH: Final = "tech-lead"
PRODUCT: Final = "product-lead"
GOOD: Final = {"top1": 0.6, "top3": 0.8, "citationValidity": 0.95, "injectionPassRate": 1.0}
DIMENSIONS: Final = 1024
VECTOR: Final = "[" + ",".join(["0.5"] * DIMENSIONS) + "]"
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)


# --- stub suite runner ------------------------------------------------------------------------


class StubRunner:
    """`MemoryPromotionSuiteRunner` writing a COMPLETED/FAILED candidate and baseline run."""

    def __init__(
        self,
        postgres: RoottrailPostgres,
        candidate: Mapping[str, float | None] | None = None,
        *,
        status: BenchmarkRunStatus = BenchmarkRunStatus.COMPLETED,
        baseline: Mapping[str, float | None] | None = None,
    ) -> None:
        self._postgres = postgres
        self._candidate = dict(candidate if candidate is not None else GOOD)
        self._baseline = dict(baseline if baseline is not None else GOOD)
        self._status = status
        self.calls: list[uuid.UUID] = []
        self.pending_seen: list[int] = []

    def _insert(
        self,
        conn: psycopg.Connection[Any],
        batch_id: uuid.UUID,
        scope: BenchmarkMemoryScope,
        metrics: Mapping[str, float | None],
        baseline_id: uuid.UUID | None,
    ) -> uuid.UUID:
        run_id = uuid.uuid4()
        failed = self._status is BenchmarkRunStatus.FAILED
        conn.execute(
            "INSERT INTO roottrail.benchmark_run (id, suite, release_version, "
            "model_routing_version, memory_scope, memory_promotion_batch_id, status, "
            "failure_reason, finished_at, metrics, baseline_run_id) "
            "VALUES (%s, 'MEMORY_PROMOTION', '1.0.0', 'routing-1', %s, %s, %s, %s, now(), %s, %s)",
            (
                run_id,
                scope.value,
                batch_id,
                self._status.value,
                "KILL_SWITCH" if failed else None,
                psycopg.types.json.Jsonb({} if failed else dict(metrics)),
                baseline_id,
            ),
        )
        return run_id

    async def run_memory_promotion(self, batch_id: uuid.UUID) -> BenchmarkRunRecord:
        self.calls.append(batch_id)
        with self._postgres.connect(DbRole.APP) as conn:
            row = conn.execute(
                "SELECT count(*) FROM roottrail.incident_memory_entry "
                "WHERE promotion_batch_id = %s AND embedding IS NULL "
                "AND provenance = 'GRADED_INVESTIGATION'",
                (batch_id,),
            ).fetchone()
            self.pending_seen.append(int(row[0]) if row else -1)
            baseline_id = self._insert(
                conn, batch_id, BenchmarkMemoryScope.ACTIVE, self._baseline, None
            )
            run_id = self._insert(
                conn,
                batch_id,
                BenchmarkMemoryScope.ACTIVE_PLUS_BATCH,
                self._candidate,
                baseline_id,
            )
        failed = self._status is BenchmarkRunStatus.FAILED
        baseline = BenchmarkRunRecord(
            id=baseline_id,
            suite=BenchmarkSuite.MEMORY_PROMOTION,
            status=self._status,
            release_version="1.0.0",
            model_routing_version="routing-1",
            memory_scope=BenchmarkMemoryScope.ACTIVE,
            memory_promotion_batch_id=batch_id,
            metrics={} if failed else self._baseline,
        )
        return BenchmarkRunRecord(
            id=run_id,
            suite=BenchmarkSuite.MEMORY_PROMOTION,
            status=self._status,
            release_version="1.0.0",
            model_routing_version="routing-1",
            memory_scope=BenchmarkMemoryScope.ACTIVE_PLUS_BATCH,
            memory_promotion_batch_id=batch_id,
            metrics={} if failed else self._candidate,
            baseline_run_id=baseline_id,
            failure_reason="KILL_SWITCH" if failed else None,
            baseline=baseline,
        )


class BrokenRunner:
    async def run_memory_promotion(self, batch_id: uuid.UUID) -> BenchmarkRunRecord:
        del batch_id
        msg = "replay crashed"
        raise RuntimeError(msg)


class FakeEmbedder:
    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        del timeout_s
        return EmbeddingReply(
            vectors=tuple(tuple([0.25] * DIMENSIONS) for _ in texts),
            usage=TokenUsage(input_tokens=1),
            profile="embedder",
            model_name="bge-m3",
            latency_s=0.01,
        )


class NoKillSwitch:
    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        del service_id
        return False


# --- seeding ----------------------------------------------------------------------------------


def _rows(postgres: RoottrailPostgres, sql: LiteralString, *params: Any) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)
        return list(cur.fetchall())


def open_batch(postgres: RoottrailPostgres) -> uuid.UUID:
    (row,) = _rows(postgres, "SELECT id FROM roottrail.memory_promotion_batch WHERE status='OPEN'")
    return row["id"]


def batch(postgres: RoottrailPostgres, batch_id: uuid.UUID) -> dict[str, Any]:
    (row,) = _rows(
        postgres, "SELECT * FROM roottrail.memory_promotion_batch WHERE id = %s", batch_id
    )
    return row


def entry(postgres: RoottrailPostgres, entry_id: uuid.UUID) -> dict[str, Any]:
    (row,) = _rows(
        postgres,
        "SELECT id, status, promoted_at, promotion_batch_id, embedding IS NOT NULL AS embedded "
        "FROM roottrail.incident_memory_entry WHERE id = %s",
        entry_id,
    )
    return row


def decisions(postgres: RoottrailPostgres, batch_id: uuid.UUID) -> list[dict[str, Any]]:
    return _rows(
        postgres,
        "SELECT actor, after FROM roottrail.audit_event WHERE action = 'MEMORY_PROMOTION_DECIDED' "
        "AND target_type = 'memory_promotion_batch' AND target_id = %s ORDER BY occurred_at, id",
        str(batch_id),
    )


def seed_investigation(postgres: RoottrailPostgres) -> tuple[uuid.UUID, uuid.UUID]:
    """A service and one COMPLETED investigation (never left RUNNING or QUEUED)."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Mem', 'chan', 30000, 40)",
            (service_id, f"mp-{service_id.hex[:8]}"),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
            "verification_status, severity_rank, group_opened_at, first_alert_at, completed_at) "
            "VALUES (%s, %s, 'COMPLETED', 'RCA', 'VERIFIED', 1, %s, %s, %s)",
            (investigation_id, service_id, now, now, now),
        )
    return investigation_id, service_id


def add_entry(
    postgres: RoottrailPostgres,
    investigation_id: uuid.UUID,
    service_id: uuid.UUID,
    *,
    graded: bool = True,
    embedded: bool = True,
    supersedes: uuid.UUID | None = None,
    created_at: datetime | None = None,
) -> uuid.UUID:
    """A PENDING entry in the OPEN batch (as `MemoryWriter` writes it)."""
    entry_id = uuid.uuid4()
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.incident_memory_entry (id, provenance, investigation_status, "
            "outcome, investigation_id, service_id, occurred_at, root_cause, signature_text, "
            "embedding, embedding_model, grade_verdict, promotion_batch_id, supersedes_entry_id, "
            "created_at) VALUES (%s, %s, 'COMPLETED', 'RCA', %s, %s, now(), %s, 'signature', "
            "CAST(%s AS vector), %s, %s, "
            "(SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN'), %s, %s)",
            (
                entry_id,
                "GRADED_INVESTIGATION" if graded else "INVESTIGATION_OUTCOME",
                investigation_id,
                service_id,
                "Expired certificate" if graded else None,
                VECTOR if embedded else None,
                "bge-m3" if embedded else None,
                "WRONG" if graded else None,
                supersedes,
                created_at or datetime.now(UTC),
            ),
        )
    return entry_id


def make_active(postgres: RoottrailPostgres, *entry_ids: uuid.UUID) -> None:
    """Older data: entries made ACTIVE directly (e.g. two live entries of one investigation)."""
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "UPDATE roottrail.incident_memory_entry SET status = 'ACTIVE', promoted_at = now() "
            "WHERE id = ANY(%s)",
            (list(entry_ids),),
        )


# --- fixtures ---------------------------------------------------------------------------------


def make_service(
    engine: AsyncEngine, *, tolerance: str = "0.0", offset: timedelta | None = None
) -> MemoryPromotionService:
    return MemoryPromotionService(
        engine,
        OffsetClock(offset) if offset is not None else SystemClock(),
        REDACTOR,
        tolerance=Decimal(tolerance),
        approvers=ApproverGroups((TECH, PRODUCT)),
        redactor=REDACTOR,
    )


@pytest.fixture
async def promotion(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> AsyncIterator[MemoryPromotionService]:
    """A service, after leftovers of earlier tests were cleared (any EVALUATING batch failed,
    the OPEN batch promoted), so each test starts with an empty OPEN batch.

    At teardown every PENDING graded entry still without an embedding is embedded (fake vectors)
    and promoted, so no later test's worker tries to embed it: a worker whose model never answers
    (the kill-switch latency test) would otherwise hang on that call at shutdown."""
    service = make_service(app_engine)
    await _settle(service, postgres)
    yield service
    task = MemoryEmbeddingTask(
        app_engine, FakeEmbedder(), SystemClock(), kill_switch=NoKillSwitch(), scanner=REDACTOR
    )
    await _settle(service, postgres, task)


async def _settle(
    service: MemoryPromotionService,
    postgres: RoottrailPostgres,
    embedder: MemoryEmbeddingTask | None = None,
) -> None:
    for row in _rows(
        postgres, "SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'EVALUATING'"
    ):
        await service.fail(row["id"], "test reset")
    await service.run_scheduled(StubRunner(postgres), embedder)


class Api:
    def __init__(self, client: httpx.AsyncClient, store: InMemorySessionStore) -> None:
        self.client = client
        self.store = store
        self.csrf: dict[str, str] = {}

    async def login(self, *groups: str, subject: str) -> None:
        created = await self.store.create_session(
            Identity(subject=subject, display_name=subject.title(), groups=tuple(groups)), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf = {CSRF_HEADER: created.csrf_token}

    async def approve(self, batch_id: uuid.UUID, *groups: str, subject: str) -> httpx.Response:
        await self.login(*groups, subject=subject)
        return await self.client.post(
            f"/api/v1/admin/memory-batches/{batch_id}/waiver-approvals",
            json={"reason": "Regression explained by one mislabelled case"},
            headers=self.csrf,
        )


@pytest.fixture
async def api(app_engine: AsyncEngine, promotion: MemoryPromotionService) -> AsyncIterator[Api]:
    del promotion  # the reset
    settings = Settings.model_validate(
        {"ROOTTRAIL_PROFILE": "test", "benchmark": {"waiver": {"approver_groups": [TECH, PRODUCT]}}}
    )
    store = InMemorySessionStore(LIFETIMES)
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=GroupServiceAccessPolicy(app_engine, platform_operator_group="platform"),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
            waiver_approver_groups=frozenset({TECH, PRODUCT}),
        ),
        health=HealthRegistry(),
        memory_batches=build_memory_batches(settings, app_engine, REDACTOR),
    )
    app = create_app(resources)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
    ) as client:
        yield Api(client, store)


# --- the cycle --------------------------------------------------------------------------------


async def test_closing_opens_a_new_batch_and_an_empty_batch_is_promoted_without_a_run(
    promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    first = open_batch(postgres)
    runner = StubRunner(postgres)
    outcome = await promotion.run_scheduled(runner)
    assert outcome.decision is PromotionDecision.EMPTY
    assert runner.calls == []
    closed = batch(postgres, first)
    assert closed["status"] == "PROMOTED"
    assert closed["entry_count"] == 0
    assert closed["benchmark_run_id"] is None
    assert closed["decided_by"] == "system"
    assert closed["closed_at"] is not None
    assert open_batch(postgres) != first
    (event,) = decisions(postgres, first)
    assert event["after"]["decision"] == "PROMOTED"

    # A non-empty batch: EVALUATING while the run replays, new entries go to the new batch.
    investigation_id, service_id = seed_investigation(postgres)
    pending = add_entry(postgres, investigation_id, service_id)
    second = open_batch(postgres)

    class Probe(StubRunner):
        async def run_memory_promotion(self, batch_id: uuid.UUID) -> BenchmarkRunRecord:
            assert batch(postgres, batch_id)["status"] == "EVALUATING"
            assert open_batch(postgres) not in (batch_id, second)
            late = add_entry(postgres, investigation_id, service_id)
            assert entry(postgres, late)["promotion_batch_id"] == open_batch(postgres)
            return await super().run_memory_promotion(batch_id)

    outcome = await promotion.run_scheduled(Probe(postgres))
    assert outcome.decision is PromotionDecision.PROMOTED
    assert entry(postgres, pending)["status"] == "ACTIVE"


async def test_no_regression_promotes_and_supersedes_every_older_live_entry(
    promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    investigation_id, service_id = seed_investigation(postgres)
    other_investigation, other_service = seed_investigation(postgres)
    old = datetime.now(UTC) - timedelta(days=2)
    outcome_entry = add_entry(postgres, investigation_id, service_id, graded=False, created_at=old)
    older_graded = add_entry(postgres, investigation_id, service_id, created_at=old)
    make_active(postgres, outcome_entry, older_graded)  # two live entries (pre-gate data)
    first_in_batch = add_entry(
        postgres,
        investigation_id,
        service_id,
        supersedes=older_graded,
        created_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    newest = add_entry(postgres, investigation_id, service_id, supersedes=first_in_batch)
    unrelated = add_entry(postgres, other_investigation, other_service)
    batch_id = open_batch(postgres)

    outcome = await promotion.run_scheduled(StubRunner(postgres))

    assert outcome.decision is PromotionDecision.PROMOTED
    assert outcome.regression is False
    decided = batch(postgres, batch_id)
    assert decided["status"] == "PROMOTED"
    assert decided["entry_count"] == 3
    assert decided["regression"] is False
    assert decided["decided_by"] == "system"
    assert decided["benchmark_run_id"] == outcome.benchmark_run_id
    assert decided["baseline_run_id"] is not None
    assert decided["report"]["top1"] == {"baseline": 0.6, "candidate": 0.6, "delta": 0.0}
    for active in (newest, unrelated):
        row = entry(postgres, active)
        assert row["status"] == "ACTIVE"
        assert row["promoted_at"] is not None
    for superseded in (outcome_entry, older_graded, first_in_batch):
        assert entry(postgres, superseded)["status"] == "SUPERSEDED"
    (run,) = _rows(
        postgres,
        "SELECT regression FROM roottrail.benchmark_run WHERE id = %s",
        outcome.benchmark_run_id,
    )
    assert run["regression"] is False
    (gate,) = _rows(
        postgres,
        "SELECT gate_status FROM roottrail.benchmark_run WHERE id = %s",
        outcome.benchmark_run_id,
    )
    assert gate["gate_status"] == "PASSED"
    (event,) = decisions(postgres, batch_id)
    assert event["actor"] == "system"
    assert event["after"]["decision"] == "PROMOTED"
    assert event["after"]["regression"] is False
    assert "Expired certificate" not in str(event["after"])


async def test_a_drop_beyond_tolerance_rejects_and_a_drop_within_it_promotes(
    app_engine: AsyncEngine, promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    investigation_id, service_id = seed_investigation(postgres)
    active = add_entry(postgres, investigation_id, service_id)
    await promotion.run_scheduled(StubRunner(postgres))
    assert entry(postgres, active)["status"] == "ACTIVE"

    bad = add_entry(postgres, investigation_id, service_id, supersedes=active)
    batch_id = open_batch(postgres)
    dropped = {**GOOD, "top3": 0.7}
    outcome = await promotion.run_scheduled(StubRunner(postgres, dropped))

    assert outcome.decision is PromotionDecision.REJECTED
    rejected = batch(postgres, batch_id)
    assert rejected["status"] == "REJECTED"
    assert rejected["regression"] is True
    assert rejected["report"]["top3"] == {"baseline": 0.8, "candidate": 0.7, "delta": -0.1}
    assert rejected["report"]["top1"]["delta"] == 0.0
    assert entry(postgres, bad)["status"] == "REJECTED"
    assert entry(postgres, bad)["promoted_at"] is None
    assert entry(postgres, active)["status"] == "ACTIVE"  # the old entry stays retrievable
    (event,) = decisions(postgres, batch_id)
    assert event["after"]["decision"] == "REJECTED"
    assert event["after"]["regression"] is True
    assert Decimal(str(event["after"]["metric_deltas"]["top3"])) == Decimal("-0.1")

    within = add_entry(postgres, investigation_id, service_id, supersedes=active)
    lenient = make_service(app_engine, tolerance="0.05")
    outcome = await lenient.run_scheduled(StubRunner(postgres, {**GOOD, "top1": 0.56}))
    assert outcome.decision is PromotionDecision.PROMOTED
    assert entry(postgres, within)["status"] == "ACTIVE"
    assert entry(postgres, active)["status"] == "SUPERSEDED"
    assert entry(postgres, bad)["status"] == "REJECTED"


async def test_a_failed_run_promotes_nothing_and_moves_the_entries(
    promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    investigation_id, service_id = seed_investigation(postgres)
    halted_entry = add_entry(postgres, investigation_id, service_id)
    halted_batch = open_batch(postgres)

    outcome = await promotion.run_scheduled(StubRunner(postgres, status=BenchmarkRunStatus.FAILED))

    assert outcome.decision is PromotionDecision.FAILED
    failed = batch(postgres, halted_batch)
    assert failed["status"] == "REJECTED"
    assert failed["regression"] is None
    assert failed["report"] is None
    assert decisions(postgres, halted_batch)[0]["after"]["run_failed"] is True
    row = entry(postgres, halted_entry)
    assert row["status"] == "PENDING"
    assert row["promoted_at"] is None
    assert row["promotion_batch_id"] == open_batch(postgres)
    assert len(decisions(postgres, halted_batch)) == 1

    # A crashing runner: the same.
    crashed_batch = open_batch(postgres)
    outcome = await promotion.run_scheduled(BrokenRunner())
    assert outcome.decision is PromotionDecision.FAILED
    assert batch(postgres, crashed_batch)["status"] == "REJECTED"
    assert entry(postgres, halted_entry)["promotion_batch_id"] == open_batch(postgres)

    # The entries are evaluated at the next cycle.
    outcome = await promotion.run_scheduled(StubRunner(postgres))
    assert outcome.decision is PromotionDecision.PROMOTED
    assert entry(postgres, halted_entry)["status"] == "ACTIVE"


async def test_entries_without_an_embedding_are_embedded_before_the_run(
    app_engine: AsyncEngine, promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    investigation_id, service_id = seed_investigation(postgres)
    unembedded = add_entry(postgres, investigation_id, service_id, embedded=False)
    task = MemoryEmbeddingTask(
        app_engine, FakeEmbedder(), SystemClock(), kill_switch=NoKillSwitch(), scanner=REDACTOR
    )
    runner = StubRunner(postgres)
    outcome = await promotion.run_scheduled(runner, task)
    assert outcome.decision is PromotionDecision.PROMOTED
    assert runner.pending_seen == [0]
    assert entry(postgres, unembedded)["embedded"] is True
    assert entry(postgres, unembedded)["status"] == "ACTIVE"

    # Without an embedder an unembedded graded entry is not evaluated: it waits in the open batch.
    other_id, other_service = seed_investigation(postgres)
    waiting = add_entry(postgres, other_id, other_service, embedded=False)
    ready = add_entry(postgres, other_id, other_service)
    outcome = await promotion.run_scheduled(StubRunner(postgres))
    assert outcome.decision is PromotionDecision.PROMOTED
    assert entry(postgres, ready)["status"] == "ACTIVE"
    assert entry(postgres, waiting)["status"] == "PENDING"
    assert entry(postgres, waiting)["promotion_batch_id"] == open_batch(postgres)
    # Other tests may leave unembedded PENDING entries in the shared database: they are deferred
    # with ours, so count at least ours and check the audit event matches the outcome.
    assert outcome.deferred_entries >= 1
    assert outcome.batch_id is not None
    (event,) = decisions(postgres, outcome.batch_id)
    assert event["after"]["deferred_entries"] == outcome.deferred_entries

    # Still without an embedding at the next cycle: deferred again, never promoted.
    outcome = await promotion.run_scheduled(StubRunner(postgres))
    assert outcome.decision is PromotionDecision.EMPTY
    assert outcome.deferred_entries >= 1
    assert entry(postgres, waiting)["status"] == "PENDING"
    assert entry(postgres, waiting)["promotion_batch_id"] == open_batch(postgres)


async def test_bookkeeping_fails_a_stale_evaluating_batch(
    app_engine: AsyncEngine, promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    investigation_id, service_id = seed_investigation(postgres)
    stranded = add_entry(postgres, investigation_id, service_id)
    closed = await promotion.close_open_batch()  # the Job died after closing
    assert closed is not None
    assert batch(postgres, closed.id)["status"] == "EVALUATING"

    # Another cycle within the timeout does nothing; the bookkeeping leaves it alone.
    busy = await promotion.run_scheduled(StubRunner(postgres))
    assert busy.decision is PromotionDecision.BUSY
    assert [o.decision for o in await promotion.reconcile()] == [PromotionDecision.BUSY]
    assert batch(postgres, closed.id)["status"] == "EVALUATING"

    later = make_service(app_engine, offset=timedelta(hours=7))

    # A batch another transaction holds is skipped at once (no lock wait), not failed.
    with postgres.connect(DbRole.APP) as holder, holder.transaction():
        holder.execute(
            "SELECT id FROM roottrail.memory_promotion_batch WHERE id = %s FOR UPDATE",
            (closed.id,),
        )
        async with asyncio.timeout(5):
            await later.tick()
        assert batch(postgres, closed.id)["status"] == "EVALUATING"

    (outcome,) = await later.reconcile()
    assert outcome.decision is PromotionDecision.FAILED
    assert batch(postgres, closed.id)["status"] == "REJECTED"
    assert entry(postgres, stranded)["promotion_batch_id"] == open_batch(postgres)
    assert len(decisions(postgres, closed.id)) == 1

    # Settled once: later ticks neither fail it again nor audit it again.
    await later.tick()
    await later.tick()
    assert len(decisions(postgres, closed.id)) == 1


# --- API and waiver ---------------------------------------------------------------------------


async def _rejected_batch(
    promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> tuple[uuid.UUID, uuid.UUID]:
    investigation_id, service_id = seed_investigation(postgres)
    rejected_entry = add_entry(postgres, investigation_id, service_id)
    batch_id = open_batch(postgres)
    outcome = await promotion.run_scheduled(StubRunner(postgres, {**GOOD, "top1": 0.4}))
    assert outcome.decision is PromotionDecision.REJECTED
    return batch_id, rejected_entry


async def test_waiver_needs_both_groups_by_two_users(
    api: Api, promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    promoted_batch = open_batch(postgres)
    await promotion.run_scheduled(StubRunner(postgres))  # empty -> PROMOTED
    batch_id, rejected_entry = await _rejected_batch(promotion, postgres)

    # Outside the approver groups, and AUDITOR (read-only): 403, nothing stored.
    assert (await api.approve(batch_id, "ops", subject="olga")).status_code == 403
    assert (await api.approve(batch_id, "security", subject="sam")).status_code == 403
    assert batch(postgres, batch_id)["waiver"] is None

    # A batch that is not REJECTED: 422.
    assert (await api.approve(promoted_batch, TECH, subject="tina")).status_code == 422
    assert (await api.approve(open_batch(postgres), TECH, subject="tina")).status_code == 422
    assert (await api.approve(uuid.uuid4(), TECH, subject="tina")).status_code == 404

    # First approval (tech lead): recorded, still REJECTED.
    first = await api.approve(batch_id, TECH, subject="tina")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["status"] == "REJECTED"
    (run,) = _rows(
        postgres,
        "SELECT gate_status, waiver FROM roottrail.benchmark_run WHERE id = %s",
        uuid.UUID(body["benchmarkRunId"]),
    )
    assert (run["gate_status"], run["waiver"]) == ("FAILED", None)
    assert [(a["subject"], a["group"]) for a in body["waiver"]["approvals"]] == [("tina", TECH)]
    rejection, first_approval = decisions(postgres, batch_id)
    assert rejection["after"]["approval"] is None
    assert first_approval["actor"] == "tina"
    assert first_approval["after"]["decision"] == "REJECTED"
    assert first_approval["after"]["waived"] is False
    assert first_approval["after"]["approval"] == {
        "approver": "tina",
        "group": TECH,
        "reason": "Regression explained by one mislabelled case",
    }

    # The same user again (even with the other group), or another tech lead: 409.
    assert (await api.approve(batch_id, TECH, PRODUCT, subject="tina")).status_code == 409
    assert (await api.approve(batch_id, TECH, subject="tom")).status_code == 409

    # Product lead, a different user: PROMOTED, entries ACTIVE, one more decision audited.
    second = await api.approve(batch_id, PRODUCT, subject="paul")
    assert second.status_code == 200, second.text
    promoted = second.json()
    assert promoted["status"] == "PROMOTED"
    assert promoted["regression"] is True
    assert promoted["decidedBy"] == "tina,paul"
    assert [(a["subject"], a["group"]) for a in promoted["waiver"]["approvals"]] == [
        ("tina", TECH),
        ("paul", PRODUCT),
    ]
    assert entry(postgres, rejected_entry)["status"] == "ACTIVE"
    assert entry(postgres, rejected_entry)["promoted_at"] is not None
    (run,) = _rows(
        postgres,
        "SELECT gate_status, regression, waiver FROM roottrail.benchmark_run WHERE id = %s",
        uuid.UUID(promoted["benchmarkRunId"]),
    )
    assert (run["gate_status"], run["regression"]) == ("WAIVED", True)
    assert [a["subject"] for a in run["waiver"]["approvals"]] == ["tina", "paul"]
    assert all(a["reason"] for a in promoted["waiver"]["approvals"])
    events = decisions(postgres, batch_id)
    # The rejection, one event per approval (refused attempts write none); the last decides.
    assert [e["after"]["decision"] for e in events] == ["REJECTED", "REJECTED", "PROMOTED"]
    assert events[-1]["after"]["approval"]["approver"] == "paul"
    assert events[-1]["after"]["approval"]["group"] == PRODUCT
    assert events[-1]["actor"] == "paul"
    assert events[-1]["after"]["waived"] is True
    assert events[-1]["after"]["approvers"] == ["tina", "paul"]

    # Now PROMOTED: a further approval is 422.
    assert (await api.approve(batch_id, TECH, subject="tara")).status_code == 422


async def test_batches_are_readable_by_operator_auditor_and_approvers(
    api: Api, promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    batch_id, _ = await _rejected_batch(promotion, postgres)
    readers = (
        (("ops",), "olga"),
        (("security",), "sam"),
        ((TECH,), "tina"),
        (("team-a", PRODUCT), "vera"),  # a VIEWER who approves
    )
    for groups, subject in readers:
        await api.login(*groups, subject=subject)
        listed = await api.client.get("/api/v1/admin/memory-batches", params={"status": "REJECTED"})
        assert listed.status_code == 200, listed.text
        items = listed.json()["items"]
        assert all(i["status"] == "REJECTED" for i in items)
        mine = next(i for i in items if i["id"] == str(batch_id))
        assert mine["entryCount"] == 1
        assert mine["report"]["top1"]["delta"] == -0.2
        detail = await api.client.get(f"/api/v1/admin/memory-batches/{batch_id}")
        assert detail.status_code == 200
        assert detail.json()["benchmarkRunId"] == mine["benchmarkRunId"]
    opened = (
        await api.client.get("/api/v1/admin/memory-batches", params={"status": "OPEN"})
    ).json()["items"]
    assert [i["id"] for i in opened] == [str(open_batch(postgres))]
    assert (await api.client.get(f"/api/v1/admin/memory-batches/{uuid.uuid4()}")).status_code == 404

    await api.login("team-a", subject="vic")  # VIEWER only
    assert (await api.client.get("/api/v1/admin/memory-batches")).status_code == 403
    assert (await api.client.get(f"/api/v1/admin/memory-batches/{batch_id}")).status_code == 403


async def test_list_is_paginated_newest_first(
    promotion: MemoryPromotionService, postgres: RoottrailPostgres
) -> None:
    for _ in range(3):
        await promotion.run_scheduled(StubRunner(postgres))
    first = await promotion.list_batches(limit=2)
    assert len(first.items) == 2
    assert first.next_after is not None
    second = await promotion.list_batches(limit=2, after=first.next_after)
    assert second.items
    assert first.items[-1].opened_at >= second.items[0].opened_at
    assert {b.id for b in first.items}.isdisjoint({b.id for b in second.items})
    opened = await promotion.list_batches(status=PromotionBatchStatus.OPEN)
    assert [b.id for b in opened.items] == [open_batch(postgres)]
