"""REPORT (deterministic template + optional ``summarizer``; research R1 step 8, FR-021).

Builds one ``RcaReport`` version from the calibration: the hypotheses with their citations
(``SUPPORTS``) and the verifier's contradicting evidence (``CONTRADICTS``), similar-incident links
with their disposition, sources checked, manual next steps and limitations, rendered as JSON and
markdown by ``rca_renderer``. The optional summarizer writes at most two sentences that must
reference hypothesis ranks (``H1``..); sentences without a valid reference, and links, are
stripped. Any summarizer failure falls back to a template summary: the report never depends on it.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from roottrail_domain.model import (
    CitationRole,
    ExhaustedLimit,
    Outcome,
    TracePhase,
    VerificationStatus,
    new_id,
)
from roottrail_investigation.pipeline.model_calls import (
    ModelCaller,
    ModelPhaseFailed,
    ModelUnavailableError,
)
from roottrail_investigation.pipeline.prompt_envelope import load_template
from roottrail_investigation.pipeline.rank_calibrator import (
    Calibration,
    Presentation,
    RankedHypothesis,
    lead_dispositions,
)
from roottrail_investigation.pipeline.rca_renderer import (
    UNVERIFIED_LABEL,
    RenderInput,
    SummaryLine,
    clean_model_text,
    render_json,
    render_markdown,
)
from roottrail_investigation.pipeline.records import (
    CitationRecord,
    HypothesisRecord,
    RcaRecord,
    RcaReportRecord,
    SimilarIncidentDisposition,
    SimilarIncidentLinkRecord,
)
from roottrail_investigation.pipeline.run_context import RunContext
from roottrail_investigation.pipeline.schemas import ReportSummary
from roottrail_llm.profiles import TaskRole
from roottrail_safety.budget import BudgetExhausted

__all__ = ["ReportPhase", "ReportRequest"]

_PHASE = TracePhase.REPORT
_MAX_STEPS = 8


@dataclass(frozen=True, slots=True)
class ReportRequest:
    calibration: Calibration
    outcome: Outcome
    exhausted_limit: ExhaustedLimit | None
    auto_resolved: bool = False
    halted: bool = False
    use_summarizer: bool = True


class ReportPhase:
    def __init__(self, caller: ModelCaller, investigation_url: str | None = None) -> None:
        self._caller = caller
        self._url = investigation_url

    async def run(self, run: RunContext, request: ReportRequest) -> RcaRecord:
        calibration = request.calibration
        version = await run.store.latest_rca_version(run.investigation_id) + 1
        ids = {h.candidate.number: new_id() for h in calibration.ranked}
        hypotheses = tuple(self._hypothesis(run, h, ids, version) for h in calibration.ranked)
        similar = tuple(self._similar(run, calibration.ranked))
        summary = await self._summary(run, request, ids)
        verification = calibration.verification_status
        data = RenderInput(
            investigation_id=run.investigation_id,
            service_key=run.service.key,
            version=version,
            outcome=request.outcome,
            verification_status=verification,
            ranked=calibration.ranked,
            hypothesis_ids=ids,
            evidence={item.label: item for item in run.evidence},
            alerts=run.alerts,
            limitations=list(run.limitations),
            sources_checked=self._sources_checked(run),
            manual_next_steps=self._next_steps(run, calibration),
            similar=similar,
            summary=summary,
            exhausted_limit=request.exhausted_limit,
            auto_resolved=request.auto_resolved,
            halted=request.halted,
            investigation_url=(
                self._url.format(investigation_id=run.investigation_id) if self._url else None
            ),
        )
        report = RcaReportRecord(
            investigation_id=run.investigation_id,
            version=version,
            outcome=request.outcome,
            summary={
                "sentences": [
                    {"text": s.text, "hypothesisIds": [str(i) for i in s.hypothesis_ids]}
                    for s in summary
                ],
                "label": UNVERIFIED_LABEL if data.unverified else None,
            },
            rendered_markdown=render_markdown(data),
            rendered_json=render_json(data),
            sources_checked=tuple(data.sources_checked),
            manual_next_steps=tuple(data.manual_next_steps),
            created_at=run.clock.now(),
        )
        record = RcaRecord(report=report, hypotheses=hypotheses, similar_incidents=similar)
        await run.store.save_rca(record)
        await run.note(
            _PHASE,
            {
                "event": "RCA_RENDERED",
                "version": version,
                "outcome": request.outcome.value,
                "verificationStatus": verification.value,
                "hypotheses": len(hypotheses),
                "reason": calibration.reason,
            },
        )
        return record

    # -- parts -------------------------------------------------------------------------------

    def _hypothesis(
        self, run: RunContext, h: RankedHypothesis, ids: dict[int, uuid.UUID], version: int
    ) -> HypothesisRecord:
        citations: list[CitationRecord] = []
        seen: set[tuple[uuid.UUID, CitationRole]] = set()
        for role, labels in (
            (CitationRole.SUPPORTS, h.citations),
            (CitationRole.CONTRADICTS, h.contradicting),
        ):
            for label in labels:
                item = run.evidence.get(label)
                if item is None or (item.id, role) in seen:
                    continue
                seen.add((item.id, role))
                citations.append(
                    CitationRecord(evidence_id=item.id, evidence_label=label, role=role)
                )
        hyp = h.candidate.hypothesis
        return HypothesisRecord(
            id=ids[h.candidate.number],
            investigation_id=run.investigation_id,
            rca_version=version,
            rank=h.rank,
            claim=run.redact(clean_model_text(hyp.claim, 400)) or "(empty claim)",
            mechanism=run.redact(clean_model_text(hyp.mechanism)) or None,
            category=hyp.category,
            score_raw=h.score_raw,
            score_adjusted=h.score_adjusted,
            confidence_band=h.band,
            verifier_verdict=h.verdict,
            verifier_notes=run.redact(clean_model_text(h.verifier_notes))
            if h.verifier_notes
            else None,
            contradicting_evidence=h.contradicting,
            next_steps=tuple(run.redact(clean_model_text(s, 300)) for s in hyp.next_steps),
            from_memory_entry_id=h.candidate.from_memory_entry_id,
            citations=tuple(citations),
        )

    @staticmethod
    def _similar(
        run: RunContext, ranked: Sequence[RankedHypothesis]
    ) -> list[SimilarIncidentLinkRecord]:
        dispositions = lead_dispositions(ranked, [lead.memory_entry_id for lead in run.leads])
        out: list[SimilarIncidentLinkRecord] = []
        for lead in run.leads:
            features = dict(lead.matching_features) or {
                "category": lead.category.value if lead.category else None,
                "alertNames": sorted({a.name for a in run.alerts}),
            }
            out.append(
                SimilarIncidentLinkRecord(
                    investigation_id=run.investigation_id,
                    memory_entry_id=lead.memory_entry_id,
                    similarity=lead.similarity,
                    rerank_score=lead.rerank_score,
                    matching_features=features,
                    disposition=dispositions.get(
                        lead.memory_entry_id, SimilarIncidentDisposition.NOT_ASSESSED
                    ),
                    provenance=lead.provenance,
                    reference=lead.reference,
                    title=lead.title,
                    occurred_at=lead.occurred_at,
                    root_cause=lead.root_cause,
                    source_link=lead.source_link,
                    postmortem_url=lead.postmortem_url,
                    has_postmortem_text=bool(lead.postmortem_text),
                )
            )
        return out

    @staticmethod
    def _sources_checked(run: RunContext) -> list[str]:
        seen: dict[str, None] = {}
        for item in run.evidence:
            tool = str(item.query.get("tool", item.source_kind.value.lower()))
            where = f" on {item.data_source}" if item.data_source else ""
            seen.setdefault(f"{tool}{where}: {item.status.value}", None)
        return list(seen)

    @staticmethod
    def _next_steps(run: RunContext, calibration: Calibration) -> list[str]:
        steps: list[str] = list(calibration.conflict_next_steps)
        leader = calibration.leader
        if leader is not None and leader.presentation is Presentation.ROOT_CAUSE:
            steps.extend(clean_model_text(s, 300) for s in leader.candidate.hypothesis.next_steps)
        else:
            for h in calibration.ranked[:2]:
                if h.presentation is Presentation.REFUTED:
                    continue
                steps.extend(
                    clean_model_text(s, 300) for s in h.candidate.hypothesis.next_steps[:2]
                )
            steps.append(
                "Review recent deploys, configuration changes and dependency health for the"
                " alert window manually."
            )
        steps.extend(
            f"Check {limitation.source} directly: its data was not available."
            for limitation in run.limitations
            if limitation.source not in ("model", "verifier", "kill-switch", "budget")
        )
        return [run.redact(s) for s in dict.fromkeys(s for s in steps if s)][:_MAX_STEPS]

    async def _summary(
        self, run: RunContext, request: ReportRequest, ids: dict[int, uuid.UUID]
    ) -> list[SummaryLine]:
        ranked = request.calibration.ranked
        by_rank = {h.rank: ids[h.candidate.number] for h in ranked}
        if request.use_summarizer and run.settings.use_summarizer and ranked:
            lines = await self._model_summary(run, request, by_rank)
            if lines:
                return lines
        return self._template_summary(request, by_rank)

    @staticmethod
    def _template_summary(
        request: ReportRequest, by_rank: dict[int, uuid.UUID]
    ) -> list[SummaryLine]:
        calibration = request.calibration
        leader = calibration.leader
        if leader is None:
            return [SummaryLine("No hypothesis is supported by the evidence gathered.", ())]
        claim = clean_model_text(leader.candidate.hypothesis.claim, 280)
        if leader.presentation is Presentation.ROOT_CAUSE:
            prefix = "Most likely root cause (H1)"
            if calibration.verification_status in (
                VerificationStatus.UNVERIFIED_KILL_SWITCH,
                VerificationStatus.UNVERIFIED_DEADLINE,
            ):
                prefix = f"{UNVERIFIED_LABEL}: leading, unverified hypothesis (H1)"
            return [SummaryLine(f"{prefix}: {claim}", (by_rank[1],))]
        return [
            SummaryLine(
                f"Insufficient evidence; the leading lead (H{leader.rank}) is not established: "
                f"{claim}",
                (by_rank[leader.rank],),
            )
        ]

    async def _model_summary(
        self, run: RunContext, request: ReportRequest, by_rank: dict[int, uuid.UUID]
    ) -> list[SummaryLine]:
        calibration = request.calibration
        blocks = [
            run.envelope.hypothesis(
                f"H{h.rank}",
                run.redact(
                    f"presentation: {h.presentation.value}\nverdict: {h.verdict.value}\n"
                    f"confidence: {h.band.value if h.shows_band else 'n/a'}\n"
                    f"claim: {h.candidate.hypothesis.claim}"
                ),
            )
            for h in calibration.ranked
        ]
        status = (
            UNVERIFIED_LABEL
            if calibration.verification_status
            in (VerificationStatus.UNVERIFIED_KILL_SWITCH, VerificationStatus.UNVERIFIED_DEADLINE)
            else calibration.verification_status.value
        )
        sections = [
            f"Task: summarise this report. Outcome: {request.outcome.value}."
            f" Verification: {status}.",
            "Hypotheses:\n" + "\n".join(blocks),
        ]
        try:
            reply = await self._caller.call(
                run,
                _PHASE,
                TaskRole.SUMMARIZER,
                load_template("summarizer"),
                sections,
                ReportSummary,
            )
        except (ModelPhaseFailed, ModelUnavailableError, BudgetExhausted) as exc:
            await run.note(
                _PHASE, {"event": "SUMMARY_TEMPLATE_FALLBACK", "error": type(exc).__name__}
            )
            return []
        lines: list[SummaryLine] = []
        for sentence in reply.output.sentences:
            refs = tuple(
                dict.fromkeys(
                    by_rank[int(r[1:])] for r in sentence.hypotheses if int(r[1:]) in by_rank
                )
            )
            text = run.redact(clean_model_text(sentence.text, 300))
            if refs and text:
                lines.append(SummaryLine(text, refs))
        return lines
