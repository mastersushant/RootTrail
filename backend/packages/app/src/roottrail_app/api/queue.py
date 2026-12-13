"""`GET /api/v1/queue`: running and queued investigations in priority order (T161; FR-018, US5,
the alert-storm edge case).

`running` holds `RUNNING`/`REPORTING` investigations, `queued` the `QUEUED` ones, each in the
order the worker claims them (severity, then age; research R12). Both are scoped to the caller's
visible services (`ServiceAccessPolicy`, FR-040); `queuePosition` is the position in the whole
queue, as in the investigation list. `concurrencyLimit` is the deployment-wide cap
`roottrail.investigation.max-concurrent` (`QueueSettings.max_concurrent`).

The response schema mirrors contracts/openapi.yaml (OpenAPI drift test, T053a).
"""

from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.investigations import SUMMARY_SCHEMA
from roottrail_app.api.openapi import problem_responses
from roottrail_app.config import Settings
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.access import VisibleServicesDep
from roottrail_app.security.dependencies import PrincipalDep
from roottrail_investigation.query import InvestigationQueryRepository

__all__ = ["QueueEndpoint", "build_queue_endpoint", "router"]

router = APIRouter(prefix="/api/v1/queue", tags=["investigations"])

_RESPONSE: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "concurrencyLimit": {"type": "integer"},
        "running": {"type": "array", "items": SUMMARY_SCHEMA},
        "queued": {"type": "array", "items": SUMMARY_SCHEMA},
    },
}


@dataclass(frozen=True, slots=True)
class QueueEndpoint:
    repository: InvestigationQueryRepository
    concurrency_limit: int


def build_queue_endpoint(settings: Settings, engine: AsyncEngine) -> QueueEndpoint:
    return QueueEndpoint(
        InvestigationQueryRepository(engine), settings.investigation.max_concurrent
    )


class QueueUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "The queue is unavailable.")


async def queue_endpoint(request: Request) -> QueueEndpoint:
    endpoint: object = getattr(request.app.state, "queue", None)
    if not isinstance(endpoint, QueueEndpoint):
        raise QueueUnavailableError
    return endpoint


EndpointDep = Annotated[QueueEndpoint, Depends(queue_endpoint)]


@router.get(
    "",
    summary="Running and queued investigations in priority order (FR-018, alert storm edge case)",
    response_model=None,
    responses={
        200: {"description": "OK", "content": {"application/json": {"schema": _RESPONSE}}},
        **problem_responses({401: None, 503: "The queue is unavailable"}),
    },
)
async def get_queue(
    principal: PrincipalDep, scope: VisibleServicesDep, endpoint: EndpointDep
) -> JSONResponse:
    del principal  # authentication only; the scope filters the rows
    view = await endpoint.repository.queue(scope)
    return JSONResponse(
        {
            "concurrencyLimit": endpoint.concurrency_limit,
            "running": view.running,
            "queued": view.queued,
        }
    )
