"""T065: the orchestrator end to end with the fixture connector and a scripted model gateway.

Budget exhaustion before VERIFY still runs VERIFY on the reserve; a deadline during VERIFY gives
``UNVERIFIED_DEADLINE``; an unavailable source becomes a limitation; a cancelled token gives
``HALTED`` with the partial RCA never handed to the ``RcaPublisher`` (FR-014, FR-016, FR-037).
"""

import asyncio
import logging
from datetime import timedelta
from decimal import Decimal

import pytest

from roottrail_domain.model import (
    AlertStatus,
    BudgetLimits,
    CitationRole,
    ConfidenceBand,
    EvidenceStatus,
    ExhaustedLimit,
    InvestigationStatus,
    Outcome,
    SourceKind,
    TracePhase,
    TraceStepType,
    VerificationStatus,
    VerifierVerdict,
)
from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.pipeline.records import LimitationProblem
from roottrail_llm.errors import ModelUnavailable
from roottrail_llm.profiles import TaskRole
from roottrail_safety.killswitch import GLOBAL_SCOPE


async def test_happy_path_completes_verified_and_publishes(harness, canned) -> None:
    harness.script_happy_path()

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.outcome is Outcome.RCA
    assert result.verification_status is VerificationStatus.VERIFIED
    assert result.exhausted_limit is None
    assert harness.investigations.transitions == [
        (InvestigationStatus.RUNNING, InvestigationStatus.REPORTING),
        (InvestigationStatus.REPORTING, InvestigationStatus.COMPLETED),
    ]
    # Evidence: E1 alert group, then the three executed intents with their labels, queries,
    # time ranges, statuses and source links (FR-007).
    evidence = harness.store.evidence
    assert [e.label for e in evidence] == ["E1", "E2", "E3", "E4"]
    assert [e.source_kind for e in evidence] == [
        SourceKind.ALERT,
        SourceKind.METRICS,
        SourceKind.LOGS,
        SourceKind.DEPLOY,
    ]
    assert all(e.status is EvidenceStatus.OK for e in evidence)
    metrics = evidence[1]
    assert metrics.query["tool"] == "metrics.range_query"
    assert metrics.query["executedQuery"] == "recorded:METRICS_RANGE_QUERY"
    assert metrics.time_from == canned.T_START
    assert metrics.time_to == canned.NOW
    assert metrics.source_link
    assert metrics.source_link.startswith("https://grafana.example.com")
    assert metrics.data_source == canned.METRICS
    assert metrics.data_source_id is not None
    # Policy decisions recorded for every executed intent.
    decisions = harness.steps_of(TraceStepType.POLICY_DECISION)
    assert [d.content["decision"] for d in decisions] == ["allow", "allow", "allow"]
    # Ranked, calibrated hypothesis (0.8 supported -> 0.85, HIGH).
    rca = harness.rca
    [h1] = rca.hypotheses
    assert h1.rank == 1
    assert h1.verifier_verdict is VerifierVerdict.SUPPORTED
    assert h1.score_raw == Decimal("0.800")
    assert h1.score_adjusted == Decimal("0.850")
    assert h1.confidence_band is ConfidenceBand.HIGH
    assert {c.evidence_label for c in h1.citations if c.role is CitationRole.SUPPORTS} == {
        "E2",
        "E3",
    }
    assert rca.report.outcome is Outcome.RCA
    assert "UNVERIFIED" not in rca.report.rendered_markdown
    assert rca.report.rendered_json["hypotheses"][0]["presentation"] == "ROOT_CAUSE"
    assert rca.report.summary["sentences"][0]["hypothesisIds"] == [str(h1.id)]
    assert harness.publisher.published == [(harness.investigation_id, 1)]
    # Run fields and the outcome sink.
    start = harness.store.starts[0]
    assert start.model_routing_version.startswith("mr-")
    assert start.budget_snapshot["verifierReserve"]["toolCalls"] == 3
    end = harness.end
    assert end.status is InvestigationStatus.COMPLETED
    assert end.excluded_from_accuracy is False
    assert end.usage.tool_calls == 3
    assert end.usage.tokens_in > 0
    assert [e.status for e in harness.sink.ended] == [InvestigationStatus.COMPLETED]
    # Each model phase is traced with its template id (name@sha).
    prompts = harness.steps_of(TraceStepType.PROMPT)
    assert [p.phase for p in prompts] == [
        TracePhase.PLAN,
        TracePhase.HYPOTHESIZE,
        TracePhase.VERIFY,
        TracePhase.REPORT,
    ]
    assert all("@" in (p.prompt_template_id or "") for p in prompts)
    assert harness.steps_of(TraceStepType.VERIFIER_FINDING)


async def test_refine_rounds_are_bounded_by_max_rounds(harness, canned) -> None:
    harness.service = harness.service.model_copy(
        update={"budget": harness.service.budget.model_copy(update={"max_rounds": 2})}
    )
    harness.model.script(
        TaskRole.PLANNER,
        canned.plan(canned.metrics_intent(), done=False),
        canned.plan(canned.logs_intent(), done=False),
    )
    harness.model.default(TaskRole.PLANNER, canned.plan(canned.events_intent(), done=False))
    harness.model.script(TaskRole.ANALYST, canned.hypotheses(canned.hypothesis()))
    harness.model.script(TaskRole.VERIFIER, canned.finding())
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    planner_phases = [
        s.phase
        for s in harness.steps_of(TraceStepType.PROMPT)
        if s.phase in (TracePhase.PLAN, TracePhase.REFINE)
    ]
    assert planner_phases == [TracePhase.PLAN, TracePhase.REFINE]
    assert harness.end.usage.rounds == 2


async def test_budget_exhaustion_before_verify_still_runs_verify_on_the_reserve(
    harness, canned
) -> None:
    # 4 tool calls: 3 are the verifier reserve, so GATHER may run exactly one.
    harness.service = harness.service.model_copy(
        update={
            "budget": BudgetLimits(
                wall_clock_s=480, max_tokens=60_000, max_tool_calls=4, max_rounds=3
            )
        }
    )
    harness.model.script(
        TaskRole.PLANNER,
        canned.plan(canned.metrics_intent(), canned.logs_intent(), canned.rollout_intent()),
    )
    harness.model.script(TaskRole.ANALYST, canned.hypotheses(canned.hypothesis(citations=("E2",))))
    harness.model.script(
        TaskRole.VERIFIER,
        canned.finding("WEAKENED", falsification=canned.plan(canned.events_intent())),
        canned.finding("SUPPORTED", evidence=("E2", "E3")),
    )
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.exhausted_limit is ExhaustedLimit.TOOL_CALLS
    assert result.verification_status is VerificationStatus.VERIFIED
    assert result.outcome is Outcome.PARTIAL_BUDGET
    budget_events = harness.steps_of(TraceStepType.BUDGET_EVENT)
    assert any(e.content.get("event") == "SHORT_CIRCUIT" for e in budget_events)
    # VERIFY ran (twice: before and after its falsification query) on the reserve.
    assert [p.phase for p in harness.steps_of(TraceStepType.PROMPT)].count(TracePhase.VERIFY) == 2
    tool_calls = harness.steps_of(TraceStepType.TOOL_CALL)
    assert [t.phase for t in tool_calls] == [TracePhase.GATHER, TracePhase.VERIFY]
    assert harness.store.evidence[-1].label == "E3"
    assert harness.rca.hypotheses[0].verifier_verdict is VerifierVerdict.SUPPORTED
    assert any(lim.problem is LimitationProblem.BUDGET_EXHAUSTED for lim in harness.end.limitations)
    assert "TOOL_CALLS" in harness.rca.report.rendered_markdown
    assert harness.publisher.published


async def test_deadline_during_verify_gives_unverified_deadline(harness, canned) -> None:
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    harness.model.script(TaskRole.ANALYST, canned.hypotheses(canned.hypothesis(confidence=0.8)))

    def hang_until_deadline(_prompt):
        # The verifier call runs until the VERIFY phase deadline (480 s - 45 s report reserve)
        # passes; the client then reports a timeout, as the real one would.
        harness.clock.set(canned.NOW + timedelta(seconds=440))
        return ModelUnavailable("timed out", profile="large")

    harness.model.script(TaskRole.VERIFIER, hang_until_deadline)
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.verification_status is VerificationStatus.UNVERIFIED_DEADLINE
    assert result.exhausted_limit is ExhaustedLimit.WALL_CLOCK
    assert result.outcome is Outcome.PARTIAL_BUDGET  # the threshold passed before the cap
    [h1] = harness.rca.hypotheses
    assert h1.score_adjusted == Decimal("0.490")
    assert h1.confidence_band is ConfidenceBand.LOW
    assert h1.verifier_verdict is VerifierVerdict.NOT_VERIFIED
    assert harness.end.excluded_from_accuracy is True
    assert "UNVERIFIED - partial" in harness.rca.report.rendered_markdown
    assert harness.rca.report.rendered_json["label"] == "UNVERIFIED - partial"
    # A deadline-unverified RCA is still posted, with the label (R1).
    assert harness.publisher.published == [(harness.investigation_id, 1)]


async def test_unavailable_source_becomes_a_limitation(harness, canned) -> None:
    harness.recordings = canned.recordings(logs_down=True)
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    # E3 errored: the analyst is asked once more, then RANK drops the citation (FR-011).
    harness.model.default(
        TaskRole.ANALYST, canned.hypotheses(canned.hypothesis(citations=("E2", "E3")))
    )
    harness.model.script(TaskRole.VERIFIER, canned.finding())
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    logs = harness.store.evidence[2]
    assert logs.label == "E3"
    assert logs.status is EvidenceStatus.ERROR
    [limitation] = [lim for lim in harness.end.limitations if lim.source == canned.LOGS]
    assert limitation.problem is LimitationProblem.SOURCE_UNAVAILABLE
    # The errored item is not citable: only E2 remains as a citation (FR-011).
    assert [c.evidence_label for c in harness.rca.hypotheses[0].citations] == ["E2"]
    assert "logs-main" in harness.rca.report.rendered_markdown
    assert "Limitations" in harness.rca.report.rendered_markdown
    assert harness.rca.report.rendered_json["limitations"][0]["problem"] == "SOURCE_UNAVAILABLE"


async def test_cancelled_token_halts_and_never_publishes(harness, canned) -> None:
    token = CancelToken()
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    harness.model.script(TaskRole.ANALYST, canned.hypotheses(canned.hypothesis()))
    in_flight = asyncio.Event()

    async def hang(_prompt):
        in_flight.set()
        token.cancel("KILL_SWITCH")
        await asyncio.sleep(3600)  # interrupted by task cancellation, not waited out

    harness.model.script(TaskRole.VERIFIER, hang)

    result = await asyncio.wait_for(harness.run(token), timeout=10)

    assert in_flight.is_set()
    assert result.status is InvestigationStatus.HALTED
    assert result.reason == "KILL_SWITCH"
    assert result.verification_status is VerificationStatus.UNVERIFIED_KILL_SWITCH
    assert harness.publisher.published == []
    assert (
        harness.investigations.rows[harness.investigation_id].status is InvestigationStatus.HALTED
    )
    # The partial RCA exists for the UI only.
    assert harness.rca.report.rendered_json["halted"] is True
    assert harness.rca.report.rendered_json["label"] == "UNVERIFIED - partial"
    assert harness.rca.hypotheses[0].score_adjusted <= Decimal("0.49")
    assert harness.end.excluded_from_accuracy is True
    [halt] = [
        s for s in harness.steps_of(TraceStepType.KILL_SWITCH) if s.content.get("event") == "HALTED"
    ]
    assert halt.content["reason"] == "KILL_SWITCH"
    assert halt.phase is TracePhase.CONTROL
    assert [e.status for e in harness.sink.ended] == [InvestigationStatus.HALTED]
    # No summarizer call for a halted run.
    assert TaskRole.SUMMARIZER not in harness.model.roles_called()


async def test_kill_switch_engaged_mid_run_halts_before_verify(harness, canned) -> None:
    harness.model.script(TaskRole.PLANNER, canned.plan(canned.metrics_intent()))

    def analyst_then_switch(_prompt):
        harness.state.apply_snapshot({GLOBAL_SCOPE: True})
        return canned.hypotheses(canned.hypothesis(citations=("E2",)))

    harness.model.script(TaskRole.ANALYST, analyst_then_switch)

    result = await harness.run()

    assert result.status is InvestigationStatus.HALTED
    assert result.reason == "KILL_SWITCH"
    assert result.verification_status is VerificationStatus.UNVERIFIED_KILL_SWITCH
    assert TaskRole.VERIFIER not in harness.model.roles_called()
    assert harness.publisher.published == []
    assert any(lim.problem is LimitationProblem.KILL_SWITCH for lim in harness.end.limitations)


async def test_unconfirmed_kill_switch_halts_with_its_own_reason(harness, canned) -> None:
    def planner_then_unconfirmed(_prompt):
        harness.state.mark_read_failed()
        return canned.plan(canned.metrics_intent())

    harness.model.script(TaskRole.PLANNER, planner_then_unconfirmed)

    result = await harness.run()

    assert result.status is InvestigationStatus.HALTED
    assert result.reason == "KILL_SWITCH_UNCONFIRMED"
    assert harness.publisher.published == []


async def test_queued_investigation_is_moved_to_running_first(harness, canned) -> None:
    row = harness.investigations.rows[harness.investigation_id]
    harness.investigations.rows[harness.investigation_id] = row.model_copy(
        update={"status": InvestigationStatus.QUEUED}
    )
    harness.script_happy_path()

    await harness.run()

    assert harness.investigations.transitions[0] == (
        InvestigationStatus.QUEUED,
        InvestigationStatus.RUNNING,
    )


async def test_auto_resolved_group_is_noted(harness, canned) -> None:
    harness.alerts.alerts[harness.investigation_id] = [harness.alert(status=AlertStatus.RESOLVED)]
    harness.script_happy_path()

    await harness.run()

    assert harness.end.auto_resolved is True
    assert harness.rca.report.rendered_json["autoResolved"] is True


async def test_no_supported_hypothesis_is_insufficient_evidence(harness, canned) -> None:
    harness.model.script(TaskRole.PLANNER, canned.plan(canned.metrics_intent()))
    harness.model.script(TaskRole.ANALYST, canned.hypotheses())
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert result.verification_status is VerificationStatus.NOT_APPLICABLE
    assert harness.rca.report.sources_checked
    assert harness.rca.report.manual_next_steps
    assert TaskRole.VERIFIER not in harness.model.roles_called()
    assert harness.publisher.published


async def test_worker_shutdown_cancellation_propagates_and_is_not_halted(harness, canned) -> None:
    harness.model.script(TaskRole.PLANNER, canned.plan(canned.metrics_intent()))
    started = asyncio.Event()

    async def hang(_prompt):
        started.set()
        await asyncio.sleep(3600)

    harness.model.script(TaskRole.ANALYST, hang)
    task = asyncio.ensure_future(harness.run())
    await asyncio.wait_for(started.wait(), timeout=10)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    # Left RUNNING for the queue's lease expiry to re-queue; nothing published or ended.
    assert (
        harness.investigations.rows[harness.investigation_id].status is InvestigationStatus.RUNNING
    )
    assert harness.store.ends == []
    assert harness.publisher.published == []


async def test_setup_failure_still_ends_failed(harness, canned) -> None:
    async def broken_open(*_args):
        raise RuntimeError("no connector")

    harness.access.open = broken_open  # type: ignore[method-assign]

    result = await harness.run()

    assert result.status is InvestigationStatus.FAILED
    assert result.reason == "SETUP_FAILED"
    assert (
        harness.investigations.rows[harness.investigation_id].status is InvestigationStatus.FAILED
    )
    assert harness.end.status is InvestigationStatus.FAILED


async def test_run_claimed_fits_the_queue_callable(harness, canned) -> None:
    from roottrail_investigation.queue.queue_repository import ClaimedInvestigation

    harness.script_happy_path()
    claim = ClaimedInvestigation(
        id=harness.investigation_id,
        service_id=harness.service.id,
        severity_rank=1,
        first_alert_at=canned.NOW,
        started_at=canned.NOW,
        lease_owner="w1",
        lease_expires_at=canned.NOW + timedelta(minutes=5),
    )

    assert await harness.pipeline().run_claimed(claim) is None
    assert (
        harness.investigations.rows[harness.investigation_id].status
        is InvestigationStatus.COMPLETED
    )


async def test_phases_are_logged_with_ids_and_timings_only(
    harness, canned, caplog: pytest.LogCaptureFixture
) -> None:
    """T098: the worker logs every phase start/end (ids, phase, status, duration; no content)."""
    caplog.set_level(logging.INFO, logger="roottrail_investigation.pipeline.investigation_pipeline")
    harness.script_happy_path()

    await harness.run()

    records = [r for r in caplog.records if r.name.endswith("investigation_pipeline")]
    ended = [r for r in records if r.getMessage() == "investigation phase ended"]
    phases = [r.__dict__["phase"] for r in ended]
    for phase in ("CONTEXT", "PLAN", "GATHER", "HYPOTHESIZE", "VERIFY", "REPORT", "DELIVER"):
        assert phase in phases
    for record in ended:
        assert record.__dict__["investigation_id"] == harness.investigation_id
        assert record.__dict__["status"] == "ok"
        assert isinstance(record.__dict__["duration_ms"], int)
    [run_ended] = [r for r in records if r.getMessage() == "investigation run ended"]
    assert run_ended.__dict__["status"] == InvestigationStatus.COMPLETED.value
    allowed = {"investigation_id", "phase", "status", "error", "duration_ms"}
    standard = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message"}
    for record in records:
        assert set(record.__dict__) - standard <= allowed
