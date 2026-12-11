"""T108: role and group rules of `GroupServiceAccessPolicy` that need no database (FR-040)."""

from typing import TYPE_CHECKING

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_domain.model import Caller, Role, ServiceScope

if TYPE_CHECKING:
    from roottrail_domain.ports import ServiceAccessPolicy

OWNERS = frozenset({"team-a"})


def caller(*roles: Role, groups: tuple[str, ...] = ()) -> Caller:
    return Caller(subject="u", groups=frozenset(groups), roles=frozenset(roles))


@pytest.fixture
def policy() -> GroupServiceAccessPolicy:
    # Never connected: these cases decide without a query.
    engine = create_async_engine("postgresql+psycopg://nobody@127.0.0.1:1/none")
    return GroupServiceAccessPolicy(engine, platform_operator_group="platform")


def test_implements_the_port(policy: GroupServiceAccessPolicy) -> None:
    port: ServiceAccessPolicy = policy
    assert port is policy


async def test_auditor_and_platform_operator_see_everything(
    policy: GroupServiceAccessPolicy,
) -> None:
    assert await policy.visible_services(caller(Role.AUDITOR)) == ServiceScope.everything()
    platform = caller(Role.OPERATOR, groups=("platform",))
    assert await policy.visible_services(platform) == ServiceScope.everything()


async def test_no_role_or_no_group_sees_nothing(policy: GroupServiceAccessPolicy) -> None:
    assert await policy.visible_services(caller(groups=("team-a",))) == ServiceScope.nothing()
    assert await policy.visible_services(caller(Role.VIEWER)) == ServiceScope.nothing()
    # The platform group without the OPERATOR role grants nothing.
    viewer = caller(Role.VIEWER, groups=())
    assert not policy.is_platform_operator(caller(Role.VIEWER, groups=("platform",)))
    assert await policy.visible_services(viewer) == ServiceScope.nothing()


@pytest.mark.parametrize(
    ("who", "expected"),
    [
        (caller(Role.VIEWER, groups=("team-a",)), (True, False)),
        (caller(Role.OPERATOR, groups=("team-a",)), (True, True)),
        (caller(Role.OPERATOR, groups=("team-b",)), (False, False)),
        (caller(Role.VIEWER, groups=("team-b",)), (False, False)),
        (caller(Role.AUDITOR, groups=("team-a",)), (False, False)),
        (caller(Role.OPERATOR, groups=("platform",)), (False, True)),
        (caller(Role.AUDITOR, Role.VIEWER, groups=("team-a",)), (True, False)),
    ],
)
def test_grade_and_configure(
    policy: GroupServiceAccessPolicy, who: Caller, expected: tuple[bool, bool]
) -> None:
    assert (policy.may_grade(who, OWNERS), policy.may_configure(who, OWNERS)) == expected


def test_a_service_without_owning_groups_is_configured_only_by_the_platform(
    policy: GroupServiceAccessPolicy,
) -> None:
    assert not policy.may_configure(caller(Role.OPERATOR, groups=("team-a",)), frozenset())
    assert policy.may_configure(caller(Role.OPERATOR, groups=("platform",)), frozenset())
    assert not policy.may_grade(caller(Role.VIEWER, groups=("team-a",)), frozenset())
