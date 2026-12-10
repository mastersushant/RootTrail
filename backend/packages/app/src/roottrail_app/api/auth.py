"""OIDC BFF endpoints `/auth/login`, `/auth/callback`, `POST /auth/logout` (research R14, plan P17).

- `GET /auth/login` stores `state`, `nonce` and the PKCE verifier in a `LOGIN_PENDING` session row
  bound to the browser by its own login cookie (`__Host-roottrail_login`) and redirects to the IdP.
  It never deletes or replaces the caller's session (only a previous pending login of this
  browser), so a cross-site link to it cannot sign anybody out. `returnTo` is kept only when it is
  a same-origin path.
- `GET /auth/callback` consumes that row exactly once, checks `state`, redeems the code with the
  PKCE verifier, validates the ID token (signature, issuer, audience, expiry, nonce) and creates the
  session under a **new** id (session-fixation protection), plus the CSRF token cookie; a previous
  session of this browser is deleted only now, once the login it started has completed.
- `POST /auth/logout` (CSRF-checked) deletes the session, clears the cookies and redirects to the
  IdP end-session endpoint.

Cookie names come from `SecurityServices.cookies`: `__Host-roottrail_session`,
`__Host-roottrail_csrf` and `__Host-roottrail_login` (Secure, Path=/, no Domain), or the same names
without the prefix in the local and test profiles.
"""

import hmac
from http import HTTPStatus
from typing import Annotated, Final
from urllib.parse import urlsplit

import structlog
from fastapi import APIRouter, Query, Request, Security
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from roottrail_app.api.openapi import problem_responses
from roottrail_app.api.problems import ProblemError
from roottrail_app.security.csrf import verify_csrf
from roottrail_app.security.dependencies import SecurityDep, session_cookie_scheme
from roottrail_app.security.oidc import OidcError
from roottrail_app.security.role_mapper import groups_from_claim
from roottrail_app.security.sessions import (
    CookieNames,
    Identity,
    PendingLogin,
    new_token,
)

router = APIRouter(prefix="/auth", tags=["session"])

# Login and callback run without a session (`security: []` in the contract): they read the
# profile's cookies from the request without declaring the `sso` scheme.

_log = structlog.get_logger(__name__)
_MAX_RETURN_TO: Final = 2048
_NO_STORE: Final = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def safe_return_to(value: str | None) -> str:
    """`value` when it is a same-origin path, else `/` (absolute or foreign URLs are ignored)."""
    if not value or len(value) > _MAX_RETURN_TO or not value.startswith("/"):
        return "/"
    if value.startswith(("//", "/\\")) or any(c == "\\" or ord(c) < 0x20 for c in value):
        return "/"
    parts = urlsplit(value)
    if parts.scheme or parts.netloc or parts.path.startswith("/auth/"):
        return "/"
    return value


def _constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode(), right.encode())


def _redirect(location: str) -> RedirectResponse:
    return RedirectResponse(location, status_code=HTTPStatus.FOUND, headers=_NO_STORE)


def _set_session_cookie(
    response: Response, names: CookieNames, session_id: str, max_age: int
) -> None:
    response.set_cookie(
        names.session,
        session_id,
        max_age=max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _set_login_cookie(
    response: Response, names: CookieNames, pending_id: str, max_age: int
) -> None:
    # Lax: it must come back on the IdP's top-level redirect to /auth/callback.
    response.set_cookie(
        names.login,
        pending_id,
        max_age=max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _set_csrf_cookie(response: Response, names: CookieNames, csrf_token: str, max_age: int) -> None:
    # Readable by the UI (double submit); Strict, so it never travels on cross-site requests.
    response.set_cookie(
        names.csrf,
        csrf_token,
        max_age=max_age,
        path="/",
        secure=True,
        httponly=False,
        samesite="strict",
    )


def _clear_login_cookie(response: Response, names: CookieNames) -> None:
    response.delete_cookie(names.login, path="/", secure=True, httponly=True, samesite="lax")


def _clear_cookies(response: Response, names: CookieNames) -> None:
    response.delete_cookie(names.session, path="/", secure=True, httponly=True, samesite="lax")
    response.delete_cookie(names.csrf, path="/", secure=True, httponly=False, samesite="strict")
    _clear_login_cookie(response, names)


class LoginFailedError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.BAD_REQUEST,
            "The login could not be completed; start again from /auth/login.",
            problem_type="login-failed",
            title="Login failed",
        )


@router.get(
    "/login",
    summary="Start OIDC login (Authorization Code + PKCE, Authlib BFF; research R14)",
    status_code=HTTPStatus.FOUND,
    response_class=RedirectResponse,
    responses={
        HTTPStatus.FOUND: {
            "description": "Redirect to the IdP authorization endpoint (state, nonce, PKCE"
            " challenge stored server-side)"
        }
    },
)
async def login(
    request: Request,
    services: SecurityDep,
    return_to: Annotated[
        str | None,
        Query(
            alias="returnTo",
            description="Same-origin path to return to after login (absolute or foreign URLs"
            " are ignored)",
            # Documented as in the contract; not enforced, because foreign values are ignored
            # (replaced by `/`) rather than rejected.
            json_schema_extra={"pattern": "^/"},
        ),
    ] = None,
) -> Response:
    oidc = services.oidc
    if oidc is None:
        raise ProblemError(HTTPStatus.SERVICE_UNAVAILABLE, "Login is not configured.")
    names = services.cookies
    previous_login = request.cookies.get(names.login)
    if previous_login:
        # Only this browser's earlier pending login is dropped; an authenticated session is left
        # alone (consume_login deletes LOGIN_PENDING rows only), so a cross-site link to
        # /auth/login cannot sign the user out.
        await services.session_store.consume_login(previous_login)
    state, nonce, verifier = new_token(), new_token(), new_token()
    try:
        authorization_url = await oidc.authorization_url(
            state=state, nonce=nonce, code_verifier=verifier
        )
    except OidcError as exc:
        _log.warning("oidc_login_unavailable", reason=exc.reason)
        raise ProblemError(
            HTTPStatus.SERVICE_UNAVAILABLE, "The identity provider is unavailable."
        ) from exc
    pending_id = await services.session_store.create_login(
        PendingLogin(
            state=state, nonce=nonce, pkce_verifier=verifier, return_to=safe_return_to(return_to)
        )
    )
    response = _redirect(authorization_url)
    _set_login_cookie(
        response, names, pending_id, int(services.lifetimes.login_timeout.total_seconds())
    )
    return response


@router.get(
    "/callback",
    summary="OIDC redirect URI; completes login and sets the __Host-roottrail_session cookie",
    status_code=HTTPStatus.FOUND,
    response_class=RedirectResponse,
    responses={
        HTTPStatus.FOUND: {
            "description": "Session created (new session id, cookie __Host-roottrail_session:"
            " HttpOnly,"
            " Secure, SameSite=Lax, Path=/); redirect to returnTo or /"
        },
        **problem_responses(
            {HTTPStatus.BAD_REQUEST: "Invalid or expired state, PKCE or nonce; no session created"}
        ),
    },
)
async def callback(
    request: Request,
    services: SecurityDep,
    code: Annotated[str, Query()],
    state: Annotated[str, Query()],
) -> Response:
    oidc = services.oidc
    if oidc is None:
        raise ProblemError(HTTPStatus.SERVICE_UNAVAILABLE, "Login is not configured.")
    names = services.cookies
    pending_id = request.cookies.get(names.login)
    # Single use: the pending login is deleted whether or not the rest succeeds.
    pending = await services.session_store.consume_login(pending_id) if pending_id else None
    if pending is None:
        _log.info("oidc_callback_rejected", reason="no_pending_login")
        raise LoginFailedError
    if not _constant_time_equal(state, pending.state):
        _log.info("oidc_callback_rejected", reason="state_mismatch")
        raise LoginFailedError
    try:
        tokens = await oidc.exchange_code(code=code, code_verifier=pending.pkce_verifier)
        claims = await oidc.validate_id_token(tokens.id_token, nonce=pending.nonce)
    except OidcError as exc:
        _log.info("oidc_callback_rejected", reason=exc.reason)
        raise LoginFailedError from exc
    previous_session = request.cookies.get(names.session)
    if previous_session:
        # The login this browser started has completed: never keep the previous session alive
        # next to the new one.
        await services.session_store.delete_session(previous_session)
    created = await services.session_store.create_session(
        Identity(
            subject=claims.subject,
            display_name=claims.display_name,
            groups=groups_from_claim(claims.groups_claim),
        ),
        id_token=tokens.id_token,
    )
    await services.session_store.purge_expired()
    response = _redirect(pending.return_to)
    max_age = int(services.lifetimes.absolute_timeout.total_seconds())
    _set_session_cookie(response, names, created.session_id, max_age)
    _set_csrf_cookie(response, names, created.csrf_token, max_age)
    _clear_login_cookie(response, names)
    return response


@router.post(
    "/logout",
    summary="End the session (server-side session deleted, cookie cleared) and redirect to the IdP"
    " end-session endpoint; needs X-CSRF-Token",
    status_code=HTTPStatus.FOUND,
    response_class=RedirectResponse,
    responses={
        HTTPStatus.FOUND: {"description": "Redirect to the IdP end-session endpoint"},
        **problem_responses({HTTPStatus.FORBIDDEN: None}),
    },
)
async def logout(
    request: Request,
    services: SecurityDep,
    session_id: Annotated[str | None, Security(session_cookie_scheme)] = None,
) -> Response:
    session = await services.session_store.get_session(session_id) if session_id else None
    location = "/"
    if session is not None and session_id:
        verify_csrf(request, session, services.cookies.csrf)
        await services.session_store.delete_session(session_id)
        if services.oidc is not None:
            try:
                location = (
                    await services.oidc.end_session_url(id_token_hint=session.id_token) or "/"
                )
            except OidcError as exc:
                _log.warning("oidc_end_session_unavailable", reason=exc.reason)
    elif session_id:
        # A stale cookie (expired or pending login): drop whatever row it names.
        await services.session_store.delete_session(session_id)
    response = _redirect(location)
    _clear_cookies(response, services.cookies)
    return response
