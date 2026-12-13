"""Test harness: the API app with the test IdP stub and an in-memory session store (tests only)."""

import contextlib
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import AnyHttpUrl, SecretStr

from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import (
    OidcSettings,
    RoleGroupSettings,
    SecuritySettings,
)
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.oidc import OidcClient
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.sessions import HOST_COOKIES, CookieNames, SessionLifetimes
from roottrail_app.testing.oidc_stub import CLIENT_ID, CLIENT_SECRET, ISSUER, REDIRECT_URI, OidcStub
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.model import ServiceScope
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy

BASE_URL = "https://roottrail.test"
LIFETIMES = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY = SecuritySettings(
    oidc=OidcSettings(
        issuer=AnyHttpUrl(ISSUER),
        client_id=CLIENT_ID,
        client_secret=SecretStr(CLIENT_SECRET),
        client_secret_file=None,
        redirect_uri=AnyHttpUrl(REDIRECT_URI),
        post_logout_redirect_uri=AnyHttpUrl(BASE_URL + "/"),
    ),
    roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)


class FakeServiceKeys:
    def __init__(self, keys: list[str]) -> None:
        self._keys = sorted(keys)

    async def keys(self, scope: ServiceScope) -> list[str]:
        return list(self._keys) if scope.all_services else []


@dataclass
class Harness:
    client: httpx.AsyncClient
    stub: OidcStub
    store: InMemorySessionStore
    cookies: CookieNames = HOST_COOKIES

    async def start_login(self, return_to: str | None = None) -> httpx.Response:
        params = {"returnTo": return_to} if return_to is not None else None
        return await self.client.get("/auth/login", params=params)

    async def login(self, groups: list[str], *, return_to: str | None = None) -> str:
        """Full login; returns the CSRF token."""
        started = await self.start_login(return_to)
        if started.status_code != 302:
            raise AssertionError(started.text)
        code, state = self.stub.authorize(started.headers["location"], groups=groups)
        done = await self.client.get("/auth/callback", params={"code": code, "state": state})
        if done.status_code != 302:
            raise AssertionError(done.text)
        csrf = self.client.cookies.get(self.cookies.csrf)
        if not csrf:
            raise AssertionError("no CSRF cookie")
        return csrf

    @property
    def session_cookie(self) -> str | None:
        return self.client.cookies.get(self.cookies.session)


def query_of(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


@contextlib.asynccontextmanager
async def bff_harness(
    stub: OidcStub, *, cookies: CookieNames = HOST_COOKIES
) -> AsyncGenerator[Harness]:
    """The API app with the stub IdP, an in-memory session store and two services.

    `cookies` defaults to the non-local `__Host-` names; pass `PLAIN_COOKIES` for the local profile.
    """
    store = InMemorySessionStore(LIFETIMES)
    oidc = OidcClient(SECURITY.oidc, transport=stub.transport)
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=FakeServiceKeys(["payments", "checkout"]),
            oidc=oidc,
            cookies=cookies,
            waiver_approver_groups=frozenset({"tech-lead", "product-lead"}),
        ),
        health=HealthRegistry(),
    )
    app = create_app(resources)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            yield Harness(client=client, stub=stub, store=store, cookies=cookies)
    finally:
        await oidc.aclose()
