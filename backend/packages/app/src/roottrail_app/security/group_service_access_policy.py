"""`GroupServiceAccessPolicy`: per-service access from SSO groups (FR-040, research R14, T108).

Implements the `roottrail_domain` port `ServiceAccessPolicy`; `roottrail_investigation`,
`roottrail_knowledge` and `roottrail_delivery` see only the port (import-linter R21-7).

- `VIEWER` / `OPERATOR`: the services whose `Service.owning_groups` intersect the caller's group
  claim. They grade only those; an `OPERATOR` configures only those.
- `AUDITOR`: reads every service and has no change rights from that role (never grades, never
  configures). A user who also holds `VIEWER` or `OPERATOR` keeps that role's group-scoped rights.
- Platform operators (`OPERATOR` plus `roottrail.security.platform-operator-group`) see and may
  configure every service: they create services and alone change the restricted fields (routing
  rules, data sources, channels, owning groups) of services they need not own. Grading stays
  group-scoped for them too.
- No role: nothing.
"""

from collections.abc import Set as AbstractSet
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.model import Caller, Role, ServiceScope

_OWNED_BY: Final = text(
    "SELECT id FROM roottrail.service WHERE owning_groups && CAST(:groups AS text[])"
)


class GroupServiceAccessPolicy:
    """`ServiceAccessPolicy` over `roottrail.service.owning_groups` (read as `roottrail_app`)."""

    def __init__(self, engine: AsyncEngine, *, platform_operator_group: str | None) -> None:
        self._engine = engine
        self._platform_group = platform_operator_group

    def is_platform_operator(self, caller: Caller) -> bool:
        return (
            self._platform_group is not None
            and self._platform_group in caller.groups
            and caller.has_role(Role.OPERATOR)
        )

    async def visible_services(self, caller: Caller) -> ServiceScope:
        if caller.has_role(Role.AUDITOR) or self.is_platform_operator(caller):
            return ServiceScope.everything()
        if not (caller.has_role(Role.VIEWER) or caller.has_role(Role.OPERATOR)):
            return ServiceScope.nothing()
        if not caller.groups:
            return ServiceScope.nothing()
        async with self._engine.connect() as conn:
            result = await conn.execute(_OWNED_BY, {"groups": sorted(caller.groups)})
            return ServiceScope(service_ids=frozenset(result.scalars()))

    def may_grade(self, caller: Caller, owning_groups: AbstractSet[str]) -> bool:
        grader = caller.has_role(Role.VIEWER) or caller.has_role(Role.OPERATOR)
        return grader and bool(caller.groups & owning_groups)

    def may_configure(self, caller: Caller, owning_groups: AbstractSet[str]) -> bool:
        if not caller.has_role(Role.OPERATOR):
            return False
        return self.is_platform_operator(caller) or bool(caller.groups & owning_groups)
