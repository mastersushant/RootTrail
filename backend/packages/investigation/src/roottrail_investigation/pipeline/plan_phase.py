"""PLAN and REFINE (model: ``planner``, no tools; research R1 steps 2 and 4).

The planner only emits a ``QueryPlan``; the ``QueryPlanExecutor`` decides what runs. A plan that
is invalid after one retry fails soft: no (further) gathering.
"""

from roottrail_domain.model import TracePhase
from roottrail_investigation.pipeline.model_calls import ModelCaller, ModelPhaseFailed
from roottrail_investigation.pipeline.prompt_envelope import load_template
from roottrail_investigation.pipeline.prompt_sections import evidence_blocks, framing, lead_blocks
from roottrail_investigation.pipeline.run_context import RunContext
from roottrail_investigation.pipeline.schemas import QueryPlan
from roottrail_llm.profiles import TaskRole

__all__ = ["PlanPhase"]


class PlanPhase:
    def __init__(self, caller: ModelCaller) -> None:
        self._caller = caller

    async def plan(self, run: RunContext, phase: TracePhase, round_no: int) -> QueryPlan | None:
        """The next plan, or ``None`` when the planner failed soft."""
        task = (
            "Task: propose the first read-only queries to investigate this alert group."
            if phase is TracePhase.PLAN
            else "Task: given the evidence so far, propose further read-only queries, or set"
            " done=true if the evidence suffices or nothing useful is left to query."
        )
        sections = [
            task,
            f"Round {round_no} of at most {run.service.budget.max_rounds}.",
            framing(run, phase),
            evidence_blocks(run),
            lead_blocks(run),
        ]
        try:
            reply = await self._caller.call(
                run, phase, TaskRole.PLANNER, load_template("planner"), sections, QueryPlan
            )
        except ModelPhaseFailed as exc:
            await run.note(phase, {"event": "PLAN_FAILED_SOFT", "problem": exc.problem})
            return None
        return reply.output
