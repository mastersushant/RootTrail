"""`POST /api/v1/investigations/{id}/acknowledge`: human acknowledgement from the web UI (FR-036,
T115).

Recorded as a `ROOTTRAIL_ACTION` through the `AcknowledgementRecorder` port
(`roottrail_investigation.ack.AcknowledgementService`): the investigation's first human action is
set once, and the member alerts' acknowledgement only ever moves earlier.

- 204: recorded (idempotent; a later request changes nothing).
- 403: the caller has no role that may act on investigations (e.g. `AUDITOR`), or may not act on
  this service.
- 404: no such investigation, or its service is outside the caller's visible services.
"""

from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.openapi import problem_responses
from roottrail_app.persistence.repositories import SqlInvestigationRepository
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.dependencies import (
    ForbiddenError,
    Principal,
    SecurityDep,
    require_role,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import HumanActionSource, Role
from roottrail_domain.ports import (
    AcknowledgementRecorder,
    InvestigationRepository,
    ServiceCatalog,
)
from roottrail_investigation.ack import AcknowledgementService

__all__ = ["AcknowledgeEndpoint", "build_acknowledge", "router"]

router = APIRouter(prefix="/api/v1/investigations", tags=["grading"])


@dataclass(frozen=True, slots=True)
class AcknowledgeEndpoint:
    investigations: InvestigationRepository
    services: ServiceCatalog
    recorder: AcknowledgementRecorder
    clock: Clock


def build_acknowledge(
    engine: AsyncEngine, services: ServiceCatalog, clock: Clock | None = None
) -> AcknowledgeEndpoint:
    return AcknowledgeEndpoint(
        investigations=SqlInvestigationRepository(engine),
        services=services,
        recorder=AcknowledgementService(engine),
        clock=clock or SystemClock(),
    )


class InvestigationNotFoundError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.NOT_FOUND, "No such investigation.", problem_type="not-found")


class AcknowledgeUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Acknowledgement is unavailable.")


async def acknowledge_endpoint(request: Request) -> AcknowledgeEndpoint:
    endpoint: object = getattr(request.app.state, "acknowledge", None)
    if not isinstance(endpoint, AcknowledgeEndpoint):
        raise AcknowledgeUnavailableError
    return endpoint


EndpointDep = Annotated[AcknowledgeEndpoint, Depends(acknowledge_endpoint)]
ActorDep = Annotated[Principal, Depends(require_role(Role.VIEWER, Role.OPERATOR))]


@router.post(
    "/{id}/acknowledge",
    summary="Record a human acknowledgement from the web UI (FR-036, auto-triage KPI SC-002,"
    " research R20)",
    status_code=HTTPStatus.NO_CONTENT,
    response_class=Response,
    response_model=None,
    responses={
        204: {
            "description": "Recorded (idempotent; only an earlier acknowledgement replaces the"
            " stored one)"
        },
        **problem_responses(
            {
                401: None,
                403: "No role that may act on investigations, or may not act on this service",
                404: "No such investigation",
                503: "Acknowledgement is unavailable",
            }
        ),
    },
)
async def acknowledge(
    investigation_id: Annotated[UUID, Path(alias="id")],
    principal: ActorDep,
    security: SecurityDep,
    endpoint: EndpointDep,
) -> Response:
    investigation = await endpoint.investigations.get(investigation_id)
    if investigation is None:
        raise InvestigationNotFoundError
    scope = await security.access_policy.visible_services(principal.caller)
    if not scope.contains(investigation.service_id):
        raise InvestigationNotFoundError
    service = await endpoint.services.get(investigation.service_id)
    if service is None:
        raise InvestigationNotFoundError
    if not security.access_policy.may_grade(principal.caller, service.owning_groups):
        raise ForbiddenError
    await endpoint.recorder.record(
        investigation_id,
        HumanActionSource.ROOTTRAIL_ACTION,
        principal.caller.subject,
        endpoint.clock.now(),
    )
    return Response(status_code=HTTPStatus.NO_CONTENT)
