"""T166: similar-incident retrieval against Postgres + pgvector (FR-015, FR-042, US6-1/2/4/5).

- top-20 by cosine within the service and the embedding model, then the deterministic re-score
  (alert-name overlap, category, labels, recency) keeps the top 3, each with its matching features;
- `PENDING`, `REJECTED` and `SUPERSEDED` entries are never returned, even when they are the closest
  match; neither are other services' entries or entries embedded by another model;
- imported entries carry their source reference, source link and postmortem link (US6-4, FR-043);
- benchmark replay views: leave-one-out exclusion, and the candidate view of one promotion batch
  (its embedded `PENDING` entries, minus the `ACTIVE` entries they supersede);
- a contradicted memory cause is not ranked first and its link is stored `CONTRADICTED`
  (revision 0013 `similar_incident_link`).
"""

import hashlib
import math
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import psycopg
import pytest
from psycopg.types.json import Jsonb
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from roottrail_app.persistence.pipeline_store import SqlPipelineStore
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    Outcome,
    SimilarIncidentLead,
    SimilarIncidentQuery,
    VerificationStatus,
)
from roottrail_investigation.pipeline.rank_calibrator import (
    Candidate,
    RankCalibrator,
    lead_dispositions,
)
from roottrail_investigation.pipeline.records import (
    RcaRecord,
    RcaReportRecord,
    SimilarIncidentDisposition,
    SimilarIncidentLinkRecord,
)
from roottrail_investigation.pipeline.schemas import HypothesisOut, VerifierFinding
from roottrail_knowledge.memory import ReplayMemoryView, SimilarIncidentRetriever
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
DIMENSIONS = 1024
MODEL = "bge-m3"
REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))


def vec(cosine: float, axis: int = 1) -> list[float]:
    """A unit vector whose cosine with the query vector (axis 0) is `cosine`."""
    out = [0.0] * DIMENSIONS
    out[0] = cosine
    out[axis] = math.sqrt(max(0.0, 1.0 - cosine * cosine))
    return out


QUERY_VECTOR = vec(1.0)


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        del timeout_s
        self.calls.append(list(texts))
        return EmbeddingReply(
            vectors=tuple(tuple(QUERY_VECTOR) for _ in texts),
            usage=TokenUsage(input_tokens=10),
            profile="embedder",
            model_name=MODEL,
            latency_s=0.01,
        )


class KillSwitch:
    def __init__(self, blocked: set[uuid.UUID] | None = None) -> None:
        self.blocked = blocked or set()

    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        return service_id in self.blocked


class Seeder:
    """Seeds a service, investigations and memory entries in a batch of the test's own."""

    def __init__(self, postgres: RoottrailPostgres) -> None:
        self.postgres = postgres
        self.service_id = uuid.uuid4()
        self.key = f"sim-{self.service_id.hex[:8]}"
        self.batch_id = self.batch("EVALUATING")
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
                "budget_max_tokens, budget_max_tool_calls) "
                "VALUES (%s, %s, 'Sim', 'chan', 30000, 40)",
                (self.service_id, self.key),
            )
        self.import_run_id: uuid.UUID | None = None

    def _conn(self) -> psycopg.Connection:
        return psycopg.connect(self.postgres.conninfo(DbRole.APP), autocommit=True)

    def batch(self, status: str) -> uuid.UUID:
        """A batch of the test's own, closed now (never stale for the worker's promotion
        bookkeeping); `settle_seeded_batches` closes it at teardown."""
        batch_id = uuid.uuid4()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO roottrail.memory_promotion_batch (id, status, closed_at) "
                "VALUES (%s, %s, now())",
                (batch_id, status),
            )
        _SEEDED_BATCHES.append(batch_id)
        return batch_id

    def investigation(self) -> uuid.UUID:
        investigation_id = uuid.uuid4()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
                "verification_status, severity_rank, group_opened_at, first_alert_at, "
                "completed_at) VALUES (%s, %s, 'COMPLETED', 'RCA', 'VERIFIED', 1, %s, %s, %s)",
                (investigation_id, self.service_id, NOW, NOW, NOW),
            )
        return investigation_id

    def historical(self, source_id: str, title: str, links: list[dict[str, str]]) -> uuid.UUID:
        with self._conn() as conn:
            if self.import_run_id is None:
                self.import_run_id = uuid.uuid4()
                conn.execute(
                    "INSERT INTO roottrail.import_run (id, started_by, dry_run, status, "
                    "finished_at, bundle_sha256) VALUES (%s, 'ops', false, 'COMPLETED', %s, %s)",
                    (self.import_run_id, NOW, hashlib.sha256(b"bundle").hexdigest()),
                )
            historical_id = uuid.uuid4()
            conn.execute(
                "INSERT INTO roottrail.historical_incident (id, import_run_id, source_system, "
                "source_id, service_id, title, started_at, root_cause, root_cause_category, "
                "links, content_sha256) VALUES (%s, %s, 'jira', %s, %s, %s, %s, "
                "'Bad deploy', 'DEPLOY', %s, %s)",
                (
                    historical_id,
                    self.import_run_id,
                    source_id,
                    self.service_id,
                    title,
                    NOW - timedelta(days=200),
                    Jsonb(links),
                    hashlib.sha256(historical_id.bytes).hexdigest(),
                ),
            )
        return historical_id

    def entry(
        self,
        cosine: float,
        *,
        status: str = "ACTIVE",
        alert_names: Sequence[str] = ("HighErrorRate",),
        labels: dict[str, str] | None = None,
        category: str = "DEPLOY",
        days_ago: int = 10,
        root_cause: str = "Deploy raised the pool timeout",
        investigation_id: uuid.UUID | None = None,
        historical_incident_id: uuid.UUID | None = None,
        model: str = MODEL,
        embedded: bool = True,
        supersedes: uuid.UUID | None = None,
        batch_id: uuid.UUID | None = None,
        postmortem_url: str | None = None,
        postmortem_text: str | None = None,
        axis: int = 1,
    ) -> uuid.UUID:
        entry_id = uuid.uuid4()
        imported = historical_incident_id is not None
        if not imported and investigation_id is None:
            investigation_id = self.investigation()
        source_ref = (
            "jira:INC-1"
            if imported
            else f"https://roottrail.example/investigations/{investigation_id}"
        )
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO roottrail.incident_memory_entry (id, provenance, investigation_id, "
                "historical_incident_id, service_id, occurred_at, alert_pattern, root_cause, "
                "root_cause_category, symptoms, source_ref, signature_text, grade_verdict, "
                "promotion_batch_id, supersedes_entry_id, postmortem_url, postmortem_text) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, '5xx above 5%%', %s, 'sig', %s, "
                "%s, %s, %s, %s)",
                (
                    entry_id,
                    "IMPORTED" if imported else "GRADED_INVESTIGATION",
                    investigation_id,
                    historical_incident_id,
                    self.service_id,
                    NOW - timedelta(days=days_ago),
                    Jsonb({"alert_names": list(alert_names), "labels": labels or {}}),
                    root_cause,
                    category,
                    source_ref,
                    None if imported else "WRONG",
                    batch_id or self.batch_id,
                    supersedes,
                    postmortem_url,
                    postmortem_text,
                ),
            )
            if embedded:
                literal = "[" + ",".join(repr(x) for x in vec(cosine, axis)) + "]"
                conn.execute(
                    "UPDATE roottrail.incident_memory_entry SET embedding = %s::vector, "
                    "embedding_model = %s WHERE id = %s",
                    (literal, model, entry_id),
                )
            if status != "PENDING":
                conn.execute(
                    "UPDATE roottrail.incident_memory_entry SET status = %s, promoted_at = %s "
                    "WHERE id = %s",
                    (status, NOW if status == "ACTIVE" else None, entry_id),
                )
        return entry_id

    def query(self, alert_names: Sequence[str] = ("HighErrorRate",)) -> SimilarIncidentQuery:
        return SimilarIncidentQuery(
            investigation_id=uuid.uuid4(),
            service_id=self.service_id,
            service_key=self.key,
            alert_names=tuple(alert_names),
            labels={"namespace": "shop", "pod": "web-1"},
            symptoms="5xx above 5%",
        )


_SEEDED_BATCHES: list[uuid.UUID] = []


@pytest.fixture(autouse=True)
def settle_seeded_batches(postgres: RoottrailPostgres) -> Iterator[None]:
    """Leave no EVALUATING batch behind: a later promotion cycle would report BUSY, and the
    worker's bookkeeping would settle it (test hygiene for the shared database)."""
    yield
    if _SEEDED_BATCHES:
        with psycopg.connect(postgres.conninfo(DbRole.APP), autocommit=True) as conn:
            conn.execute(
                "UPDATE roottrail.memory_promotion_batch SET status = 'REJECTED', "
                "decided_at = now(), decided_by = 'test-teardown' "
                "WHERE id = ANY(%s) AND status = 'EVALUATING'",
                (list(_SEEDED_BATCHES),),
            )
        _SEEDED_BATCHES.clear()


@pytest.fixture
async def engine(postgres: RoottrailPostgres) -> AsyncIterator[AsyncEngine]:
    engine = postgres.engine(DbRole.APP)
    try:
        yield engine
    finally:
        await engine.dispose()


def _retriever(
    engine: AsyncEngine, embedder: FakeEmbedder | None = None, kill: KillSwitch | None = None
) -> SimilarIncidentRetriever:
    return SimilarIncidentRetriever(
        engine,
        embedder or FakeEmbedder(),
        FixedClock(NOW),
        redactor=REDACTOR,
        kill_switch=kill or KillSwitch(),
    )


def _ids(leads: Sequence[SimilarIncidentLead]) -> list[uuid.UUID]:
    return [lead.memory_entry_id for lead in leads]


async def test_top3_after_deterministic_rescore_with_matching_features(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    seed = Seeder(postgres)
    # Closest by cosine but nothing else in common.
    far_names = seed.entry(0.95, alert_names=("DiskFull",), category="CAPACITY", days_ago=900)
    # Lower cosine, same alert, same labels, recent: the re-score puts it first.
    best = seed.entry(0.80, labels={"namespace": "shop"}, days_ago=5)
    second = seed.entry(0.78, days_ago=30)
    fourth = seed.entry(0.60, alert_names=("Other",), category="DATA", days_ago=400)
    embedder = FakeEmbedder()

    leads = await _retriever(engine, embedder).find(seed.query(), 3)

    assert _ids(leads) == [best, second, far_names]
    assert fourth not in _ids(leads)
    top = leads[0]
    assert top.similarity == pytest.approx(0.80, abs=1e-4)
    assert top.rerank_score is not None
    assert top.rerank_score > (leads[2].rerank_score or 0)
    assert top.matching_features["alertNames"] == ["HighErrorRate"]
    assert top.matching_features["category"] == "DEPLOY"
    assert top.matching_features["labels"] == {"namespace": "shop"}
    assert top.provenance == "GRADED_INVESTIGATION"
    assert top.root_cause == "Deploy raised the pool timeout"
    assert top.source_link is not None
    assert top.source_link.startswith("https://roottrail.example/investigations/")
    assert "Root cause: Deploy raised the pool timeout" in top.summary
    # The query signature is the canonical one (service first) and was embedded once.
    assert len(embedder.calls) == 1
    assert embedder.calls[0][0].startswith(f"service: {seed.key}\nalerts: HighErrorRate")


@pytest.mark.parametrize("status", ["PENDING", "REJECTED", "SUPERSEDED"])
async def test_non_active_entries_are_never_returned_even_when_closest(
    postgres: RoottrailPostgres, engine: AsyncEngine, status: str
) -> None:
    seed = Seeder(postgres)
    closest = seed.entry(1.0, status=status, labels={"namespace": "shop"}, days_ago=0)
    active = seed.entry(0.5, days_ago=100)

    leads = await _retriever(engine).find(seed.query(), 3)

    assert closest not in _ids(leads)
    assert _ids(leads) == [active]


async def test_other_services_and_other_embedding_models_are_not_returned(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    seed, other = Seeder(postgres), Seeder(postgres)
    other.entry(1.0)
    stale_model = seed.entry(1.0, model="old-embedder")
    unembedded = seed.entry(0.99, embedded=False)
    mine = seed.entry(0.7)

    leads = await _retriever(engine).find(seed.query(), 3)

    assert _ids(leads) == [mine]
    assert stale_model not in _ids(leads)
    assert unembedded not in _ids(leads)


async def test_kill_switch_blocks_retrieval_without_embedding(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    seed = Seeder(postgres)
    seed.entry(0.9)
    embedder = FakeEmbedder()

    leads = await _retriever(engine, embedder, KillSwitch({seed.service_id})).find(seed.query(), 3)

    assert leads == ()
    assert embedder.calls == []


async def test_imported_entry_carries_reference_source_link_and_postmortem_link(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    seed = Seeder(postgres)
    historical = seed.historical(
        "INC-1234",
        "Checkout 5xx after deploy",
        [
            {"label": "postmortem", "url": "https://wiki.example/pm/1234"},
            {"label": "ticket", "url": "https://jira.example/browse/INC-1234"},
        ],
    )
    entry = seed.entry(0.9, historical_incident_id=historical, postmortem_text="Pool too small.")

    [lead] = await _retriever(engine).find(seed.query(), 3)

    assert lead.memory_entry_id == entry
    assert lead.provenance == "IMPORTED"
    assert lead.reference == "INC-1234"
    assert lead.title == "Checkout 5xx after deploy"
    assert lead.source_link == "https://jira.example/browse/INC-1234"
    assert lead.postmortem_url == "https://wiki.example/pm/1234"
    assert lead.postmortem_text == "Pool too small."


async def test_leave_one_out_excludes_entries_of_the_replayed_case(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    seed = Seeder(postgres)
    replayed = seed.investigation()
    own = seed.entry(0.99, investigation_id=replayed)
    historical = seed.historical("INC-9", "Old", [])
    imported = seed.entry(0.98, historical_incident_id=historical)
    other = seed.entry(0.6)
    retriever = _retriever(engine)

    assert set(_ids(await retriever.find(seed.query(), 3))) == {own, imported, other}

    view = ReplayMemoryView(
        exclude_investigation_ids=frozenset({replayed}),
        exclude_historical_incident_ids=frozenset({historical}),
    )
    assert _ids(await retriever.with_view(view).find(seed.query(), 3)) == [other]
    # The original retriever keeps the production view.
    assert retriever.view == ReplayMemoryView()


async def test_candidate_view_adds_the_batch_and_drops_what_it_supersedes(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    seed = Seeder(postgres)
    candidate_batch = seed.batch("EVALUATING")
    superseded = seed.entry(0.9)
    kept = seed.entry(0.7)
    replacement = seed.entry(
        0.85, status="PENDING", batch_id=candidate_batch, supersedes=superseded
    )
    added = seed.entry(0.8, status="PENDING", batch_id=candidate_batch)
    unembedded = seed.entry(0.99, status="PENDING", batch_id=candidate_batch, embedded=False)
    other_batch = seed.entry(0.95, status="PENDING")  # the seeder's own batch
    retriever = _retriever(engine)

    baseline = _ids(await retriever.find(seed.query(), 10))
    assert set(baseline) == {superseded, kept}

    view = ReplayMemoryView(include_batch_id=candidate_batch)
    candidate = _ids(await retriever.with_view(view).find(seed.query(), 10))
    assert set(candidate) == {replacement, added, kept}
    assert superseded not in candidate
    assert unembedded not in candidate
    assert other_batch not in candidate


def _hypothesis(claim: str, confidence: float) -> HypothesisOut:
    return HypothesisOut.model_validate(
        {
            "claim": claim,
            "mechanism": "m",
            "category": "DEPLOY",
            "citations": ["E1"],
            "confidence": confidence,
            "nextSteps": [],
        }
    )


def _finding(verdict: str, contradicting: list[str]) -> VerifierFinding:
    return VerifierFinding(
        hypothesis_rank=1,
        predictions=[],
        verdict=verdict,  # type: ignore[arg-type]
        contradicting_evidence=contradicting,
        notes="n",
    )


async def test_contradicted_memory_cause_is_not_first_and_link_is_stored_contradicted(
    postgres: RoottrailPostgres, engine: AsyncEngine
) -> None:
    seed = Seeder(postgres)
    remembered = seed.entry(0.95, labels={"namespace": "shop"}, days_ago=1)
    [lead] = await _retriever(engine).find(seed.query(), 3)
    assert lead.memory_entry_id == remembered

    # The analyst follows the memory lead with the higher confidence; the verifier finds
    # current evidence against it (weakened, with contradicting evidence).
    memory = Candidate(1, _hypothesis("same deploy again", 0.95), remembered)
    fresh = Candidate(2, _hypothesis("node pressure", 0.7))
    findings = {
        1: _finding("WEAKENED", ["E2"]),
        2: _finding("SUPPORTED", []),
    }
    calibration = RankCalibrator(Decimal("0.49")).calibrate(
        [memory, fresh], {"E1", "E2"}, findings, Decimal("0.5")
    )
    assert calibration.ranked[0].candidate is fresh
    assert calibration.outcome is Outcome.RCA
    dispositions = lead_dispositions(calibration.ranked, [remembered])
    assert dispositions[remembered] is SimilarIncidentDisposition.CONTRADICTED

    investigation_id = seed.investigation()
    store = SqlPipelineStore(async_sessionmaker(engine, expire_on_commit=False))
    link = SimilarIncidentLinkRecord(
        investigation_id=investigation_id,
        memory_entry_id=remembered,
        similarity=lead.similarity,
        rerank_score=lead.rerank_score,
        matching_features=dict(lead.matching_features),
        disposition=dispositions[remembered],
    )
    await store.save_rca(
        RcaRecord(
            report=RcaReportRecord(
                investigation_id=investigation_id,
                version=1,
                outcome=Outcome.RCA,
                summary={},
                rendered_markdown="# RCA",
                rendered_json={"verificationStatus": VerificationStatus.VERIFIED.value},
                sources_checked=(),
                manual_next_steps=(),
                created_at=NOW,
            ),
            hypotheses=(),
            similar_incidents=(link,),
        )
    )
    with postgres.connect(DbRole.APP) as conn:
        row = conn.execute(
            "SELECT rca_version, memory_entry_id, similarity, rerank_score, matching_features, "
            "disposition FROM roottrail.similar_incident_link WHERE investigation_id = %s",
            (investigation_id,),
        ).fetchone()
        assert row is not None
        version, entry_id, similarity, rerank, features, disposition = row
        assert (version, entry_id, disposition) == (1, remembered, "CONTRADICTED")
        assert similarity == pytest.approx(lead.similarity)
        assert rerank == pytest.approx(lead.rerank_score)
        assert features["alertNames"] == ["HighErrorRate"]
        # Insert-once: the app cannot change or delete a link.
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "UPDATE roottrail.similar_incident_link SET disposition = 'NOT_ASSESSED' "
                "WHERE investigation_id = %s",
                (investigation_id,),
            )
