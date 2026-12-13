"""`PipelineStore` over the run fields of `investigation` (rev. 0003), `evidence_item` (0004) and
`rca_report` / `hypothesis` / `hypothesis_citation` (0006).

Each method is its own transaction. Evidence rows are written by
`roottrail_safety.trace.EvidenceItemStore` (the only writer of that table, R21 contract 4). One RCA
version (report, hypotheses, citations) is inserted atomically. `record_end` APPENDS the run's
limitations to `investigation.limitations` (intake or the queue may have written some) and never
overwrites them.

Similar-incident links (`similar_incident_link`, revision 0013) are inserted with their RCA version,
in the same transaction (US6, FR-015).
"""

import json
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.model import Usage
from roottrail_investigation.pipeline.records import (
    EvidenceRecord,
    InvestigationEnd,
    InvestigationStart,
    RcaRecord,
)
from roottrail_safety.trace import EvidenceItemRow, EvidenceItemStore

__all__ = ["SqlPipelineStore"]


_START: Final = text(
    "UPDATE roottrail.investigation SET started_at = coalesce(started_at, :started_at), "
    "budget_snapshot = CAST(:budget_snapshot AS jsonb), "
    "model_routing_version = :model_routing_version, "
    "otel_trace_id = coalesce(:otel_trace_id, otel_trace_id) WHERE id = :id"
)
_USAGE: Final = text(
    "UPDATE roottrail.investigation SET usage = CAST(:usage AS jsonb) WHERE id = :id"
)
_END: Final = text(
    "UPDATE roottrail.investigation SET outcome = :outcome, "
    "verification_status = :verification_status, "
    "excluded_from_accuracy = :excluded_from_accuracy, exhausted_limit = :exhausted_limit, "
    "limitations = limitations || CAST(:limitations AS jsonb), usage = CAST(:usage AS jsonb), "
    "auto_resolved = auto_resolved OR :auto_resolved, completed_at = :completed_at WHERE id = :id"
)
"""`auto_resolved` is only ever set: the intake may set it while the report renders (T160)."""
_LATEST_VERSION: Final = text(
    "SELECT coalesce(max(version), 0) FROM roottrail.rca_report WHERE investigation_id = :id"
)
_INSERT_REPORT: Final = text(
    "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, summary, "
    "rendered_markdown, rendered_json, sources_checked, manual_next_steps, created_at) VALUES ("
    ":investigation_id, :version, :outcome, CAST(:summary AS jsonb), :rendered_markdown, "
    "CAST(:rendered_json AS jsonb), CAST(:sources_checked AS jsonb), "
    "CAST(:manual_next_steps AS jsonb), :created_at)"
)
_INSERT_HYPOTHESIS: Final = text(
    "INSERT INTO roottrail.hypothesis (id, investigation_id, rca_version, rank, claim, "
    "mechanism, category, score_raw, score_adjusted, confidence_band, verifier_verdict, "
    "verifier_notes, contradicting_evidence, next_steps, from_memory_entry_id) VALUES ("
    ":id, :investigation_id, :rca_version, :rank, :claim, :mechanism, :category, :score_raw, "
    ":score_adjusted, :confidence_band, :verifier_verdict, :verifier_notes, "
    ":contradicting_evidence, CAST(:next_steps AS jsonb), :from_memory_entry_id)"
)
_INSERT_CITATION: Final = text(
    "INSERT INTO roottrail.hypothesis_citation (hypothesis_id, evidence_id, role, excerpt_ref) "
    "VALUES (:hypothesis_id, :evidence_id, :role, :excerpt_ref) ON CONFLICT DO NOTHING"
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


_INSERT_SIMILAR: Final = text(
    "INSERT INTO roottrail.similar_incident_link (investigation_id, rca_version, memory_entry_id, "
    "similarity, rerank_score, matching_features, disposition) VALUES (:investigation_id, "
    ":rca_version, :memory_entry_id, :similarity, :rerank_score, "
    "CAST(:matching_features AS jsonb), :disposition) ON CONFLICT DO NOTHING"
)


def _usage(usage: Usage) -> str:
    return _json(usage.model_dump(mode="json"))


class SqlPipelineStore:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        evidence: EvidenceItemStore | None = None,
    ) -> None:
        self._sessions = sessions
        self._evidence = evidence or EvidenceItemStore()

    async def record_start(self, start: InvestigationStart) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(
                _START,
                {
                    "id": start.investigation_id,
                    "started_at": start.started_at,
                    "budget_snapshot": _json(dict(start.budget_snapshot)),
                    "model_routing_version": start.model_routing_version,
                    "otel_trace_id": start.otel_trace_id,
                },
            )

    async def checkpoint_usage(self, investigation_id: UUID, usage: Usage) -> None:
        async with self._sessions() as session, session.begin():
            await session.execute(_USAGE, {"id": investigation_id, "usage": _usage(usage)})

    async def add_evidence(self, item: EvidenceRecord) -> None:
        row = EvidenceItemRow(
            id=item.id,
            investigation_id=item.investigation_id,
            label=item.label,
            source_kind=item.source_kind,
            data_source_id=item.data_source_id,
            query=item.query,
            time_from=item.time_from,
            time_to=item.time_to,
            status=item.status,
            result_summary=item.result_summary,
            result_body=item.result_body,
            result_sha256=item.result_sha256,
            source_link=item.source_link,
            redaction_counts=item.redaction_counts,
            injection_suspected=item.injection_suspected,
            created_at=item.created_at,
        )
        async with self._sessions() as session, session.begin():
            await self._evidence.append(session, row)

    async def save_rca(self, rca: RcaRecord) -> None:
        report = rca.report
        async with self._sessions() as session, session.begin():
            await session.execute(
                _INSERT_REPORT,
                {
                    "investigation_id": report.investigation_id,
                    "version": report.version,
                    "outcome": report.outcome.value,
                    "summary": _json(dict(report.summary)),
                    "rendered_markdown": report.rendered_markdown,
                    "rendered_json": _json(dict(report.rendered_json)),
                    "sources_checked": _json(list(report.sources_checked)),
                    "manual_next_steps": _json(list(report.manual_next_steps)),
                    "created_at": report.created_at,
                },
            )
            for h in rca.hypotheses:
                await session.execute(
                    _INSERT_HYPOTHESIS,
                    {
                        "id": h.id,
                        "investigation_id": h.investigation_id,
                        "rca_version": h.rca_version,
                        "rank": h.rank,
                        "claim": h.claim,
                        "mechanism": h.mechanism,
                        "category": h.category.value,
                        "score_raw": h.score_raw,
                        "score_adjusted": h.score_adjusted,
                        "confidence_band": h.confidence_band.value,
                        "verifier_verdict": h.verifier_verdict.value,
                        "verifier_notes": h.verifier_notes,
                        "contradicting_evidence": list(h.contradicting_evidence),
                        "next_steps": _json(list(h.next_steps)),
                        "from_memory_entry_id": h.from_memory_entry_id,
                    },
                )
                for citation in h.citations:
                    await session.execute(
                        _INSERT_CITATION,
                        {
                            "hypothesis_id": h.id,
                            "evidence_id": citation.evidence_id,
                            "role": citation.role.value,
                            "excerpt_ref": citation.excerpt_ref,
                        },
                    )
            for link in rca.similar_incidents:
                await session.execute(
                    _INSERT_SIMILAR,
                    {
                        "investigation_id": report.investigation_id,
                        "rca_version": report.version,
                        "memory_entry_id": link.memory_entry_id,
                        "similarity": max(-1.0, min(1.0, link.similarity)),
                        "rerank_score": link.rerank_score,
                        "matching_features": _json(dict(link.matching_features)),
                        "disposition": link.disposition.value,
                    },
                )

    async def latest_rca_version(self, investigation_id: UUID) -> int:
        async with self._sessions() as session:
            return int(
                (await session.execute(_LATEST_VERSION, {"id": investigation_id})).scalar_one()
            )

    async def record_end(self, end: InvestigationEnd) -> None:
        limitations = [lim.model_dump(mode="json") for lim in end.limitations]
        if end.reason and not limitations:
            # A run that failed before it started (no RunContext) has no limitations of its own;
            # its reason is persisted here (the table has no reason column).
            limitations.append(
                {"source": "pipeline", "problem": "INTERNAL_ERROR", "impact": end.reason[:500]}
            )
        async with self._sessions() as session, session.begin():
            await session.execute(
                _END,
                {
                    "id": end.investigation_id,
                    "outcome": end.outcome.value if end.outcome else None,
                    "verification_status": (
                        end.verification_status.value if end.verification_status else None
                    ),
                    "excluded_from_accuracy": end.excluded_from_accuracy,
                    "exhausted_limit": end.exhausted_limit.value if end.exhausted_limit else None,
                    "limitations": _json(limitations),
                    "usage": _usage(end.usage),
                    "auto_resolved": end.auto_resolved,
                    "completed_at": end.completed_at,
                },
            )
