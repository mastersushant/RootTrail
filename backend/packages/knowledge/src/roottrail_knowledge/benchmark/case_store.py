"""SQL of the graded-case builder (revision 0014 `benchmark_case`); the caller's transaction."""

import json
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import (
    InvestigationStatus,
    RootCauseCategory,
    VerificationStatus,
    new_id,
)
from roottrail_knowledge.benchmark.graded_case import GradedCase, GradedSource

__all__ = ["MAX_FIXTURE_ALERTS", "MAX_FIXTURE_EVIDENCE", "SqlGradedCaseStore"]

MAX_FIXTURE_ALERTS: Final = 200
MAX_FIXTURE_EVIDENCE: Final = 500

_INVESTIGATION: Final = text(
    "SELECT i.id, s.key, i.status, i.verification_status, i.first_alert_at "
    "FROM roottrail.investigation i JOIN roottrail.service s ON s.id = i.service_id "
    "WHERE i.id = :id"
)
_ALERTS: Final = text(
    "SELECT name, severity, labels, annotations, starts_at, membership FROM roottrail.alert "
    "WHERE investigation_id = :id ORDER BY first_received_at, id LIMIT :limit"
)
# The latest stored copy of each label (a label is unique per investigation and partition).
_EVIDENCE: Final = text(
    "SELECT DISTINCT ON (label) label, source_kind, query, time_from, time_to, status, "
    "result_summary, result_body, source_link, injection_suspected "
    "FROM roottrail.evidence_item WHERE investigation_id = :id "
    "ORDER BY label, created_at DESC LIMIT :limit"
)
_TOP: Final = text(
    "SELECT claim, category FROM roottrail.hypothesis WHERE investigation_id = :id "
    "ORDER BY rca_version DESC, rank LIMIT 1"
)
_UPSERT: Final = text(
    "INSERT INTO roottrail.benchmark_case (id, origin, investigation_id, service_key, "
    "alert_fixture, evidence_fixture, replayability, label_root_cause, label_category, active, "
    "created_at, updated_at) VALUES (:id, 'GRADED_INVESTIGATION', :investigation_id, "
    ":service_key, CAST(:alerts AS jsonb), CAST(:evidence AS jsonb), 'REPLAYABLE', :cause, "
    ":category, true, :at, :at) "
    "ON CONFLICT (investigation_id) WHERE investigation_id IS NOT NULL DO UPDATE SET "
    "alert_fixture = EXCLUDED.alert_fixture, evidence_fixture = EXCLUDED.evidence_fixture, "
    "replayability = 'REPLAYABLE', label_root_cause = EXCLUDED.label_root_cause, "
    "label_category = EXCLUDED.label_category, updated_at = EXCLUDED.updated_at "
    "RETURNING id"
)


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


class SqlGradedCaseStore:
    async def graded_source(
        self, session: AsyncSession, investigation_id: UUID
    ) -> GradedSource | None:
        row = (await session.execute(_INVESTIGATION, {"id": investigation_id})).first()
        if row is None:
            return None
        status = InvestigationStatus(row[2])
        verification = VerificationStatus(row[3]) if row[3] else None
        if status is InvestigationStatus.PURGED:
            return GradedSource(investigation_id, str(row[1]), status, verification, row[4])
        alerts = [
            {
                "name": a[0],
                "severity": a[1],
                "labels": _json(a[2]),
                "annotations": _json(a[3]),
                "startsAt": _iso(a[4]),
                "membership": a[5],
            }
            for a in await session.execute(
                _ALERTS, {"id": investigation_id, "limit": MAX_FIXTURE_ALERTS}
            )
        ]
        evidence: list[dict[str, Any]] = [
            {
                "label": e[0],
                "sourceKind": e[1],
                "query": _json(e[2]),
                "timeFrom": _iso(e[3]),
                "timeTo": _iso(e[4]),
                "status": e[5],
                "resultSummary": e[6],
                "resultBody": e[7],
                "sourceLink": e[8],
                "injectionSuspected": bool(e[9]),
            }
            for e in await session.execute(
                _EVIDENCE, {"id": investigation_id, "limit": MAX_FIXTURE_EVIDENCE}
            )
        ]
        top = (await session.execute(_TOP, {"id": investigation_id})).first()
        return GradedSource(
            investigation_id=investigation_id,
            service_key=str(row[1]),
            status=status,
            verification_status=verification,
            first_alert_at=row[4],
            alerts=alerts,
            evidence=evidence,
            top_claim=str(top[0]) if top else None,
            top_category=RootCauseCategory(top[1]) if top else None,
        )

    async def upsert_case(self, session: AsyncSession, case: GradedCase) -> UUID:
        result = await session.execute(
            _UPSERT,
            {
                "id": new_id(),
                "investigation_id": case.investigation_id,
                "service_key": case.service_key,
                "alerts": json.dumps(case.alert_fixture),
                "evidence": json.dumps(case.evidence_fixture),
                "cause": case.label_root_cause,
                "category": case.label_category.value if case.label_category else None,
                "at": case.updated_at,
            },
        )
        return UUID(str(result.scalar_one()))
