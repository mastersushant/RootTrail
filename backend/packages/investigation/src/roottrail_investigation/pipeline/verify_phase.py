"""VERIFY (model: ``verifier``, adversarial; research R1 step 6, FR-012, FR-037, Principle II).

* First pass: the leading hypothesis and every hypothesis within ``conflict_margin`` of it (at most
  ``verifier_max_targets``). For each, the verifier lists the predictions the hypothesis implies,
  checks them against the evidence and may request falsification queries, which run through the
  same ``QueryPlanExecutor`` (policy-checked) in phase VERIFY, i.e. spending only what is left of
  the verifier reserve; it then gives its final verdict on the enlarged evidence.
* Refuted leader: if, after the first pass, a hypothesis VERIFY did not examine would become rank
  1, one more bounded pass runs on that new leader from the remaining reserve and within the
  deadline. If it cannot run, the calibrator reports ``INSUFFICIENT_EVIDENCE`` (rank 1 is never a
  ``NOT_VERIFIED`` hypothesis in a ``VERIFIED`` RCA).
* Each finding is a ``VERIFIER_FINDING`` trace step.
* Only the hard deadline (wall clock of the VERIFY phase) before the leader has a finding makes the
  run ``UNVERIFIED_DEADLINE``; the kill switch propagates (``KillSwitchEngaged``) to the
  orchestrator, which labels it ``UNVERIFIED_KILL_SWITCH``.
"""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from roottrail_domain.model import ExhaustedLimit, TracePhase, TraceStepType, VerificationStatus
from roottrail_investigation.pipeline.model_calls import (
    ModelCaller,
    ModelPhaseFailed,
    ModelUnavailableError,
)
from roottrail_investigation.pipeline.prompt_envelope import load_template
from roottrail_investigation.pipeline.prompt_sections import evidence_blocks, framing
from roottrail_investigation.pipeline.query_plan_executor import QueryPlanExecutor
from roottrail_investigation.pipeline.rank_calibrator import (
    Candidate,
    clean_candidates,
    order_candidates,
)
from roottrail_investigation.pipeline.records import LimitationProblem
from roottrail_investigation.pipeline.run_context import RunContext
from roottrail_investigation.pipeline.schemas import (
    VerifierFinding,
    check_verifier_finding,
)
from roottrail_llm.profiles import TaskRole
from roottrail_safety.budget import BudgetExhausted

__all__ = ["SecondPass", "VerifyPhase", "VerifyResult"]

_PHASE = TracePhase.VERIFY


class SecondPass(StrEnum):
    NOT_NEEDED = "NOT_NEEDED"
    RAN = "RAN"
    NOT_RUN = "NOT_RUN"


@dataclass
class VerifyResult:
    findings: dict[int, VerifierFinding] = field(default_factory=dict[int, VerifierFinding])
    """Final finding per candidate number."""
    skipped: VerificationStatus | None = None
    """``UNVERIFIED_DEADLINE`` when the deadline hit before the leader had a finding."""
    second_pass: SecondPass = SecondPass.NOT_NEEDED
    exhausted: ExhaustedLimit | None = None
    model_unavailable: ModelUnavailableError | None = None


class _Deadline(Exception):  # noqa: N818 - internal signal
    pass


class VerifyPhase:
    def __init__(self, caller: ModelCaller, executor: QueryPlanExecutor) -> None:
        self._caller = caller
        self._executor = executor

    async def run(self, run: RunContext, candidates: Sequence[Candidate]) -> VerifyResult:
        result = VerifyResult()
        kept, _ = clean_candidates(candidates, run.evidence.citable_labels)
        if not kept:
            return result
        left = run.time_left(_PHASE).total_seconds()
        if left <= 0:
            result.skipped = VerificationStatus.UNVERIFIED_DEADLINE
            result.exhausted = ExhaustedLimit.WALL_CLOCK
            await run.note(_PHASE, {"event": "VERIFY_SKIPPED", "reason": "DEADLINE"})
            return result
        try:
            async with asyncio.timeout(left):
                await self._passes(run, kept, result)
        except (_Deadline, TimeoutError):
            result.exhausted = ExhaustedLimit.WALL_CLOCK
            leader = order_candidates(kept, {})[0][0]
            if leader.number not in result.findings:
                result.skipped = VerificationStatus.UNVERIFIED_DEADLINE
                await run.note(_PHASE, {"event": "VERIFY_SKIPPED", "reason": "DEADLINE"})
            elif self._needs_second_pass(kept, result) and result.second_pass is not SecondPass.RAN:
                result.second_pass = SecondPass.NOT_RUN
        if result.second_pass is SecondPass.NOT_RUN:
            run.limit(
                "verifier",
                LimitationProblem.SECOND_VERIFICATION_NOT_RUN,
                "the leading hypothesis was refuted and the next one could not be verified"
                " within the verifier reserve",
            )
        return result

    @staticmethod
    def _needs_second_pass(kept: Sequence[Candidate], result: VerifyResult) -> bool:
        top = order_candidates(kept, result.findings)[0][0]
        return top.number not in result.findings

    async def _passes(
        self, run: RunContext, kept: Sequence[Candidate], result: VerifyResult
    ) -> None:
        ordered = order_candidates(kept, {})
        leader_raw = ordered[0][0].raw
        margin = run.settings.conflict_margin
        targets = [
            (rank, candidate)
            for rank, (candidate, _, _) in enumerate(ordered, start=1)
            if rank == 1 or leader_raw - candidate.raw <= margin
        ][: run.settings.verifier_max_targets]
        budget = _FalsificationBudget(run.settings.verifier_max_falsification_queries)
        for rank, candidate in targets:
            if not await self._examine(run, candidate, rank, 1, result, budget):
                return
        if not self._needs_second_pass(kept, result):
            return
        top = order_candidates(kept, result.findings)[0][0]
        result.second_pass = SecondPass.NOT_RUN
        await run.note(_PHASE, {"event": "SECOND_PASS", "hypothesis": top.number})
        if await self._examine(run, top, 1, 2, result, budget) and top.number in result.findings:
            result.second_pass = SecondPass.RAN

    async def _examine(
        self,
        run: RunContext,
        candidate: Candidate,
        rank: int,
        pass_no: int,
        result: VerifyResult,
        budget: "_FalsificationBudget",
    ) -> bool:
        """Verify one hypothesis; ``False`` when VERIFY must stop (budget)."""
        run.cancel.raise_if_cancelled()
        try:
            finding = await self._ask(run, candidate, rank)
            if finding is None:
                return True
            result.findings[candidate.number] = finding
            await self._record(run, candidate, rank, pass_no, finding, final=False)
            plan = finding.falsification_queries
            if plan is None or not plan.intents or budget.left == 0:
                return True
            intents = list(plan.intents[: budget.left])
            budget.left -= len(intents)
            before = len(run.evidence)
            try:
                await self._executor.execute(run, _PHASE, intents)
            except BudgetExhausted as exc:
                result.exhausted = result.exhausted or exc.limit
                if exc.limit is ExhaustedLimit.WALL_CLOCK:
                    raise _Deadline from None
            if len(run.evidence) == before:
                return True
            final = await self._ask(run, candidate, rank, follow_up=True)
            if final is not None:
                result.findings[candidate.number] = final
                await self._record(run, candidate, rank, pass_no, final, final=True)
            return True
        except BudgetExhausted as exc:
            result.exhausted = result.exhausted or exc.limit
            if exc.limit is ExhaustedLimit.WALL_CLOCK:
                raise _Deadline from None
            await run.note(_PHASE, {"event": "VERIFY_BUDGET_EXHAUSTED", "limit": exc.limit.value})
            return False
        except ModelUnavailableError as exc:
            if exc.exhausted is ExhaustedLimit.WALL_CLOCK:
                run.limit(
                    "model",
                    LimitationProblem.MODEL_UNAVAILABLE,
                    "the verifier model was unavailable until the deadline",
                )
                raise _Deadline from None
            raise

    async def _ask(
        self, run: RunContext, candidate: Candidate, rank: int, *, follow_up: bool = False
    ) -> VerifierFinding | None:
        hypothesis = candidate.hypothesis
        text = (
            f"claim: {hypothesis.claim}\nmechanism: {hypothesis.mechanism}\n"
            f"category: {hypothesis.category.value}\ncites: {', '.join(hypothesis.citations)}\n"
            f"analyst confidence: {hypothesis.confidence:.2f}"
        )
        task = (
            f"Task: try to falsify the hypothesis H{rank} below (hypothesisRank={rank})."
            if not follow_up
            else f"Task: your falsification queries for H{rank} (hypothesisRank={rank}) have run;"
            " their results are in the evidence below. Give your final verdict without further"
            " falsificationQueries."
        )
        labels = run.evidence.labels
        sections = [
            task,
            framing(run, _PHASE),
            evidence_blocks(run),
            "Hypothesis under test:\n" + run.envelope.hypothesis(f"H{rank}", run.redact(text)),
        ]
        try:
            reply = await self._caller.call(
                run,
                _PHASE,
                TaskRole.VERIFIER,
                load_template("verifier"),
                sections,
                VerifierFinding,
                lambda out: check_verifier_finding(out, labels, rank),
                lenient_checks=True,
            )
        except ModelPhaseFailed as exc:
            await run.note(_PHASE, {"event": "VERIFY_FAILED_SOFT", "problem": exc.problem})
            return None
        return self._sanitised(reply.output, labels, rank, follow_up=follow_up)

    @staticmethod
    def _sanitised(
        finding: VerifierFinding, labels: frozenset[str], rank: int, *, follow_up: bool
    ) -> VerifierFinding:
        predictions = [
            p.model_copy(update={"evidence": [e for e in p.evidence if e in labels]})
            for p in finding.predictions
        ]
        return finding.model_copy(
            update={
                "hypothesis_rank": rank,
                "predictions": predictions,
                "contradicting_evidence": [
                    e for e in finding.contradicting_evidence if e in labels
                ],
                "falsification_queries": None if follow_up else finding.falsification_queries,
            }
        )

    @staticmethod
    async def _record(
        run: RunContext,
        candidate: Candidate,
        rank: int,
        pass_no: int,
        finding: VerifierFinding,
        *,
        final: bool,
    ) -> None:
        await run.note(
            _PHASE,
            {
                "hypothesis": candidate.number,
                "rank": rank,
                "verifyRound": pass_no,
                "afterFalsificationQueries": final,
                "verdict": finding.verdict,
                "predictions": [p.model_dump(mode="json") for p in finding.predictions],
                "contradictingEvidence": list(finding.contradicting_evidence),
                "falsificationQueries": (
                    len(finding.falsification_queries.intents)
                    if finding.falsification_queries
                    else 0
                ),
                "notes": finding.notes,
            },
            actor="verifier",
            step_type=TraceStepType.VERIFIER_FINDING,
        )


@dataclass
class _FalsificationBudget:
    left: int
