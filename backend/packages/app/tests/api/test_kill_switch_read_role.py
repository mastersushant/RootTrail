"""Security review L1: `GET /api/v1/kill-switch` needs VIEWER, OPERATOR or AUDITOR."""

from datetime import timedelta
from typing import Final

import httpx
import pytest

from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy

LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("viewers",), operator=("ops",), auditor=("auditors",))
)


class NoServiceKeys:
    async def service_id(self, key: str) -> None:
        del key


@pytest.mark.parametrize(
    ("groups", "forbidden"),
    [(("nobody",), True), (("viewers",), False), (("ops",), False), (("auditors",), False)],
)
async def test_reading_the_kill_switches_needs_a_role(
    groups: tuple[str, ...], *, forbidden: bool
) -> None:
    store = InMemorySessionStore(LIFETIMES)
    keys: object = NoServiceKeys()
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=keys,  # pyright: ignore[reportArgumentType]
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
    )
    created = await store.create_session(
        Identity(subject="someone", display_name="Someone", groups=groups), None
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://roottrail.test"
    ) as client:
        client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        response = await client.get("/api/v1/kill-switch")
    assert (response.status_code == 403) is forbidden, response.text
