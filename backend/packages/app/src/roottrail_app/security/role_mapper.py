"""Roles from SSO group claims (research R14, FR-040).

`VIEWER`, `OPERATOR` and `AUDITOR` are granted by configured SSO groups
(`roottrail.security.roles.*`). A user with no mapped group has no role and is refused by every
endpoint except `/api/v1/me`. Platform operators (global kill switch, service creation, imports)
are operators who are also members of `roottrail.security.platform-operator-group`.
"""

from collections.abc import Iterable
from dataclasses import dataclass

from roottrail_app.config.security_settings import SecuritySettings
from roottrail_domain.model import Role

ROLE_ORDER: tuple[Role, ...] = (Role.VIEWER, Role.OPERATOR, Role.AUDITOR)


@dataclass(frozen=True, slots=True)
class RoleMapper:
    """Maps the IdP group claim to roles; pure and configuration-driven."""

    viewer_groups: frozenset[str]
    operator_groups: frozenset[str]
    auditor_groups: frozenset[str]
    platform_operator_group: str | None

    @classmethod
    def from_settings(cls, settings: SecuritySettings) -> "RoleMapper":
        return cls(
            viewer_groups=frozenset(settings.roles.viewer),
            operator_groups=frozenset(settings.roles.operator),
            auditor_groups=frozenset(settings.roles.auditor),
            platform_operator_group=settings.platform_operator_group,
        )

    def roles(self, groups: Iterable[str]) -> tuple[Role, ...]:
        """Roles for `groups`, in the fixed order VIEWER, OPERATOR, AUDITOR."""
        group_set = frozenset(groups)
        granted = {
            Role.VIEWER: bool(group_set & self.viewer_groups),
            Role.OPERATOR: bool(group_set & self.operator_groups),
            Role.AUDITOR: bool(group_set & self.auditor_groups),
        }
        return tuple(role for role in ROLE_ORDER if granted[role])

    def is_platform_operator(self, groups: Iterable[str]) -> bool:
        group_set = frozenset(groups)
        return (
            self.platform_operator_group is not None
            and self.platform_operator_group in group_set
            and Role.OPERATOR in self.roles(group_set)
        )


def groups_from_claim(value: object) -> tuple[str, ...]:
    """Normalise a group claim: a list of strings (or one string); anything else yields no group."""
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, list | tuple):
        items: list[object] = list(value)  # pyright: ignore[reportUnknownArgumentType] - claim JSON
        return tuple(sorted({item for item in items if isinstance(item, str) and item}))
    return ()
