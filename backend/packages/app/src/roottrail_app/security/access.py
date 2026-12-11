"""FastAPI per-service access dependencies (FR-040, research R14, T108).

Every endpoint that reads or changes service-owned data goes through the `ServiceAccessPolicy`
port on `app.state.security.access_policy`:

- list endpoints take `VisibleServicesDep` and pass the `ServiceScope` to the repository query;
- single-object endpoints call `require_visible(scope, service_id)` after loading the object, which
  answers 404 (`not-found`) for a service outside the caller's scope, so its existence is not
  disclosed (the same answer as an unknown id);
- grading checks `may_grade`, configuration `may_configure` (403 when visible but not allowed).
"""

from collections.abc import Set as AbstractSet
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import Depends

from roottrail_app.problem_details import ProblemError
from roottrail_app.security.dependencies import (
    ForbiddenError,
    Principal,
    PrincipalDep,
    SecurityDep,
    SecurityServices,
)
from roottrail_domain.model import ServiceScope

__all__ = [
    "NotVisibleError",
    "VisibleServicesDep",
    "require_configurable",
    "require_gradable",
    "require_visible",
    "visible_services",
]


class NotVisibleError(ProblemError):
    """404 for an object outside the caller's services (indistinguishable from an unknown id)."""

    def __init__(self, what: str = "object") -> None:
        super().__init__(HTTPStatus.NOT_FOUND, f"No such {what}.", problem_type="not-found")


async def visible_services(principal: PrincipalDep, security: SecurityDep) -> ServiceScope:
    """The caller's visible service set; pass it to every repository query."""
    return await security.access_policy.visible_services(principal.caller)


VisibleServicesDep = Annotated[ServiceScope, Depends(visible_services)]


def require_visible(scope: ServiceScope, service_id: UUID | None, what: str = "object") -> None:
    """404 unless the object's service is in `scope` (`None`: the object does not exist)."""
    if service_id is None or not scope.contains(service_id):
        raise NotVisibleError(what)


def require_gradable(
    principal: Principal, security: SecurityServices, owning_groups: AbstractSet[str]
) -> None:
    """403 unless the caller may grade a service with these owning groups (never `AUDITOR`)."""
    if not security.access_policy.may_grade(principal.caller, owning_groups):
        raise ForbiddenError


def require_configurable(
    principal: Principal, security: SecurityServices, owning_groups: AbstractSet[str]
) -> None:
    """403 unless the caller may change a service with these owning groups (never `AUDITOR`)."""
    if not security.access_policy.may_configure(principal.caller, owning_groups):
        raise ForbiddenError
