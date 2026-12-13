"""`GET /api/v1/me`: the current user, roles and visible services (research R14, FR-040)."""

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from roottrail_app.security.dependencies import PrincipalDep, SecurityDep
from roottrail_app.security.role_mapper import ROLE_ORDER
from roottrail_domain.model import Role

router = APIRouter(prefix="/api/v1", tags=["session"])


class Me(BaseModel):
    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    subject: str
    display_name: str
    roles: list[Role]
    services: list[str] = Field(
        description="Service keys the user may see (all for AUDITOR), FR-040"
    )
    waiver_approver: bool = Field(
        description="True when the user belongs to one of roottrail.benchmark.waiver."
        "approver-groups (may approve waivers, FR-042, FR-045)"
    )
    platform_operator: bool = Field(
        description="True for an OPERATOR in roottrail.security.platform-operator-group "
        "(global actions: global kill switch, historical import)"
    )


@router.get(
    "/me",
    summary="Current user and roles",
    response_model=Me,
    responses={200: {"description": "OK"}},
)
async def me(principal: PrincipalDep, services: SecurityDep) -> Me:
    caller = principal.caller
    scope = await services.access_policy.visible_services(caller)
    return Me(
        subject=caller.subject,
        display_name=principal.display_name,
        roles=[role for role in ROLE_ORDER if role in caller.roles],
        services=await services.service_keys.keys(scope),
        waiver_approver=bool(caller.groups & services.waiver_approver_groups),
        platform_operator=principal.is_platform_operator,
    )
