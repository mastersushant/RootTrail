"""Per-service access control port (FR-040, research R21).

The group-based implementation (`Service.owning_groups` ∩ the caller's SSO groups) lives only in
`roottrail_app.security` (T108); until then `RoleOnlyServiceAccessPolicy` applies.
"""

from collections.abc import Set as AbstractSet
from typing import Protocol

from roottrail_domain.model import Caller, Role, ServiceScope


class ServiceAccessPolicy(Protocol):
    """Which services a caller may see, grade and configure."""

    async def visible_services(self, caller: Caller) -> ServiceScope:
        """The caller's visible service set; every read query is scoped by it."""
        ...

    def may_grade(self, caller: Caller, owning_groups: AbstractSet[str]) -> bool:
        """Whether the caller may grade investigations of a service with these owning groups."""
        ...

    def may_configure(self, caller: Caller, owning_groups: AbstractSet[str]) -> bool:
        """Whether the caller may change configuration of a service with these owning groups."""
        ...


class RoleOnlyServiceAccessPolicy:
    """Default before T108: roles only, no group scoping.

    Any application role sees every service; viewers and operators may grade (auditors never);
    only operators may configure.
    """

    async def visible_services(self, caller: Caller) -> ServiceScope:
        return ServiceScope.everything() if caller.roles else ServiceScope.nothing()

    def may_grade(self, caller: Caller, owning_groups: AbstractSet[str]) -> bool:
        del owning_groups
        return caller.has_role(Role.VIEWER) or caller.has_role(Role.OPERATOR)

    def may_configure(self, caller: Caller, owning_groups: AbstractSet[str]) -> bool:
        del owning_groups
        return caller.has_role(Role.OPERATOR)
