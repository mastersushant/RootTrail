"""HYPOTHESIZE (model: ``analyst``, no tools; research R1 step 5, FR-010).

At most 5 hypotheses, each with a non-empty citation list of this investigation's citable
evidence labels (checked deterministically; one retry with the error, after which RANK
drops what still does not resolve), a ``category`` from the
import ``rootCauseCategory`` enum (enforced by the schema) and an optional memory lead
(``fromMemoryEntry``: the lead id ``M<n>`` or the memory entry id) that is kept only if it names
a lead actually offered. A reply invalid twice fails soft: no hypotheses (FR-013).

Memory leads (similar past incidents, FR-015) are offered as ``LEAD`` data blocks; only this phase
also gets each lead's redacted postmortem excerpt, inside the same nonce-delimited block (R2,
FR-008, FR-043, US6-6). A lead is a hint: the hypothesis must still cite current evidence.
"""

import uuid

from roottrail_domain.model import TracePhase
from roottrail_investigation.pipeline.model_calls import ModelCaller, ModelPhaseFailed
from roottrail_investigation.pipeline.prompt_envelope import load_template
from roottrail_investigation.pipeline.prompt_sections import evidence_blocks, framing, lead_blocks
from roottrail_investigation.pipeline.rank_calibrator import Candidate
from roottrail_investigation.pipeline.run_context import RunContext
from roottrail_investigation.pipeline.schemas import HypothesisSet, check_hypothesis_set
from roottrail_llm.profiles import TaskRole

__all__ = ["HypothesizePhase"]

_MAX_HYPOTHESES = 5


def _lead_entry(run: RunContext, reference: str | None) -> uuid.UUID | None:
    if not reference:
        return None
    ref = reference.strip()
    for lead in run.leads:
        if ref == lead.lead_id or ref.lower() == str(lead.memory_entry_id):
            return lead.memory_entry_id
    return None


class HypothesizePhase:
    def __init__(self, caller: ModelCaller) -> None:
        self._caller = caller

    async def run(self, run: RunContext) -> list[Candidate]:
        phase = TracePhase.HYPOTHESIZE
        citable = run.evidence.citable_labels
        if not citable:
            await run.note(phase, {"event": "NO_CITABLE_EVIDENCE"})
            return []
        sections = [
            "Task: propose root-cause hypotheses for this alert group from the evidence below."
            f" Citable evidence ids: {', '.join(sorted(citable, key=lambda s: int(s[1:])))}.",
            framing(run, phase),
            evidence_blocks(run),
            lead_blocks(run, with_postmortem=True),
        ]
        try:
            reply = await self._caller.call(
                run,
                phase,
                TaskRole.ANALYST,
                load_template("analyst"),
                sections,
                HypothesisSet,
                lambda out: check_hypothesis_set(out, citable),
                lenient_checks=True,
            )
        except ModelPhaseFailed as exc:
            await run.note(phase, {"event": "HYPOTHESIZE_FAILED_SOFT", "problem": exc.problem})
            return []
        candidates = [
            Candidate(
                number=number,
                hypothesis=hypothesis,
                from_memory_entry_id=_lead_entry(run, hypothesis.from_memory_entry),
            )
            for number, hypothesis in enumerate(reply.output.hypotheses[:_MAX_HYPOTHESES], 1)
        ]
        await run.note(
            phase,
            {
                "event": "HYPOTHESES",
                "count": len(candidates),
                "insufficientEvidence": bool(reply.output.insufficient_evidence),
            },
        )
        return candidates
