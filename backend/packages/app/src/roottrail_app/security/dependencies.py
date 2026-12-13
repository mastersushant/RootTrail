"""FastAPI dependencies for cookie-authenticated endpoints (research R14).

`current_principal` resolves the session cookie (`__Host-roottrail_session`, or `roottrail_session`
in the local and test profiles) to a live server-side session and,
for every state-changing method, enforces the CSRF double submit in the same step, so no
cookie-authenticated route can skip the CSRF check. It is declared through FastAPI's
`APIKeyCookie` scheme named `sso`, which is how the generated OpenAPI carries the contract's
`sso` security requirement.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Final

from fastapi import Depends, Request, Security
from fastapi.security import APIKeyCookie
from starlette.requests import HTTPConnection

from roottrail_app.problem_details import ProblemError
from roottrail_app.security.csrf import verify_csrf
from roottrail_app.security.oidc import OidcClient
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import ServiceKeyLookup
from roottrail_app.security.sessions import (
    HOST_COOKIES,
    CookieNames,
    SessionLifetimes,
    SessionStore,
    WebSession,
)
from roottrail_domain.model import Caller, Role
from roottrail_domain.ports import ServiceAccessPolicy

SSO_SCHEME_NAME: Final = "sso"


class SessionCookieScheme(APIKeyCookie):
    """The `sso` scheme: documented under the production cookie name, read under the profile's.

    The local and test profiles use the plain `roottrail_session` name (http on localhost); every
    other profile only accepts `__Host-roottrail_session`.
    """

    async def __call__(self, request: HTTPConnection) -> str | None:
        services: object = getattr(request.app.state, "security", None)
        name = services.cookies.session if isinstance(services, SecurityServices) else None
        return self.check_api_key(request.cookies.get(name or self.model.name))


session_cookie_scheme = SessionCookieScheme(
    name=HOST_COOKIES.session,
    scheme_name=SSO_SCHEME_NAME,
    auto_error=False,
    description=(
        "Opaque id of a server-side session (Postgres) established by OIDC login via /auth/login"
        " and /auth/callback, ended by /auth/logout; HttpOnly, Secure, SameSite=Lax, Path=/"
        " (`roottrail_session` without the `__Host-` prefix in the local and test profiles)"
    ),
)


@dataclass(frozen=True, slots=True)
class SecurityServices:
    """What the security dependencies need; stored on `app.state.security` by `create_app`."""

    session_store: SessionStore
    lifetimes: SessionLifetimes
    role_mapper: RoleMapper
    access_policy: ServiceAccessPolicy
    service_keys: ServiceKeyLookup
    oidc: OidcClient | None
    """None when `roottrail.security.oidc` is not configured; login then answers 503."""
    cookies: CookieNames = HOST_COOKIES
    """`cookie_names_for(profile)`: plain names only in the local and test profiles."""
    owner_allowed_channels: frozenset[str] = frozenset()
    """`roottrail.security.owner-allowed-channel-ids` (security review L8)."""
    owner_changeable_fields: frozenset[str] = frozenset()
    """`roottrail.security.owner-changeable-service-fields` (T108): restricted service fields an
    owning-group OPERATOR may change (channels only; `create_app` callers pass the setting, which
    defaults to both channels); empty keeps them all to the platform-operator group."""
    waiver_approver_groups: frozenset[str] = frozenset()
    """`roottrail.benchmark.waiver.approver-groups` (FR-042, FR-045): `GET /me` reports whether
    the caller may approve waivers."""


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller of a cookie-authenticated request."""

    session: WebSession
    caller: Caller
    display_name: str
    is_platform_operator: bool


class NotAuthenticatedError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNAUTHORIZED,
            "Sign in through /auth/login.",
            problem_type="not-authenticated",
            title="Not authenticated",
        )


class ForbiddenError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.FORBIDDEN,
            "Your roles do not allow this action.",
            problem_type="forbidden",
            title="Forbidden",
        )


async def security_services(request: Request) -> SecurityServices:
    services: object = getattr(request.app.state, "security", None)
    if not isinstance(services, SecurityServices):
        msg = "app.state.security is not configured"
        raise TypeError(msg)
    return services


SecurityDep = Annotated[SecurityServices, Depends(security_services)]


def principal_for(session: WebSession, role_mapper: RoleMapper) -> Principal:
    """Roles, service scope and platform-operator status from the session's stored groups.

    Known lag (accepted, research R14): the groups are the ID token's group claim captured at
    login and are not re-read from the IdP during the session. A change in the user's SSO groups
    (granted, or more importantly revoked, membership) therefore takes effect only at the next
    login, i.e. after at most `roottrail.security.session-absolute-timeout` (default 8 h), unless
    the user logs out earlier. Revoking access faster means ending the user's sessions (logout,
    or deleting their `roottrail.web_session` rows) or lowering the absolute timeout.
    """
    groups = session.identity.groups
    return Principal(
        session=session,
        caller=Caller(
            subject=session.identity.subject,
            groups=frozenset(groups),
            roles=frozenset(role_mapper.roles(groups)),
        ),
        display_name=session.identity.display_name,
        is_platform_operator=role_mapper.is_platform_operator(groups),
    )


async def current_principal(
    request: Request,
    services: SecurityDep,
    session_id: Annotated[str | None, Security(session_cookie_scheme)],
) -> Principal:
    """The caller of a cookie-authenticated request; 401 without a live session, 403 on CSRF."""
    if not session_id:
        raise NotAuthenticatedError
    session = await services.session_store.get_session(session_id)
    if session is None:
        raise NotAuthenticatedError
    verify_csrf(request, session, services.cookies.csrf)
    return principal_for(session, services.role_mapper)


PrincipalDep = Annotated[Principal, Depends(current_principal)]


def require_role(*roles: Role) -> Callable[[Principal], Awaitable[Principal]]:
    """Dependency factory: the caller must hold at least one of `roles` (else 403)."""
    wanted = frozenset(roles)

    async def dependency(principal: PrincipalDep) -> Principal:
        if not (principal.caller.roles & wanted):
            raise ForbiddenError
        return principal

    return dependency


async def require_platform_operator(principal: PrincipalDep) -> Principal:
    """Global actions: OPERATOR plus the configured platform-operator group (else 403)."""
    if not principal.is_platform_operator:
        raise ForbiddenError
    return principal
