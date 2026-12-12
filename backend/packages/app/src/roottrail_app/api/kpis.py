"""`GET /api/v1/kpis`: KPI summary per service and overall (T144; FR-031, US3-3, SC-008, SC-009).

`from` and `to` are dates read as whole UTC days, both included (`from` 00:00 UTC to the end of
`to`). The figures are computed live by `roottrail_knowledge.kpi.KpiQueries` over the caller's
visible services (`ServiceAccessPolicy`, FR-040); the `service` filter narrows them, and keys the
caller cannot see are ignored (never disclosed). `perService` is keyed by service key and holds
every visible (or filtered) service, with zero counts and null rates where it has no data.

The response schema mirrors contracts/openapi.yaml (OpenAPI drift test, T053a).
"""

from datetime import date
from http import HTTPStatus
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.openapi import problem_responses
from roottrail_app.config import Settings
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.access import VisibleServicesDep
from roottrail_app.security.dependencies import PrincipalDep
from roottrail_domain.clock import Clock, SystemClock
from roottrail_knowledge.kpi import KpiPeriod, KpiQueries, StormDefinition

__all__ = ["KpiEndpoint", "build_kpi_endpoint", "router"]

router = APIRouter(prefix="/api/v1/kpis", tags=["kpis"])

_RATE: Final = {"type": ["number", "null"]}
KPI_SET_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "alerts": {"type": "integer"},
        "investigations": {"type": "integer"},
        "timeToRcaP50Seconds": _RATE,
        "timeToRcaP90Seconds": _RATE,
        "autoTriageRate": _RATE,
        "firstAckBySource": {"type": "object", "additionalProperties": {"type": "integer"}},
        "top1Accuracy": _RATE,
        "unverifiedCount": {"type": "integer"},
        "cappedAlerts": {"type": "integer"},
        "gradedCount": {"type": "integer"},
        "usefulnessRate": _RATE,
        "costPerInvestigation": _RATE,
        "unapprovedActions": {"type": "integer"},
        "blockedAttempts": {"type": "integer"},
        "gradingRateWithin7Days": _RATE,
        "stormWindows": {"type": "integer"},
        "stormInvestigationRatio": _RATE,
    },
}
_RESPONSE: Final = {
    "type": "object",
    "properties": {
        "overall": KPI_SET_SCHEMA,
        "perService": {"type": "object", "additionalProperties": KPI_SET_SCHEMA},
    },
}


class KpiEndpoint:
    def __init__(self, queries: KpiQueries, clock: Clock | None = None) -> None:
        self.queries = queries
        self.clock: Clock = clock if clock is not None else SystemClock()


def build_kpi_endpoint(settings: Settings, engine: AsyncEngine) -> KpiEndpoint:
    """The endpoint with `roottrail.kpi.storm.*` (built here: the API loads no `wiring`)."""
    storm = settings.kpi.storm
    return KpiEndpoint(
        KpiQueries(
            engine, StormDefinition(window=storm.window, min_notifications=storm.min_notifications)
        )
    )


class KpisUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "KPIs are unavailable.")


class InvalidPeriodError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.BAD_REQUEST, "`from` must not be after `to`.")


async def kpi_endpoint(request: Request) -> KpiEndpoint:
    endpoint: object = getattr(request.app.state, "kpis", None)
    if not isinstance(endpoint, KpiEndpoint):
        raise KpisUnavailableError
    return endpoint


EndpointDep = Annotated[KpiEndpoint, Depends(kpi_endpoint)]


@router.get(
    "",
    summary="KPI summary per service and overall (FR-031, US3-3)",
    response_model=None,
    responses={
        200: {"description": "OK", "content": {"application/json": {"schema": _RESPONSE}}},
        **problem_responses(
            {400: "Invalid period or filter", 401: None, 503: "KPIs are unavailable"}
        ),
    },
)
async def get_kpis(
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    endpoint: EndpointDep,
    first_day: Annotated[date, Query(alias="from")],
    last_day: Annotated[date, Query(alias="to")],
    service: Annotated[list[str] | None, Query()] = None,
) -> JSONResponse:
    del principal  # authentication only; the scope filters the services
    if last_day < first_day:
        raise InvalidPeriodError
    report = await endpoint.queries.report(
        KpiPeriod.days(first_day, last_day),
        scope,
        as_of=endpoint.clock.now(),
        service_keys=tuple(service or ()),
    )
    return JSONResponse(
        {
            "overall": report.overall.to_json(),
            "perService": {
                report.service_keys[sid]: kpis.to_json() for sid, kpis in report.per_service.items()
            },
        }
    )
