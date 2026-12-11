"""T065a (pipeline side): the model endpoint is saturated, refusing or slow.

The pipeline retries with bounded exponential backoff inside the phase deadline, then ends the
investigation ``FAILED`` with reason ``MODEL_UNAVAILABLE``: never a hang, never a fabricated
hypothesis, and the partial RCA is not published.
"""

from datetime import timedelta

from roottrail_domain.model import (
    InvestigationStatus,
    Outcome,
    TraceStepType,
)
from roottrail_investigation.pipeline.records import LimitationProblem
from roottrail_llm.errors import ModelCallFailed, ModelUnavailable
from roottrail_llm.profiles import TaskRole


def busy(status_code: int | None = 503):
    return lambda _prompt: ModelUnavailable("busy", profile="large", status_code=status_code)


async def test_transient_overload_is_retried_with_backoff_and_completes(harness, canned) -> None:
    harness.model.script(TaskRole.PLANNER, busy(), busy(429), canned.plan(canned.metrics_intent()))
    harness.model.script(TaskRole.ANALYST, canned.hypotheses(canned.hypothesis(citations=("E2",))))
    harness.model.script(TaskRole.VERIFIER, canned.finding())
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.outcome is Outcome.RCA
    assert harness.sleeps == [1.0, 2.0]  # exponential, from model_backoff_initial_s
    backoffs = [
        s.content
        for s in harness.steps_of(TraceStepType.NOTE)
        if s.content.get("event") == "MODEL_RETRY_BACKOFF"
    ]
    assert [b["attempt"] for b in backoffs] == [1, 2]
    assert [b["statusCode"] for b in backoffs] == [503, 429]


async def test_persistent_overload_fails_with_model_unavailable(harness, canned) -> None:
    harness.model.script(TaskRole.PLANNER, canned.plan(canned.metrics_intent()))
    harness.model.default(TaskRole.ANALYST, busy())

    result = await harness.run()

    assert result.status is InvestigationStatus.FAILED
    assert result.outcome is Outcome.FAILED
    assert result.reason == "MODEL_UNAVAILABLE"
    # Bounded: model_max_attempts (3) calls per phase, two waits between them.
    assert harness.model.roles_called().count(TaskRole.ANALYST) == 3
    assert harness.sleeps == [1.0, 2.0]
    assert harness.publisher.published == []
    assert (
        harness.investigations.rows[harness.investigation_id].status is InvestigationStatus.FAILED
    )
    end = harness.end
    assert end.status is InvestigationStatus.FAILED
    assert end.reason == "MODEL_UNAVAILABLE"
    assert any(lim.problem is LimitationProblem.MODEL_UNAVAILABLE for lim in end.limitations)
    [failed] = [
        s
        for s in harness.steps_of(TraceStepType.ERROR)
        if s.content.get("event") == "INVESTIGATION_FAILED"
    ]
    assert failed.content["reason"] == "MODEL_UNAVAILABLE"
    # A partial report exists for the UI, without hypotheses invented from nothing.
    assert not harness.rca.hypotheses
    assert harness.rca.report.outcome is Outcome.FAILED
    assert [e.status for e in harness.sink.ended] == [InvestigationStatus.FAILED]


async def test_backoff_never_outlasts_the_phase_deadline(harness, canned) -> None:
    harness.settings = harness.settings.model_copy(
        update={"model_max_attempts": 10, "model_backoff_initial_s": 60, "model_backoff_max_s": 600}
    )
    harness.model.default(TaskRole.PLANNER, busy())

    result = await harness.run()

    assert result.status is InvestigationStatus.FAILED
    assert result.reason == "MODEL_UNAVAILABLE"
    elapsed = harness.clock.now() - canned.NOW
    assert elapsed <= timedelta(seconds=harness.service.budget.wall_clock_s)
    assert harness.model.roles_called().count(TaskRole.PLANNER) < 10


async def test_retry_after_longer_than_backoff_is_respected(harness, canned) -> None:
    def busy_retry_after(_prompt):
        return ModelUnavailable("busy", profile="large", status_code=503, retry_after_s=7.0)

    harness.model.script(TaskRole.PLANNER, busy_retry_after, canned.plan(canned.metrics_intent()))
    harness.model.script(TaskRole.ANALYST, canned.hypotheses(canned.hypothesis(citations=("E2",))))
    harness.model.script(TaskRole.VERIFIER, canned.finding())
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    # The gateway honours Retry-After itself (it fits the phase), so the pipeline need not back off.
    assert harness.sleeps == [7.0]
    assert not [
        s
        for s in harness.steps_of(TraceStepType.NOTE)
        if s.content.get("event") == "MODEL_RETRY_BACKOFF"
    ]


async def test_non_retryable_model_failure_fails_without_retry(harness, canned) -> None:
    harness.model.default(
        TaskRole.PLANNER,
        lambda _p: ModelCallFailed("bad request", profile="large", status_code=400),
    )

    result = await harness.run()

    assert result.status is InvestigationStatus.FAILED
    assert result.reason == "MODEL_UNAVAILABLE"
    assert harness.model.roles_called().count(TaskRole.PLANNER) == 1
    assert harness.sleeps == []
