"""T166b: the pilot and memory-promotion suites (T175, R17, R22).

- paired baseline/candidate replay under one `model_routing_version`, baseline without and
  candidate with the batch;
- leave-one-out: entries derived from the replayed case are never retrieved;
- `LABEL_ONLY` cases are scored on retrieval and category only;
- unverified cases are excluded from accuracy;
- the metric keys of data-model.md `BenchmarkRun.metrics`;
- an active kill switch stops a run within the poll interval and fails it.
"""

import asyncio
import uuid
from datetime import UTC, datetime

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    BenchmarkCaseOrigin,
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    EvidenceStatus,
    Outcome,
    Replayability,
    RootCauseCategory,
    VerificationStatus,
)
from roottrail_eval.models import CaseOutcome, EvidenceOutcome, HypothesisOutcome
from roottrail_eval.pilot_cases import MemoryView, PilotCase
from roottrail_eval.pilot_suite_runner import KILL_SWITCH_REASON, PilotSuiteRunner
from roottrail_eval.pilot_testing import (
    FakeReplayer,
    FakeRetriever,
    FakeStore,
    MemoryLead,
    Switch,
)
from roottrail_eval.replayers import RetrievalReplayer
from roottrail_knowledge.benchmark.ports import METRIC_KEYS, MemoryPromotionSuiteRunner
from roottrail_knowledge.benchmark.regression import compare_metrics

NOW = datetime(2026, 12, 13, 2, 0, tzinfo=UTC)
BATCH = uuid.UUID("01938a00-0000-7000-8000-0000000000bb")
INV_A = uuid.UUID("01938a00-0000-7000-8000-00000000000a")
HIST_B = uuid.UUID("01938a00-0000-7000-8000-00000000000b")


def _case(
    *,
    investigation_id: uuid.UUID | None = None,
    historical_incident_id: uuid.UUID | None = None,
    replayability: Replayability = Replayability.REPLAYABLE,
    category: RootCauseCategory = RootCauseCategory.DEPLOY,
    cause: str = "Deploy 1.4.2 broke the payment client",
) -> PilotCase:
    return PilotCase(
        id=uuid.uuid4(),
        origin=(
            BenchmarkCaseOrigin.IMPORTED
            if historical_incident_id
            else BenchmarkCaseOrigin.GRADED_INVESTIGATION
        ),
        replayability=replayability,
        service_key="checkout",
        investigation_id=investigation_id,
        historical_incident_id=historical_incident_id,
        alert_fixture={"clock": NOW.isoformat(), "alerts": [{"name": "HighErrorRate"}]},
        evidence_fixture=(
            {"format": "roottrail.evidence-fixture.v1", "items": [{"label": "E1"}]}
            if replayability is Replayability.REPLAYABLE
            else None
        ),
        label_root_cause=cause,
        label_category=category,
    )


def _runner(
    store: FakeStore,
    replayer: object,
    retriever: FakeRetriever,
    switch: Switch | None = None,
    poll: float = 1.0,
) -> PilotSuiteRunner:
    return PilotSuiteRunner(
        store,
        replayer,  # pyright: ignore[reportArgumentType]
        retriever,
        switch or Switch(),
        FixedClock(NOW),
        release="1.5.0",
        routing_version="mr-abc",
        halt_poll_s=poll,
    )


def _correct(case: PilotCase, view: MemoryView) -> CaseOutcome:
    del view
    return CaseOutcome(
        outcome=Outcome.RCA,
        verification=VerificationStatus.VERIFIED,
        hypotheses=(
            HypothesisOutcome(
                rank=1,
                claim=case.label_root_cause or "",
                category=case.label_category or RootCauseCategory.OTHER,
                cited_labels=("E1",),
            ),
        ),
        evidence=(EvidenceOutcome(label="E1", status=EvidenceStatus.OK),),
    )


async def test_runner_implements_the_promotion_port() -> None:
    runner: MemoryPromotionSuiteRunner = _runner(
        FakeStore([]), FakeReplayer(_correct), FakeRetriever([])
    )
    assert callable(runner.run_memory_promotion)


async def test_pilot_run_writes_every_metric_key() -> None:
    store = FakeStore([_case(investigation_id=INV_A)])
    record = await _runner(store, FakeReplayer(_correct), FakeRetriever([])).run_pilot()
    assert record.status is BenchmarkRunStatus.COMPLETED
    assert record.suite is BenchmarkSuite.PILOT
    assert record.memory_scope is BenchmarkMemoryScope.ACTIVE
    assert set(METRIC_KEYS) <= set(record.metrics)
    assert record.metrics["top1"] == 1.0
    assert record.metrics["citationValidity"] == 1.0
    assert len(store.runs[record.id].results) == 1


async def test_paired_replay_shares_the_routing_version_and_differs_only_in_memory() -> None:
    cases = [_case(investigation_id=INV_A), _case(historical_incident_id=HIST_B)]
    replayer = FakeReplayer(_correct)
    record = await _runner(FakeStore(cases), replayer, FakeRetriever([])).run_memory_promotion(
        BATCH
    )
    assert record.baseline is not None
    assert record.baseline_run_id == record.baseline.id
    assert record.model_routing_version == record.baseline.model_routing_version == "mr-abc"
    assert record.memory_scope is BenchmarkMemoryScope.ACTIVE_PLUS_BATCH
    assert record.baseline.memory_scope is BenchmarkMemoryScope.ACTIVE
    assert record.memory_promotion_batch_id == record.baseline.memory_promotion_batch_id == BATCH
    views = [view for _, view in replayer.calls]
    assert [v.include_batch_id for v in views] == [None, None, BATCH, BATCH]


async def test_leave_one_out_excludes_entries_of_the_replayed_case() -> None:
    graded = _case(investigation_id=INV_A, replayability=Replayability.LABEL_ONLY)
    imported = _case(historical_incident_id=HIST_B, replayability=Replayability.LABEL_ONLY)
    retriever = FakeRetriever(
        [
            # Each case's own entry would be a perfect match: it must never be retrieved.
            MemoryLead(uuid.uuid4(), RootCauseCategory.DEPLOY, "own", investigation_id=INV_A),
            MemoryLead(
                uuid.uuid4(), RootCauseCategory.DEPLOY, "own", historical_incident_id=HIST_B
            ),
        ]
    )
    store = FakeStore([graded, imported])
    record = await _runner(store, FakeReplayer(_correct), retriever).run_pilot()
    assert retriever.views[0].exclude_investigation_ids == frozenset({INV_A})
    assert retriever.views[1].exclude_historical_incident_ids == frozenset({HIST_B})
    results = store.runs[record.id].results
    # Each case sees only the other case's entry, never its own.
    own = {e.investigation_id or e.historical_incident_id: e.entry_id for e in retriever.entries}
    assert results[graded.id].lead_ids == (own[HIST_B],)
    assert results[imported.id].lead_ids == (own[INV_A],)


async def test_label_only_cases_are_scored_on_retrieval_and_category_only() -> None:
    case = _case(replayability=Replayability.LABEL_ONLY, category=RootCauseCategory.CAPACITY)
    retriever = FakeRetriever(
        [
            MemoryLead(uuid.uuid4(), RootCauseCategory.DEPLOY, "a deploy"),
            MemoryLead(uuid.uuid4(), RootCauseCategory.CAPACITY, "pool exhausted"),
        ]
    )
    replayer = FakeReplayer(_correct)
    store = FakeStore([case])
    record = await _runner(store, replayer, retriever).run_pilot()
    assert replayer.calls == []  # never replayed
    score = store.runs[record.id].results[case.id]
    assert (score.top1, score.top3, score.outcome) == (False, True, "LABEL_ONLY")
    assert record.metrics["labelOnlyCases"] == 1.0
    assert record.metrics["citationValidity"] is None  # no replayed hypotheses


async def test_unverified_cases_are_excluded_from_accuracy() -> None:
    good = _case(investigation_id=INV_A)
    partial = _case(historical_incident_id=HIST_B)

    def outcome(case: PilotCase, view: MemoryView) -> CaseOutcome:
        result = _correct(case, view)
        if case is partial:
            return result.model_copy(
                update={
                    "verification": VerificationStatus.UNVERIFIED_DEADLINE,
                    "hypotheses": (
                        result.hypotheses[0].model_copy(
                            update={"category": RootCauseCategory.OTHER}
                        ),
                    ),
                }
            )
        return result

    record = await _runner(
        FakeStore([good, partial]), FakeReplayer(outcome), FakeRetriever([])
    ).run_pilot()
    assert record.metrics["top1"] == 1.0  # the wrong but unverified case does not count
    assert record.metrics["unverifiedCount"] == 1.0


async def test_a_misleading_batch_entry_regresses_the_candidate() -> None:
    """The V19 shape: a misleading graded memory entry degrades the replayable cases."""
    cases = [_case(), _case(cause="Deploy 1.4.3 rolled out a bad payment config")]
    store = FakeStore(cases)
    retriever = FakeRetriever(
        [
            MemoryLead(uuid.uuid4(), RootCauseCategory.DEPLOY, "Deploy of payment client broke"),
            MemoryLead(
                uuid.uuid4(), RootCauseCategory.DATA, "Corrupt cache entries", batch_id=BATCH
            ),
        ]
    )
    runner = _runner(store, RetrievalReplayer(retriever), retriever)
    record = await runner.run_memory_promotion(BATCH)
    assert record.baseline is not None
    report = compare_metrics(record.baseline.metrics, record.metrics, tolerance=0.0)
    assert report.regression
    assert "top1" in report.regressed
    assert set(record.changed_case_ids) == {c.id for c in cases}


async def test_kill_switch_stops_the_run_and_fails_it() -> None:
    switch = Switch()

    async def hang(case: PilotCase, view: MemoryView) -> CaseOutcome:
        switch.blocked = True
        await asyncio.sleep(30)
        return _correct(case, view)

    class Hanging:
        name = "hanging"

        async def replay(self, case: PilotCase, view: MemoryView) -> CaseOutcome:
            return await hang(case, view)

    store = FakeStore([_case(investigation_id=INV_A)])
    started = asyncio.get_running_loop().time()
    record = await _runner(store, Hanging(), FakeRetriever([]), switch, poll=0.05).run_pilot()
    assert asyncio.get_running_loop().time() - started < 10
    assert record.status is BenchmarkRunStatus.FAILED
    assert record.failure_reason == KILL_SWITCH_REASON


async def test_failed_baseline_fails_the_candidate_without_replaying_it() -> None:
    switch = Switch()
    switch.blocked = True
    store = FakeStore([_case(investigation_id=INV_A)])
    replayer = FakeReplayer(_correct)
    record = await _runner(store, replayer, FakeRetriever([]), switch).run_memory_promotion(BATCH)
    assert record.status is BenchmarkRunStatus.FAILED
    assert record.failure_reason is not None
    assert record.failure_reason.startswith("BASELINE_FAILED")
    assert replayer.calls == []
