"""T141a against Postgres (revision 0009): `MemoryWriter`, `SqlMemoryStore`, the embedding task.

- an ended investigation gets one `PENDING` `INVESTIGATION_OUTCOME` entry without an embedding,
  built from its alerts, latest hypotheses and cited evidence, and a `roottrail_memory_entry`
  notification;
- a grade (on the grading transaction's session) adds a `PENDING` `GRADED_INVESTIGATION` entry in
  the `OPEN` batch superseding it, without an embedding; a rolled-back grade leaves no entry;
- the memory-embedding task embeds graded entries only, sets `embedding_model`, skips entries of
  a service the kill switch blocks, and never sends a signature with unredacted content.
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    GradeChannel,
    GradeVerdict,
    InvestigationEnded,
    InvestigationStatus,
    Outcome,
    RootCauseCategory,
)
from roottrail_knowledge.grading.ports import RedactedGrade
from roottrail_knowledge.memory import (
    MEMORY_ENTRY_CHANNEL,
    MemoryEmbeddingTask,
    MemoryEntryBuilder,
    MemoryWriter,
)
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
DIMENSIONS = 1024


def _url(investigation_id: uuid.UUID) -> str:
    return f"https://roottrail.example/investigations/{investigation_id}"


def _seed(postgres: RoottrailPostgres) -> tuple[uuid.UUID, uuid.UUID]:
    """A completed investigation with two alerts, one RCA version and one cited evidence item."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    hypothesis_id, evidence_id = uuid.uuid4(), uuid.uuid4()
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Mem', 'chan', 30000, 40)",
            (service_id, f"mem-{service_id.hex[:8]}"),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
            "verification_status, severity_rank, group_opened_at, first_alert_at, completed_at) "
            "VALUES (%s, %s, 'COMPLETED', 'RCA', 'VERIFIED', 1, %s, %s, %s)",
            (investigation_id, service_id, NOW, NOW, NOW),
        )
        for name, membership, summary in (
            ("HighErrorRate", "PRIMARY", "5xx above 5%, ask ops@example.com"),
            ("LatencyP99", "CORRELATED", "p99 above 2s"),
        ):
            conn.execute(
                "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
                "investigation_id, service_id, name, severity, severity_rank, labels, "
                "annotations, status, starts_at, first_received_at, last_seen_at, membership, "
                "intake_disposition) VALUES (%s, %s, 'ALERTMANAGER', 'am', %s, %s, %s, "
                "'CRITICAL', 1, %s, %s, 'FIRING', %s, %s, %s, %s, 'INVESTIGATED')",
                (
                    uuid.uuid4(),
                    uuid.uuid4().hex + uuid.uuid4().hex,
                    investigation_id,
                    service_id,
                    name,
                    psycopg.types.json.Jsonb({"namespace": "shop", "pod": name.lower()}),
                    psycopg.types.json.Jsonb({"summary": summary}),
                    NOW,
                    NOW,
                    NOW,
                    membership,
                ),
            )
        conn.execute(
            "INSERT INTO roottrail.evidence_item (id, investigation_id, label, source_kind, query, "
            "status, result_summary, created_at) "
            "VALUES (%s, %s, 'E1', 'METRICS', '{}', 'OK', 'error ratio 0.07', %s)",
            (evidence_id, investigation_id, NOW),
        )
        conn.execute(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, "
            "rendered_markdown, rendered_json) VALUES (%s, 1, 'RCA', '# RCA', '{}')",
            (investigation_id,),
        )
        conn.execute(
            "INSERT INTO roottrail.hypothesis (id, investigation_id, rca_version, rank, claim, "
            "category, score_raw, score_adjusted, confidence_band, verifier_verdict) "
            "VALUES (%s, %s, 1, 1, 'Deploy 4f2a raised the pool timeout', 'DEPLOY', 0.8, 0.8, "
            "'HIGH', 'SUPPORTED')",
            (hypothesis_id, investigation_id),
        )
        conn.execute(
            "INSERT INTO roottrail.hypothesis_citation (hypothesis_id, evidence_id, role) "
            "VALUES (%s, %s, 'SUPPORTS')",
            (hypothesis_id, evidence_id),
        )
    return investigation_id, service_id


def _entries(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> list[dict[str, object]]:
    with postgres.connect(DbRole.APP) as conn:
        cur = conn.execute(
            "SELECT id, provenance, status, root_cause, supersedes_entry_id, promotion_batch_id, "
            "embedding IS NOT NULL AS embedded, embedding_model, signature_text, symptoms, "
            "evidence_summary, hypotheses, alert_pattern, investigation_status, outcome, "
            "postmortem_text FROM roottrail.incident_memory_entry "
            "WHERE investigation_id = %s ORDER BY created_at, provenance DESC",
            (investigation_id,),
        )
        names = [c.name for c in cur.description or ()]
        return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]


def _open_batch(postgres: RoottrailPostgres) -> uuid.UUID:
    with postgres.connect(DbRole.APP) as conn:
        row = conn.execute(
            "SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN'"
        ).fetchone()
    assert row is not None
    return row[0]


@pytest.fixture
async def engine(postgres: RoottrailPostgres) -> AsyncIterator[AsyncEngine]:
    engine = postgres.engine(DbRole.APP)
    try:
        yield engine
    finally:
        await engine.dispose()


def _writer(engine: AsyncEngine, clock: FixedClock) -> MemoryWriter:
    return MemoryWriter(engine, MemoryEntryBuilder(REDACTOR, _url), clock)


def _grade(investigation_id: uuid.UUID, service_id: uuid.UUID) -> RedactedGrade:
    return RedactedGrade(
        id=uuid.uuid4(),
        investigation_id=investigation_id,
        service_id=service_id,
        verdict=GradeVerdict.WRONG,
        actual_root_cause="Expired TLS certificate",
        actual_category=RootCauseCategory.CONFIG,
        usefulness=None,
        grader="alice",
        channel=GradeChannel.WEB,
        created_at=NOW,
        supersedes_id=None,
        postmortem_url="https://wiki.example/pm/42",
        postmortem_text="Rotation job disabled since March.",
    )


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        del timeout_s
        self.calls.append(list(texts))
        return EmbeddingReply(
            vectors=tuple(tuple([0.5] * DIMENSIONS) for _ in texts),
            usage=TokenUsage(input_tokens=10),
            profile="embedder",
            model_name="bge-m3",
            latency_s=0.01,
        )


class KillSwitch:
    def __init__(self, blocked: set[uuid.UUID] | None = None) -> None:
        self.blocked = blocked or set()

    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        return service_id in self.blocked


def _task(engine: AsyncEngine, embedder: FakeEmbedder, kill: KillSwitch) -> MemoryEmbeddingTask:
    return MemoryEmbeddingTask(
        engine, embedder, FixedClock(NOW), kill_switch=kill, scanner=REDACTOR, batch_size=2
    )


async def test_outcome_then_grade_then_embedding(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    investigation_id, service_id = _seed(postgres)
    clock = FixedClock(NOW)
    writer = _writer(engine, clock)

    with psycopg.connect(postgres.conninfo(DbRole.APP), autocommit=True) as listener:
        listener.execute(f"LISTEN {MEMORY_ENTRY_CHANNEL}")
        await writer.investigation_ended(
            InvestigationEnded(
                investigation_id=investigation_id,
                service_id=service_id,
                status=InvestigationStatus.COMPLETED,
                outcome=Outcome.RCA,
                ended_at=NOW,
            )
        )
        notified = [n.payload for n in listener.notifies(timeout=2, stop_after=1)]

    [outcome] = _entries(postgres, investigation_id)
    assert notified == [str(outcome["id"])]
    assert outcome["provenance"] == "INVESTIGATION_OUTCOME"
    assert outcome["status"] == "PENDING"
    assert outcome["root_cause"] is None
    assert outcome["embedded"] is False
    assert outcome["promotion_batch_id"] == _open_batch(postgres)
    assert outcome["investigation_status"] == "COMPLETED"
    assert outcome["outcome"] == "RCA"
    assert "ops@example.com" not in str(outcome["symptoms"])
    assert outcome["evidence_summary"] == "E1 [METRICS]: error ratio 0.07"
    assert outcome["alert_pattern"] == {
        "alert_names": ["HighErrorRate", "LatencyP99"],
        "labels": {"namespace": "shop"},
    }
    hypotheses = outcome["hypotheses"]
    assert isinstance(hypotheses, list)
    assert hypotheses[0]["citedLabels"] == ["E1"]  # pyright: ignore[reportUnknownMemberType]

    clock.set(datetime(2026, 12, 11, 10, 0, tzinfo=UTC))
    async with AsyncSession(engine) as session, session.begin():
        await writer.grade_recorded(session, investigation_id, _grade(investigation_id, service_id))

    outcome, graded = _entries(postgres, investigation_id)
    assert graded["provenance"] == "GRADED_INVESTIGATION"
    assert graded["status"] == "PENDING"
    assert graded["supersedes_entry_id"] == outcome["id"]
    assert graded["root_cause"] == "Expired TLS certificate"
    assert graded["postmortem_text"] == "Rotation job disabled since March."
    assert "postmortem: Rotation job disabled since March." in str(graded["signature_text"])
    assert graded["embedded"] is False  # the grading path makes no model call

    embedder = FakeEmbedder()
    embedded = await _task(engine, embedder, KillSwitch()).run_once()

    outcome, graded = _entries(postgres, investigation_id)
    assert embedded >= 1
    assert graded["embedded"] is True
    assert graded["embedding_model"] == "bge-m3"
    assert outcome["embedded"] is False  # outcome entries are never embedded
    assert any(graded["signature_text"] in call for call in embedder.calls)


async def test_rolled_back_grade_leaves_no_entry(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    investigation_id, service_id = _seed(postgres)
    writer = _writer(engine, FixedClock(NOW))

    async def grade_then_fail() -> None:
        async with AsyncSession(engine) as session, session.begin():
            await writer.grade_recorded(
                session, investigation_id, _grade(investigation_id, service_id)
            )
            raise RuntimeError("grade rejected")

    with pytest.raises(RuntimeError, match="grade rejected"):
        await grade_then_fail()

    assert _entries(postgres, investigation_id) == []


async def test_embedding_task_honours_the_kill_switch_and_redaction(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    blocked_investigation, blocked_service = _seed(postgres)
    leaky_investigation, leaky_service = _seed(postgres)
    writer = _writer(engine, FixedClock(NOW))
    async with AsyncSession(engine) as session, session.begin():
        await writer.grade_recorded(
            session, blocked_investigation, _grade(blocked_investigation, blocked_service)
        )
        # A postmortem that skipped the grading service's redaction (defence in depth).
        leaky = _grade(leaky_investigation, leaky_service)
        object.__setattr__(leaky, "postmortem_text", "call bob@example.com")
        await writer.grade_recorded(session, leaky_investigation, leaky)

    embedder = FakeEmbedder()
    await _task(engine, embedder, KillSwitch({blocked_service})).run_once()

    [blocked] = _entries(postgres, blocked_investigation)
    [leaked] = _entries(postgres, leaky_investigation)
    assert blocked["embedded"] is False
    assert leaked["embedded"] is False
    assert not any("bob@example.com" in text for call in embedder.calls for text in call)

    await _task(engine, embedder, KillSwitch()).run_once()
    [blocked] = _entries(postgres, blocked_investigation)
    assert blocked["embedded"] is True
