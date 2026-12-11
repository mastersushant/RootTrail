"""The investigation orchestrator: an explicit, plain-Python state machine (research R1, R5, R11,
R25; data-model.md ``Investigation.status``; FR-013, FR-014, FR-016, FR-037).

Phases::

    CONTEXT ─► PLAN ─► GATHER ─┐  (rounds ≤ Service.budget_max_rounds)
                ▲              │
                └── REFINE ◄───┘
                        │  budget exhausted anywhere before VERIFY: short-circuit
                        ▼
                  HYPOTHESIZE ─► VERIFY ─► RANK ─► REPORT ─► (COMPLETED) ─► DELIVER

Status: ``QUEUED → RUNNING`` (if the worker has not already moved it) ``→ REPORTING →
COMPLETED``; ``RUNNING|REPORTING → HALTED`` (cancel token or kill switch); ``RUNNING|REPORTING →
FAILED`` (model unavailable/overloaded after bounded retries within the deadline, reason
``MODEL_UNAVAILABLE``; or an internal error). Every end state writes the run fields (outcome,
verification status, exhausted limit, limitations, usage) and calls the
``InvestigationOutcomeSink``; a ``FAILED`` or ``HALTED`` run keeps its partial RCA for the UI and
is never handed to the ``RcaPublisher``.

Budget: the ``BudgetLedger`` holds the verifier and report reserves back from every phase before
VERIFY from the start, so ordinary budget exhaustion jumps to HYPOTHESIZE → VERIFY and never skips
verification (FR-037). Only the kill switch (or the cancel token) and the hard deadline can skip
VERIFY; the RCA is then "UNVERIFIED - partial" with capped confidence.
"""

import asyncio
import contextlib
import hashlib
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Generator
from dataclasses import dataclass, field, replace
from typing import Any, Final, Protocol

from opentelemetry import trace

from roottrail_domain.clock import Clock
from roottrail_domain.errors import ConflictError, InvalidStateTransitionError, NotFoundError
from roottrail_domain.model import (
    AlertStatus,
    ExhaustedLimit,
    InvestigationEnded,
    InvestigationStatus,
    InvestigationSummary,
    Outcome,
    ServiceSnapshot,
    TracePhase,
    TraceStepType,
    Usage,
    VerificationStatus,
)
from roottrail_domain.ports import (
    AlertRepository,
    InvestigationOutcomeSink,
    InvestigationRepository,
    RcaPublisher,
    ServiceCatalog,
    SimilarIncidentFinder,
)
from roottrail_investigation.pipeline.cancellation import CancelToken, InvestigationCancelled
from roottrail_investigation.pipeline.context_phase import ContextPhase, compute_windows
from roottrail_investigation.pipeline.hypothesize_phase import HypothesizePhase
from roottrail_investigation.pipeline.injection_detector import InjectionDetector
from roottrail_investigation.pipeline.model_calls import ModelCaller, ModelUnavailableError, Sleep
from roottrail_investigation.pipeline.plan_phase import PlanPhase
from roottrail_investigation.pipeline.ports import (
    ChatGateway,
    EvidenceAccess,
    EvidenceSources,
    PipelineStore,
)
from roottrail_investigation.pipeline.prompt_envelope import PromptEnvelope, templates_fingerprint
from roottrail_investigation.pipeline.query_plan_executor import QueryPlanExecutor
from roottrail_investigation.pipeline.rank_calibrator import Calibration, Candidate, RankCalibrator
from roottrail_investigation.pipeline.records import (
    InvestigationEnd,
    InvestigationStart,
    LimitationProblem,
)
from roottrail_investigation.pipeline.report_phase import ReportPhase, ReportRequest
from roottrail_investigation.pipeline.run_context import RunContext
from roottrail_investigation.pipeline.schemas import schemas_fingerprint
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_investigation.pipeline.verify_phase import VerifyPhase, VerifyResult
from roottrail_safety.budget import BudgetExhausted, BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import KillSwitchEngaged, KillSwitchReason
from roottrail_safety.policy import ScopeValidator
from roottrail_safety.redaction import Redactor
from roottrail_safety.trace import TraceStepDraft, TraceWriter, phase_scope

__all__ = [
    "HALT_KILL_SWITCH",
    "HALT_KILL_SWITCH_UNCONFIRMED",
    "ClaimedRun",
    "InvestigationPipeline",
    "PipelineResult",
]

_log = logging.getLogger(__name__)
_tracer = trace.get_tracer("roottrail_investigation")

HALT_KILL_SWITCH: Final = "KILL_SWITCH"
HALT_KILL_SWITCH_UNCONFIRMED: Final = "KILL_SWITCH_UNCONFIRMED"
MODEL_UNAVAILABLE: Final = "MODEL_UNAVAILABLE"
_UNVERIFIED: Final = frozenset(
    {VerificationStatus.UNVERIFIED_KILL_SWITCH, VerificationStatus.UNVERIFIED_DEADLINE}
)


@contextlib.contextmanager
def _logged_phase(investigation_id: uuid.UUID, phase: TracePhase) -> Generator[None]:
    """``phase_scope`` plus one log line per phase start and end, carrying ids, the phase, the
    duration and the error type only (T008: logs never carry content)."""
    started = time.monotonic()
    error: str | None = None
    with phase_scope(phase):
        _log.info(
            "investigation phase started",
            extra={"investigation_id": investigation_id, "phase": phase.value},
        )
        try:
            yield
        except BaseException as exc:
            error = type(exc).__name__
            raise
        finally:
            _log.info(
                "investigation phase ended",
                extra={
                    "investigation_id": investigation_id,
                    "phase": phase.value,
                    "status": "ok" if error is None else "error",
                    "error": error,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )


class ClaimedRun(Protocol):
    """What the pipeline needs from the queue's claim: the investigation id."""

    @property
    def id(self) -> uuid.UUID: ...


class PipelineStateConflict(ConflictError):  # noqa: N818 - reads as a fact
    """The investigation's status changed under the pipeline (e.g. its lease was taken over)."""


@dataclass(frozen=True, slots=True)
class PipelineResult:
    investigation_id: uuid.UUID
    status: InvestigationStatus
    outcome: Outcome | None
    verification_status: VerificationStatus | None
    exhausted_limit: ExhaustedLimit | None
    rca_version: int | None
    published: bool
    reason: str | None = None


@dataclass
class _Progress:
    """What the phases produced so far (kept when the work task is cancelled)."""

    status: InvestigationStatus = InvestigationStatus.RUNNING
    candidates: list[Candidate] = field(default_factory=list[Candidate])
    verify: VerifyResult | None = None
    exhausted: ExhaustedLimit | None = None

    def exhaust(self, limit: ExhaustedLimit | None) -> None:
        if self.exhausted is None and limit is not None:
            self.exhausted = limit


def _halt_reason(exc: KillSwitchEngaged) -> str:
    if exc.reason is KillSwitchReason.UNCONFIRMED:
        return HALT_KILL_SWITCH_UNCONFIRMED
    return HALT_KILL_SWITCH


def model_routing_version(settings: PipelineSettings) -> str:
    """Hash of the model routes, prompt template ids and output schemas in force (replay)."""
    material = "|".join(
        (settings.routes_fingerprint, templates_fingerprint(), schemas_fingerprint())
    )
    return "mr-" + hashlib.sha256(material.encode()).hexdigest()[:24]


class InvestigationPipeline:
    def __init__(
        self,
        *,
        gateway: ChatGateway,
        investigations: InvestigationRepository,
        alerts: AlertRepository,
        services: ServiceCatalog,
        memory: SimilarIncidentFinder,
        outcome_sink: InvestigationOutcomeSink,
        publisher: RcaPublisher,
        store: PipelineStore,
        evidence_access: EvidenceAccess,
        writer: TraceWriter,
        redactor: Redactor,
        clock: Clock,
        budget_settings: BudgetSettings,
        settings: PipelineSettings | None = None,
        sleep: Sleep = asyncio.sleep,
        investigation_url: str | None = None,
        nonce_factory: Callable[[], str | None] = lambda: None,
    ) -> None:
        self._settings = settings or PipelineSettings()
        self._investigations = investigations
        self._alerts = alerts
        self._services = services
        self._outcome_sink = outcome_sink
        self._publisher = publisher
        self._store = store
        self._evidence_access = evidence_access
        self._writer = writer
        self._redactor = redactor
        self._clock = clock
        self._budget_settings = budget_settings
        self._nonce_factory = nonce_factory
        caller = ModelCaller(gateway, self._settings, sleep)
        executor = QueryPlanExecutor(ScopeValidator(clock))
        self._context = ContextPhase(alerts, memory)
        self._plan = PlanPhase(caller)
        self._executor = executor
        self._hypothesize = HypothesizePhase(caller)
        self._verify = VerifyPhase(caller, executor)
        self._calibrator = RankCalibrator(
            self._settings.unverified_confidence_cap, self._settings.conflict_margin
        )
        self._report = ReportPhase(caller, investigation_url)
        self._routing_version = model_routing_version(self._settings)

    # -- entry point -------------------------------------------------------------------------

    async def run(
        self, investigation_id: uuid.UUID, cancel: CancelToken | None = None
    ) -> PipelineResult:
        """Run one investigation to an end state. ``cancel`` is the worker's handle (T106)."""
        token = cancel or CancelToken()
        started = time.monotonic()
        _log.info("investigation run started", extra={"investigation_id": investigation_id})
        try:
            result = await self._run(investigation_id, token)
        except BaseException as exc:
            _log.info(
                "investigation run ended",
                extra={
                    "investigation_id": investigation_id,
                    "status": "error",
                    "error": type(exc).__name__,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            raise
        _log.info(
            "investigation run ended",
            extra={
                "investigation_id": investigation_id,
                "status": result.status.value,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        return result

    async def _run(self, investigation_id: uuid.UUID, token: CancelToken) -> PipelineResult:
        investigation = await self._investigations.get(investigation_id)
        if investigation is None:
            raise NotFoundError(f"investigation {investigation_id} not found")
        await self._start(investigation)
        service = await self._services.get(investigation.service_id)
        progress = _Progress()
        if service is None:
            return await self._fail_without_run(investigation, "SERVICE_NOT_FOUND")
        with _tracer.start_as_current_span(
            "roottrail.investigation",
            attributes={
                "roottrail.investigation.id": str(investigation_id),
                "roottrail.service.key": service.key,
            },
        ) as span:
            context = span.get_span_context()
            otel_trace_id = f"{context.trace_id:032x}" if context.is_valid else None
            ledger = BudgetLedger(
                service.budget, self._budget_settings, self._clock, started_at=self._clock.now()
            )
            try:
                sources = await self._evidence_access.open(service, investigation_id, ledger)
                await self._store.record_start(
                    InvestigationStart(
                        investigation_id=investigation_id,
                        started_at=self._clock.now(),
                        budget_snapshot=ledger.snapshot(),
                        model_routing_version=self._routing_version,
                        otel_trace_id=otel_trace_id,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - always end in a terminal status
                _log.exception("investigation setup failed", extra={"error": type(exc).__name__})
                return await self._fail_without_run(investigation, "SETUP_FAILED")
            run = self._run_context(investigation, service, ledger, sources, token)
            try:
                await self._race(token, self._investigate(run, progress))
                calibration = self._rank(run, progress)
                return await self._complete(run, progress, calibration, token)
            except InvestigationCancelled as exc:
                return await self._halt(run, progress, exc.reason)
            except KillSwitchEngaged as exc:
                return await self._halt(run, progress, _halt_reason(exc))
            except ModelUnavailableError as exc:
                progress.exhaust(exc.exhausted)
                return await self._fail(run, progress, MODEL_UNAVAILABLE, exc.reason)
            except PipelineStateConflict:
                raise
            except Exception as exc:  # noqa: BLE001 - any other failure ends the run as FAILED
                _log.exception("investigation failed", extra={"error": type(exc).__name__})
                return await self._fail(run, progress, "INTERNAL_ERROR", type(exc).__name__)

    async def run_claimed(self, claim: ClaimedRun, cancel: CancelToken | None = None) -> None:
        """Adapter for the queue's ``RunInvestigation`` callable (``ClaimedInvestigation`` fits).

        Every return leaves the investigation terminal. A shutdown ``asyncio.CancelledError``
        propagates untouched (the queue re-queues via lease expiry); only a fired ``cancel``
        token (kill switch / operator halt) ends the run as ``HALTED``.
        """
        await self.run(claim.id, cancel)

    # -- setup -------------------------------------------------------------------------------

    async def _start(self, investigation: InvestigationSummary) -> None:
        if investigation.status is InvestigationStatus.RUNNING:
            return
        if investigation.status is not InvestigationStatus.QUEUED:
            raise InvalidStateTransitionError(
                "Investigation", investigation.status.value, InvestigationStatus.RUNNING.value
            )
        await self._transition(
            investigation.id, InvestigationStatus.QUEUED, InvestigationStatus.RUNNING
        )

    def _run_context(
        self,
        investigation: InvestigationSummary,
        service: ServiceSnapshot,
        ledger: BudgetLedger,
        sources: EvidenceSources,
        token: CancelToken,
    ) -> RunContext:
        now = self._clock.now()
        return RunContext(
            investigation_id=investigation.id,
            service=service,
            ledger=ledger,
            envelope=PromptEnvelope(self._nonce_factory()),
            sources=sources,
            clock=self._clock,
            writer=self._writer,
            redactor=self._redactor,
            detector=InjectionDetector(self._writer),
            store=self._store,
            settings=self._settings,
            cancel=token,
            windows=compute_windows(
                now, investigation.first_alert_at, sources.scope, service.budget.wall_clock_s
            ),
        )

    async def _transition(
        self,
        investigation_id: uuid.UUID,
        expected: InvestigationStatus,
        target: InvestigationStatus,
    ) -> None:
        if not expected.can_transition_to(target):
            raise InvalidStateTransitionError("Investigation", expected.value, target.value)
        if not await self._investigations.transition(
            investigation_id, expected, target, self._clock.now()
        ):
            raise PipelineStateConflict(
                f"investigation {investigation_id} is no longer {expected.value}"
            )

    # -- cancellation ------------------------------------------------------------------------

    @staticmethod
    async def _race[T](token: CancelToken, work: Coroutine[Any, Any, T]) -> T:
        """Run ``work`` as a task; when the token fires, cancel it (interrupting the in-flight
        model or connector call) and raise ``InvestigationCancelled``."""
        task = asyncio.ensure_future(work)
        watcher = asyncio.ensure_future(token.wait())
        try:
            await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not task.done() and not watcher.done():  # outer cancellation
                task.cancel()
                watcher.cancel()
        if task.done():
            watcher.cancel()
            return task.result()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise InvestigationCancelled(token.reason or "CANCELLED")

    # -- phases ------------------------------------------------------------------------------

    async def _checkpoint(self, run: RunContext) -> None:
        await self._store.checkpoint_usage(run.investigation_id, run.ledger.usage())
        run.cancel.raise_if_cancelled()

    async def _investigate(self, run: RunContext, progress: _Progress) -> None:
        with _logged_phase(run.investigation_id, TracePhase.CONTEXT):
            await self._context.run(run)
        await self._checkpoint(run)
        try:
            await self._gather(run)
        except BudgetExhausted as exc:
            progress.exhaust(exc.limit)
            await self._short_circuit(run, exc)
        except TimeoutError:
            progress.exhaust(ExhaustedLimit.WALL_CLOCK)
            await self._short_circuit(run, None)
        await self._checkpoint(run)
        try:
            with _logged_phase(run.investigation_id, TracePhase.HYPOTHESIZE):
                progress.candidates = await self._hypothesize.run(run)
        except BudgetExhausted as exc:
            progress.exhaust(exc.limit)
            await run.note(
                TracePhase.HYPOTHESIZE,
                {"event": "HYPOTHESIZE_SKIPPED", "limit": exc.limit.value},
                step_type=TraceStepType.BUDGET_EVENT,
            )
        await self._checkpoint(run)
        with _logged_phase(run.investigation_id, TracePhase.VERIFY):
            progress.verify = await self._verify.run(run, progress.candidates)
        progress.exhaust(progress.verify.exhausted)
        await self._checkpoint(run)

    def _room_for_hypothesize(self, run: RunContext) -> bool:
        tokens = run.ledger.tokens_available(TracePhase.HYPOTHESIZE)
        seconds = run.time_left(TracePhase.HYPOTHESIZE).total_seconds()
        return (
            tokens >= self._settings.hypothesize_floor_tokens
            and seconds >= self._settings.hypothesize_floor_seconds
        )

    async def _gather(self, run: RunContext) -> None:
        """PLAN → GATHER, then REFINE → GATHER while rounds, budget and the plan allow."""
        phase = TracePhase.PLAN
        round_no = 0
        while True:
            run.cancel.raise_if_cancelled()
            if not self._room_for_hypothesize(run):
                await run.note(phase, {"event": "GATHER_STOPPED", "reason": "HYPOTHESIZE_FLOOR"})
                return
            if not run.ledger.start_round():
                return
            round_no += 1
            seconds = (
                run.time_left(TracePhase.GATHER).total_seconds()
                - self._settings.hypothesize_floor_seconds
            )
            async with asyncio.timeout(max(seconds, 0.001)):
                with _logged_phase(run.investigation_id, phase):
                    plan = await self._plan.plan(run, phase, round_no)
                if plan is None or not plan.intents:
                    return
                with _logged_phase(run.investigation_id, TracePhase.GATHER):
                    await self._executor.execute(run, TracePhase.GATHER, plan.intents)
            await self._checkpoint(run)
            if plan.done:
                return
            phase = TracePhase.REFINE

    async def _short_circuit(self, run: RunContext, exc: BudgetExhausted | None) -> None:
        limit = exc.limit if exc is not None else ExhaustedLimit.WALL_CLOCK
        run.limit(
            "budget",
            LimitationProblem.BUDGET_EXHAUSTED,
            f"{limit.value} limit reached while gathering; the analysis used the evidence"
            " gathered so far",
        )
        await run.note(
            exc.phase if exc is not None else TracePhase.GATHER,
            {"event": "SHORT_CIRCUIT", "limit": limit.value, "to": TracePhase.HYPOTHESIZE.value},
            step_type=TraceStepType.BUDGET_EVENT,
        )

    def _rank(
        self,
        run: RunContext,
        progress: _Progress,
        *,
        force_unverified: VerificationStatus | None = None,
    ) -> Calibration:
        verify = progress.verify
        findings = verify.findings if verify is not None else {}
        skipped = force_unverified or (verify.skipped if verify is not None else None)
        calibration = self._calibrator.calibrate(
            progress.candidates,
            run.evidence.citable_labels,
            findings,
            run.service.confidence_threshold,
            skipped=skipped,
        )
        if skipped is not None and calibration.verification_status is not skipped:
            # No hypothesis survived, but verification was still skipped: label it as such.
            calibration = replace(
                calibration, verification_status=skipped, excluded_from_accuracy=True
            )
        if skipped is not None:
            run.limit(
                "verifier",
                LimitationProblem.VERIFICATION_SKIPPED,
                "the adversarial verification did not run; confidence is capped"
                " (UNVERIFIED - partial)",
            )
        return calibration

    def _outcome(self, calibration: Calibration, progress: _Progress) -> Outcome:
        if calibration.outcome is Outcome.RCA and progress.exhausted is not None:
            return Outcome.PARTIAL_BUDGET
        return calibration.outcome

    async def _rank_step(self, run: RunContext, calibration: Calibration) -> None:
        await run.note(
            TracePhase.RANK,
            {
                "event": "RANKED",
                "outcome": calibration.outcome.value,
                "verificationStatus": calibration.verification_status.value,
                "reason": calibration.reason,
                "dropped": list(calibration.dropped),
                "ranked": [
                    {
                        "hypothesis": h.candidate.number,
                        "rank": h.rank,
                        "scoreRaw": str(h.score_raw),
                        "scoreAdjusted": str(h.score_adjusted),
                        "band": h.band.value,
                        "verdict": h.verdict.value,
                        "presentation": h.presentation.value,
                    }
                    for h in calibration.ranked
                ],
            },
        )

    async def _auto_resolved(self, run: RunContext) -> bool:
        alerts = await self._alerts.list_for_investigation(run.investigation_id)
        resolved = bool(alerts) and all(a.status is AlertStatus.RESOLVED for a in alerts)
        if resolved:
            await run.note(TracePhase.REPORT, {"event": "AUTO_RESOLVED"})
        return resolved

    # -- end states --------------------------------------------------------------------------

    async def _complete(
        self, run: RunContext, progress: _Progress, calibration: Calibration, token: CancelToken
    ) -> PipelineResult:
        await self._rank_step(run, calibration)
        outcome = self._outcome(calibration, progress)
        await self._transition(
            run.investigation_id, InvestigationStatus.RUNNING, InvestigationStatus.REPORTING
        )
        progress.status = InvestigationStatus.REPORTING
        auto_resolved = await self._auto_resolved(run)
        request = ReportRequest(calibration, outcome, progress.exhausted, auto_resolved)
        with _logged_phase(run.investigation_id, TracePhase.REPORT):
            record = await self._race(token, self._report.run(run, request))
        await self._transition(
            run.investigation_id, InvestigationStatus.REPORTING, InvestigationStatus.COMPLETED
        )
        progress.status = InvestigationStatus.COMPLETED
        await self._end(run, progress, calibration, outcome, auto_resolved=auto_resolved)
        published = await self._deliver(run, record.report.version)
        return PipelineResult(
            investigation_id=run.investigation_id,
            status=InvestigationStatus.COMPLETED,
            outcome=outcome,
            verification_status=calibration.verification_status,
            exhausted_limit=progress.exhausted,
            rca_version=record.report.version,
            published=published,
        )

    async def _deliver(self, run: RunContext, version: int) -> bool:
        try:
            with _logged_phase(run.investigation_id, TracePhase.DELIVER):
                await self._publisher.publish(run.investigation_id, version)
        except Exception as exc:  # noqa: BLE001 - delivery records its own failures (T093)
            _log.error("RCA hand-off to delivery failed", extra={"error": type(exc).__name__})
            return False
        return True

    async def _halt(self, run: RunContext, progress: _Progress, reason: str) -> PipelineResult:
        verify_ran = progress.verify is not None
        calibration = self._rank(
            run,
            progress,
            force_unverified=None if verify_ran else VerificationStatus.UNVERIFIED_KILL_SWITCH,
        )
        problem = {
            HALT_KILL_SWITCH: LimitationProblem.KILL_SWITCH,
            HALT_KILL_SWITCH_UNCONFIRMED: LimitationProblem.KILL_SWITCH_UNCONFIRMED,
        }.get(reason, LimitationProblem.HALTED)
        run.limit(
            "kill-switch", problem, f"the investigation was halted ({reason}); partial result"
        )
        await self._safely(
            run.note(
                TracePhase.CONTROL,
                {"event": "HALTED", "reason": reason, "verifyRan": verify_ran},
                step_type=TraceStepType.KILL_SWITCH,
            )
        )
        outcome = self._outcome(calibration, progress)
        version = await self._partial_report(run, progress, calibration, outcome, halted=True)
        await self._transition(run.investigation_id, progress.status, InvestigationStatus.HALTED)
        progress.status = InvestigationStatus.HALTED
        await self._end(run, progress, calibration, outcome, reason=reason)
        return PipelineResult(
            investigation_id=run.investigation_id,
            status=InvestigationStatus.HALTED,
            outcome=outcome,
            verification_status=calibration.verification_status,
            exhausted_limit=progress.exhausted,
            rca_version=version,
            published=False,
            reason=reason,
        )

    async def _fail(
        self, run: RunContext, progress: _Progress, reason: str, detail: str
    ) -> PipelineResult:
        problem = (
            LimitationProblem.MODEL_UNAVAILABLE
            if reason == MODEL_UNAVAILABLE
            else LimitationProblem.INTERNAL_ERROR
        )
        source = "model" if reason == MODEL_UNAVAILABLE else "pipeline"
        run.limit(source, problem, f"the investigation could not complete ({detail})")
        await self._safely(
            run.note(
                TracePhase.CONTROL,
                {
                    "event": "INVESTIGATION_FAILED",
                    "reason": reason,
                    "detail": detail[:100],
                    "exhaustedLimit": progress.exhausted.value if progress.exhausted else None,
                },
                step_type=TraceStepType.ERROR,
            )
        )
        empty = Calibration(
            ranked=(),
            outcome=Outcome.FAILED,
            verification_status=VerificationStatus.NOT_APPLICABLE,
            excluded_from_accuracy=False,
            dropped=(),
            conflict_next_steps=(),
            reason=reason,
        )
        version = await self._partial_report(run, progress, empty, Outcome.FAILED, halted=False)
        await self._transition(run.investigation_id, progress.status, InvestigationStatus.FAILED)
        progress.status = InvestigationStatus.FAILED
        await self._end(run, progress, None, Outcome.FAILED, reason=reason)
        return PipelineResult(
            investigation_id=run.investigation_id,
            status=InvestigationStatus.FAILED,
            outcome=Outcome.FAILED,
            verification_status=None,
            exhausted_limit=progress.exhausted,
            rca_version=version,
            published=False,
            reason=reason,
        )

    async def _fail_without_run(
        self, investigation: InvestigationSummary, reason: str
    ) -> PipelineResult:
        await self._safely(
            self._writer.step(
                TraceStepDraft(
                    investigation_id=investigation.id,
                    phase=TracePhase.CONTROL,
                    type=TraceStepType.ERROR,
                    actor="system",
                    content={"event": "INVESTIGATION_FAILED", "reason": reason},
                )
            )
        )
        await self._transition(
            investigation.id, InvestigationStatus.RUNNING, InvestigationStatus.FAILED
        )
        now = self._clock.now()
        await self._store.record_end(
            InvestigationEnd(
                investigation_id=investigation.id,
                status=InvestigationStatus.FAILED,
                outcome=Outcome.FAILED,
                verification_status=None,
                excluded_from_accuracy=False,
                exhausted_limit=None,
                limitations=[],
                usage=Usage(),
                auto_resolved=False,
                completed_at=now,
                reason=reason,
            )
        )
        await self._outcome_sink.investigation_ended(
            InvestigationEnded(
                investigation_id=investigation.id,
                service_id=investigation.service_id,
                status=InvestigationStatus.FAILED,
                outcome=Outcome.FAILED,
                ended_at=now,
            )
        )
        return PipelineResult(
            investigation_id=investigation.id,
            status=InvestigationStatus.FAILED,
            outcome=Outcome.FAILED,
            verification_status=None,
            exhausted_limit=None,
            rca_version=None,
            published=False,
            reason=reason,
        )

    async def _partial_report(
        self,
        run: RunContext,
        progress: _Progress,
        calibration: Calibration,
        outcome: Outcome,
        *,
        halted: bool,
    ) -> int | None:
        """The UI-only partial RCA of a HALTED/FAILED run (no model call, never published)."""
        request = ReportRequest(
            calibration, outcome, progress.exhausted, halted=halted, use_summarizer=False
        )
        try:
            with _logged_phase(run.investigation_id, TracePhase.REPORT):
                record = await self._report.run(run, request)
        except Exception as exc:  # noqa: BLE001 - the end state must still be recorded
            _log.error("partial RCA not stored", extra={"error": type(exc).__name__})
            return None
        return record.report.version

    async def _end(
        self,
        run: RunContext,
        progress: _Progress,
        calibration: Calibration | None,
        outcome: Outcome,
        *,
        auto_resolved: bool = False,
        reason: str | None = None,
    ) -> None:
        verification = calibration.verification_status if calibration is not None else None
        now = self._clock.now()
        await self._store.record_end(
            InvestigationEnd(
                investigation_id=run.investigation_id,
                status=progress.status,
                outcome=outcome,
                verification_status=verification,
                excluded_from_accuracy=verification in _UNVERIFIED,
                exhausted_limit=progress.exhausted,
                limitations=list(run.limitations),
                usage=run.ledger.usage(),
                auto_resolved=auto_resolved,
                completed_at=now,
                reason=reason,
            )
        )
        await self._safely(
            self._outcome_sink.investigation_ended(
                InvestigationEnded(
                    investigation_id=run.investigation_id,
                    service_id=run.service.id,
                    status=progress.status,
                    outcome=outcome,
                    verification_status=verification,
                    ended_at=now,
                )
            )
        )

    @staticmethod
    async def _safely(write: Awaitable[object]) -> None:
        try:
            await write
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - recording must not mask the end state
            _log.error("could not record a pipeline step", extra={"error": type(exc).__name__})
