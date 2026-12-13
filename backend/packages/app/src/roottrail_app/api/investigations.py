"""Investigation history and trace (T125; US2, FR-024, FR-025, FR-026, FR-040).

- `GET /api/v1/investigations`: filtered list, newest first, keyset pagination (`nextCursor`).
- `GET /api/v1/investigations/{id}`: detail with the current RCA. A `PURGED` investigation is a
  tombstone (200): service, timestamps, outcome and acknowledgement fields only.
- `GET /api/v1/investigations/{id}/trace`: one page of redacted trace steps in `seq` order with
  `chainVerified` (`ChainVerifier.verify_page`: the page must continue the chain from the step just
  before `afterSeq`).
- `GET /api/v1/investigations/{id}/evidence/{label}`: one evidence item.

Access: lists are scoped by the caller's `ServiceScope`; single-object endpoints answer 404 for an
unknown investigation and for one of a service the caller cannot see (`require_visible`). Trace and
evidence of a purged investigation answer 410 Gone. Everything returned was redacted before
storage (FR-009); the views are built by `roottrail_investigation.query`.

The response schemas below mirror contracts/openapi.yaml (OpenAPI drift test, T053a).
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.alerts import ALERT_SCHEMA, AlertQuery, InvalidCursorError
from roottrail_app.api.openapi import problem_responses
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.access import NotVisibleError, VisibleServicesDep, require_visible
from roottrail_app.security.dependencies import PrincipalDep, SecurityDep
from roottrail_domain.model import InvestigationStatus, Outcome, ServiceScope
from roottrail_investigation import query as investigation_query
from roottrail_investigation.query import (
    InvestigationFilters,
    InvestigationLocation,
    InvestigationQueryRepository,
)
from roottrail_knowledge.grading import GRADABLE_STATUSES

__all__ = ["InvestigationEndpoints", "build_investigation_endpoints", "router"]

router = APIRouter(prefix="/api/v1/investigations", tags=["investigations"])


class GradeFilter(StrEnum):
    """Grade filter of the investigation list: the latest verdict, or `UNGRADED` (T139)."""

    UNGRADED = "UNGRADED"
    CORRECT = "CORRECT"
    PARTIALLY_CORRECT = "PARTIALLY_CORRECT"
    WRONG = "WRONG"


# --- Response schemas (contracts/openapi.yaml) -------------------------------------------------
_DATE_TIME: Final = {"type": "string", "format": "date-time"}
_NULLABLE_DATE_TIME: Final = {"type": ["string", "null"], "format": "date-time"}
_STRINGS: Final = {"type": "array", "items": {"type": "string"}}
_OUTCOME: Final = {"type": "string", "enum": [o.value for o in Outcome]}
_BAND: Final = {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]}
SUMMARY_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["id", "service", "status", "startedAt"],
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "service": {"type": "string"},
        "primaryAlert": {"type": "string"},
        "alertCount": {"type": "integer"},
        "severity": {"type": "string"},
        "status": {"type": "string", "enum": [s.value for s in InvestigationStatus]},
        "notInvestigatedReason": {
            "type": ["string", "null"],
            "enum": ["STOPPED", "CAPPED", "RATE_LIMITED", "NOT_ONBOARDED", None],
        },
        "outcome": {"oneOf": [_OUTCOME, {"type": "null"}]},
        "verificationStatus": {
            "type": ["string", "null"],
            "enum": [
                "VERIFIED",
                "UNVERIFIED_KILL_SWITCH",
                "UNVERIFIED_DEADLINE",
                "NOT_APPLICABLE",
                None,
            ],
        },
        "topHypothesis": {"type": ["string", "null"]},
        "confidence": {"type": ["number", "null"]},
        "confidenceBand": {"oneOf": [_BAND, {"type": "null"}]},
        "grade": {"oneOf": [{"type": "string", "enum": [g.value for g in GradeFilter]}]},
        "startedAt": _DATE_TIME,
        "completedAt": _NULLABLE_DATE_TIME,
        "purgedAt": _NULLABLE_DATE_TIME,
        "timeToRcaSeconds": {"type": ["integer", "null"]},
        "deliveryStatus": {
            "type": "string",
            "enum": ["NOT_STARTED", "PENDING", "DELIVERED", "FAILED", "GAVE_UP", "SUPPRESSED"],
        },
        "queuePosition": {"type": ["integer", "null"]},
        "acknowledgedAt": _NULLABLE_DATE_TIME,
        "ackSource": {
            "oneOf": [
                {
                    "type": "string",
                    "enum": ["ALERTMANAGER_SILENCE", "MATTERMOST_ACKNOWLEDGE", "ROOTTRAIL_ACTION"],
                },
                {"type": "null"},
            ]
        },
    },
}
_USAGE: Final = {
    "type": "object",
    "properties": {
        "wallClockMs": {"type": "integer"},
        "tokens": {"type": "integer"},
        "toolCalls": {"type": "integer"},
        "rounds": {"type": "integer"},
        "costUnits": {"type": "number"},
    },
}
_HYPOTHESIS: Final = {
    "type": "object",
    "required": ["rank", "claim", "confidence", "confidenceBand", "citations"],
    "properties": {
        "rank": {"type": "integer", "minimum": 1},
        "claim": {"type": "string"},
        "mechanism": {"type": "string"},
        "category": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "confidenceBand": _BAND,
        "verifierVerdict": {
            "type": "string",
            "enum": ["SUPPORTED", "WEAKENED", "REFUTED", "NOT_VERIFIED"],
        },
        "verifierNotes": {"type": "string"},
        "citations": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "evidenceLabel": {"type": "string"},
                    "role": {"type": "string", "enum": ["SUPPORTS", "CONTRADICTS"]},
                    "sourceLink": {"type": "string", "format": "uri"},
                },
            },
        },
        "nextSteps": _STRINGS,
    },
}
_SIMILAR_INCIDENT: Final = {
    "type": "object",
    "required": [
        "memoryEntryId",
        "similarity",
        "matchingFeatures",
        "disposition",
        "hasPostmortemText",
    ],
    "properties": {
        "memoryEntryId": {"type": "string", "format": "uuid"},
        "provenance": {"type": "string", "enum": ["GRADED_INVESTIGATION", "IMPORTED"]},
        "reference": {"type": "string"},
        "title": {"type": "string"},
        "occurredAt": _DATE_TIME,
        "rootCause": {"type": "string"},
        "link": {"type": "string", "format": "uri"},
        "similarity": {"type": "number"},
        "rerankScore": {"type": "number"},
        "matchingFeatures": _STRINGS,
        "disposition": {
            "type": "string",
            "enum": ["SUPPORTED_BY_EVIDENCE", "CONTRADICTED", "NOT_ASSESSED"],
        },
        "postmortemLink": {"type": ["string", "null"], "format": "uri"},
        "hasPostmortemText": {"type": "boolean"},
    },
}
_RCA: Final = {
    "type": "object",
    "properties": {
        "version": {"type": "integer"},
        "outcome": _OUTCOME,
        "summary": {"type": "string"},
        "hypotheses": {"type": "array", "items": _HYPOTHESIS},
        "similarIncidents": {"type": "array", "items": _SIMILAR_INCIDENT},
        "sourcesChecked": _STRINGS,
        "manualNextSteps": _STRINGS,
    },
}
DETAIL_SCHEMA: Final[dict[str, Any]] = {
    "allOf": [
        SUMMARY_SCHEMA,
        {
            "type": "object",
            "properties": {
                "alerts": {"type": "array", "items": ALERT_SCHEMA},
                "budget": {
                    "type": "object",
                    "properties": {
                        "limits": _USAGE,
                        "used": _USAGE,
                        "exhaustedLimit": {
                            "type": ["string", "null"],
                            "enum": ["WALL_CLOCK", "TOKENS", "TOOL_CALLS", None],
                        },
                    },
                },
                "rca": _RCA,
                "limitations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "source": {"type": "string"},
                            "problem": {"type": "string"},
                            "impact": {"type": "string"},
                        },
                    },
                },
                "autoResolved": {"type": "boolean"},
                "postingMode": {"type": "string", "enum": ["SHADOW", "ASSIST"]},
                "deliveries": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "attempt": {"type": "integer"},
                            "status": {"type": "string"},
                            "channel": {"type": "string"},
                            "at": _DATE_TIME,
                            "error": {"type": ["string", "null"]},
                        },
                    },
                },
                "otelTraceId": {"type": ["string", "null"]},
                "gradable": {"type": "boolean"},
            },
        },
    ]
}
_TRACE_STEP: Final = {
    "type": "object",
    "properties": {
        "seq": {"type": "integer"},
        "at": _DATE_TIME,
        "phase": {"type": "string"},
        "type": {
            "type": "string",
            "enum": [
                "PROMPT",
                "MODEL_RESPONSE",
                "TOOL_CALL",
                "TOOL_RESULT",
                "POLICY_DECISION",
                "VERIFIER_FINDING",
                "BUDGET_EVENT",
                "KILL_SWITCH",
                "INJECTION_FLAG",
                "ERROR",
                "NOTE",
            ],
        },
        "actor": {"type": "string"},
        "model": {"type": ["string", "null"]},
        "promptTemplateId": {"type": ["string", "null"]},
        "content": {},
        "tokensIn": {"type": "integer"},
        "tokensOut": {"type": "integer"},
        "toolCalls": {"type": "integer"},
        "durationMs": {"type": "integer"},
        "evidenceLabel": {"type": ["string", "null"]},
        "hash": {"type": "string"},
    },
}
_TRACE_PAGE: Final = {
    "type": "object",
    "required": ["steps", "chainVerified"],
    "properties": {
        "steps": {"type": "array", "items": _TRACE_STEP},
        "chainVerified": {"type": "boolean"},
        "nextAfterSeq": {"type": ["integer", "null"]},
    },
}
EVIDENCE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "label": {"type": "string"},
        "sourceKind": {
            "type": "string",
            "enum": ["METRICS", "LOGS", "KUBERNETES", "GIT", "DEPLOY", "ALERT"],
        },
        "dataSource": {"type": "string"},
        "query": {"type": "object"},
        "timeFrom": _DATE_TIME,
        "timeTo": _DATE_TIME,
        "status": {
            "type": "string",
            "enum": ["OK", "EMPTY", "ERROR", "TIMEOUT", "REDACTION_FAILED", "DENIED"],
        },
        "summary": {"type": "string"},
        "body": {},
        "truncated": {"type": "boolean"},
        "sourceLink": {"type": "string", "format": "uri"},
        "redactionCounts": {"type": "object", "additionalProperties": {"type": "integer"}},
        "injectionSuspected": {"type": "boolean"},
    },
}
_LIST_PAGE: Final = {
    "type": "object",
    "required": ["items"],
    "properties": {
        "items": {"type": "array", "items": SUMMARY_SCHEMA},
        "nextCursor": {"type": ["string", "null"]},
    },
}


def _ok(schema: Mapping[str, Any]) -> dict[int | str, dict[str, Any]]:
    return {200: {"description": "OK", "content": {"application/json": {"schema": schema}}}}


# --- Endpoints ---------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class InvestigationEndpoints:
    repository: InvestigationQueryRepository
    alerts: AlertQuery


def build_investigation_endpoints(engine: AsyncEngine) -> InvestigationEndpoints:
    return InvestigationEndpoints(InvestigationQueryRepository(engine), AlertQuery(engine))


class InvestigationsUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Investigations are unavailable.")


class InvestigationPurgedError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.GONE,
            "The investigation was purged after the 1-year retention; only its summary remains.",
            problem_type="investigation-purged",
            title="Gone",
        )


async def investigation_endpoints(request: Request) -> InvestigationEndpoints:
    endpoints: object = getattr(request.app.state, "investigations", None)
    if not isinstance(endpoints, InvestigationEndpoints):
        raise InvestigationsUnavailableError
    return endpoints


EndpointsDep = Annotated[InvestigationEndpoints, Depends(investigation_endpoints)]
IdPath = Annotated[UUID, Path(alias="id")]


async def _readable(
    endpoints: InvestigationEndpoints, scope: ServiceScope, investigation_id: UUID
) -> InvestigationLocation:
    """404 unless visible; 410 when purged (trace and evidence)."""
    location = await endpoints.repository.locate(investigation_id)
    if location is None:
        raise NotVisibleError("investigation")
    require_visible(scope, location.service_id, "investigation")
    if location.purged:
        raise InvestigationPurgedError
    return location


@router.get(
    "",
    summary="List investigations with filters (FR-024, US2-1)",
    response_model=None,
    responses={
        **_ok(_LIST_PAGE),
        **problem_responses(
            {400: "Invalid cursor or filter", 401: None, 503: "Investigations are unavailable"}
        ),
    },
)
async def list_investigations(
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    endpoints: EndpointsDep,
    service: Annotated[list[str] | None, Query()] = None,
    status: Annotated[list[InvestigationStatus] | None, Query()] = None,
    outcome: Annotated[list[Outcome] | None, Query()] = None,
    grade: Annotated[list[GradeFilter] | None, Query()] = None,
    started_from: Annotated[datetime | None, Query(alias="from")] = None,
    started_to: Annotated[datetime | None, Query(alias="to")] = None,
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> JSONResponse:
    del principal  # authentication only; the scope filters the rows
    filters = InvestigationFilters(
        service_keys=tuple(service or ()),
        statuses=tuple(s.value for s in status or ()),
        outcomes=tuple(o.value for o in outcome or ()),
        grades=tuple(g.value for g in grade or ()),
        started_from=started_from,
        started_to=started_to,
    )
    try:
        page = await endpoints.repository.page(scope, filters, cursor=cursor, limit=limit)
    except investigation_query.InvalidCursorError:
        raise InvalidCursorError from None
    return JSONResponse({"items": page.items, "nextCursor": page.next_cursor})


@router.get(
    "/{id}",
    summary="Investigation detail with current RCA (US2-2, US2-3)",
    response_model=None,
    responses={
        **_ok(DETAIL_SCHEMA),
        **problem_responses(
            {
                400: "Invalid id",
                401: None,
                404: "No such investigation",
                503: "Investigations are unavailable",
            }
        ),
    },
)
async def get_investigation(
    investigation_id: IdPath,
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    security: SecurityDep,
    endpoints: EndpointsDep,
) -> JSONResponse:
    view = await endpoints.repository.detail(investigation_id)
    if view is None:
        raise NotVisibleError("investigation")
    require_visible(scope, view.service_id, "investigation")
    body = dict(view.body)
    if not view.purged:
        body["alerts"] = await endpoints.alerts.for_investigation(investigation_id)
    # Same rules as POST …/grades (T139): may grade the service, and the investigation ended.
    body["gradable"] = (
        not view.purged
        and view.status in GRADABLE_STATUSES
        and security.access_policy.may_grade(principal.caller, view.owning_groups)
    )
    return JSONResponse(body)


@router.get(
    "/{id}/trace",
    summary="Ordered, redacted trace steps (FR-025)",
    response_model=None,
    responses={
        **_ok(_TRACE_PAGE),
        **problem_responses(
            {
                400: "Invalid id or paging parameter",
                401: None,
                404: "No such investigation, or its service is not visible",
                410: "The investigation was purged",
                503: "Investigations are unavailable",
            }
        ),
    },
)
async def get_trace(
    investigation_id: IdPath,
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    endpoints: EndpointsDep,
    after_seq: Annotated[int | None, Query(alias="afterSeq", ge=0)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> JSONResponse:
    del principal
    await _readable(endpoints, scope, investigation_id)
    page = await endpoints.repository.trace_page(
        investigation_id, after_seq=after_seq or 0, limit=limit
    )
    return JSONResponse(
        {
            "steps": page.steps,
            "chainVerified": page.chain_verified,
            "nextAfterSeq": page.next_after_seq,
        }
    )


@router.get(
    "/{id}/evidence/{label}",
    summary="One evidence item with exact query and reproducible link (FR-007, SC-006)",
    response_model=None,
    responses={
        **_ok(EVIDENCE_SCHEMA),
        **problem_responses(
            {
                400: "Invalid id or label",
                401: None,
                404: "No such investigation or evidence label, or the service is not visible",
                410: "The investigation was purged",
                503: "Investigations are unavailable",
            }
        ),
    },
)
async def get_evidence(
    investigation_id: IdPath,
    label: Annotated[str, Path(pattern="^E[0-9]+$")],
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    endpoints: EndpointsDep,
) -> JSONResponse:
    del principal
    await _readable(endpoints, scope, investigation_id)
    item = await endpoints.repository.evidence(investigation_id, label)
    if item is None:
        raise NotVisibleError("evidence")
    return JSONResponse(item)
