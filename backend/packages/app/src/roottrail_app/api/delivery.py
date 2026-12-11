"""`POST /api/v1/investigations/{id}/delivery/retry`: operator re-delivery of the RCA (FR-023).

`roottrail-api` only enqueues: `RedeliveryRequests` adds a `PENDING` delivery attempt due now, and
the worker's `DeliveryService.retry_due` posts it (the API holds no Mattermost write client, plan
P15). The request counts as a `ROOTTRAIL_ACTION` human acknowledgement (FR-036) through the
`AcknowledgementRecorder` port (`roottrail_investigation.ack.AcknowledgementService`, T115).

- 202: queued.
- 403: the caller is not an OPERATOR, or may not configure the investigation's service
  (`ServiceAccessPolicy.may_configure`: an `AUDITOR` who is also an `OPERATOR` sees every service
  but acts only on the services of their own groups).
- 404: no such investigation, or its service is outside the caller's visible services.
- 409: nothing to re-deliver (no delivery attempt yet, already delivered, or a try in flight).
"""

from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.openapi import problem_responses
from roottrail_app.persistence.delivery_store import SqlDeliveryAttemptStore
from roottrail_app.persistence.repositories import SqlInvestigationRepository
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.access import require_configurable
from roottrail_app.security.dependencies import Principal, SecurityDep, require_role
from roottrail_delivery.delivery_service import RedeliveryRequests
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import Role
from roottrail_investigation.ack import AcknowledgementService
from roottrail_investigation.catalog import ServiceRepository

__all__ = ["RedeliveryEndpoint", "build_redelivery", "router"]

router = APIRouter(prefix="/api/v1/investigations", tags=["investigations"])


@dataclass(frozen=True, slots=True)
class RedeliveryEndpoint:
    investigations: SqlInvestigationRepository
    requests: RedeliveryRequests
    sessions: async_sessionmaker[AsyncSession]

    async def owning_groups(self, service_id: UUID) -> frozenset[str] | None:
        async with self.sessions() as session:
            record = await ServiceRepository(session).get(service_id)
        return None if record is None else frozenset(record.definition.owning_groups)


def build_redelivery(engine: AsyncEngine, clock: Clock | None = None) -> RedeliveryEndpoint:
    return RedeliveryEndpoint(
        investigations=SqlInvestigationRepository(engine),
        requests=RedeliveryRequests(
            SqlDeliveryAttemptStore(engine),
            clock or SystemClock(),
            acknowledgements=AcknowledgementService(engine),
        ),
        sessions=async_sessionmaker[AsyncSession](engine, expire_on_commit=False),
    )


class InvestigationNotFoundError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.NOT_FOUND, "No such investigation.", problem_type="not-found")


class NothingToRedeliverError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.CONFLICT,
            "There is nothing to re-deliver: no delivery attempt yet, already delivered, or a"
            " delivery is in progress.",
            problem_type="nothing-to-redeliver",
            title="Conflict",
        )


class RedeliveryUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Re-delivery is unavailable.")


async def redelivery(request: Request) -> RedeliveryEndpoint:
    endpoint: object = getattr(request.app.state, "redelivery", None)
    if not isinstance(endpoint, RedeliveryEndpoint):
        raise RedeliveryUnavailableError
    return endpoint


RedeliveryDep = Annotated[RedeliveryEndpoint, Depends(redelivery)]
OperatorDep = Annotated[Principal, Depends(require_role(Role.OPERATOR))]


@router.post(
    "/{id}/delivery/retry",
    summary="Operator-triggered re-delivery of the RCA (FR-023)",
    description="Counts as a ROOTTRAIL_ACTION human acknowledgement of the investigation (FR-036).",
    status_code=HTTPStatus.ACCEPTED,
    response_class=Response,
    response_model=None,
    responses={
        202: {"description": "Queued"},
        **problem_responses(
            {
                401: None,
                403: "Not an OPERATOR, or may not act on this service",
                404: "No such investigation",
                409: "Nothing to re-deliver (not delivered yet, delivered, or in progress)",
                503: "Re-delivery is unavailable",
            }
        ),
    },
)
async def retry_delivery(
    investigation_id: Annotated[UUID, Path(alias="id")],
    principal: OperatorDep,
    security: SecurityDep,
    endpoint: RedeliveryDep,
) -> Response:
    investigation = await endpoint.investigations.get(investigation_id)
    if investigation is None:
        raise InvestigationNotFoundError
    scope = await security.access_policy.visible_services(principal.caller)
    if not scope.contains(investigation.service_id):
        raise InvestigationNotFoundError
    owning_groups = await endpoint.owning_groups(investigation.service_id)
    if owning_groups is None:
        raise InvestigationNotFoundError
    require_configurable(principal, security, owning_groups)
    if not await endpoint.requests.request(investigation_id, principal.caller.subject):
        raise NothingToRedeliverError
    return Response(status_code=HTTPStatus.ACCEPTED)
