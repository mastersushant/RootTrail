"""CSRF protection for cookie-authenticated, state-changing requests (research R14).

Double submit bound to the session: at login the BFF sets the readable CSRF cookie
(`__Host-roottrail_csrf`; `roottrail_csrf` in the local and test profiles) with
a random token whose hash is stored in the session row. A state-changing request (`POST`, `PUT`,
`PATCH`, `DELETE`) must send the token in the `X-CSRF-Token` header; it must equal the cookie and
match the session's hash (constant-time). A cross-site page can neither read the cookie nor set the
header, and a token planted in the cookie by a sibling origin does not match the session.
"""

import hmac
from http import HTTPStatus
from typing import Final

from fastapi import Request

from roottrail_app.problem_details import ProblemError
from roottrail_app.security.sessions import WebSession, tokens_match

CSRF_HEADER: Final = "X-CSRF-Token"
SAFE_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


class CsrfRejectedError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.FORBIDDEN,
            "Missing or invalid CSRF token.",
            problem_type="csrf-rejected",
            title="CSRF check failed",
        )


def verify_csrf(request: Request, session: WebSession, csrf_cookie: str) -> None:
    """Raise `CsrfRejectedError` unless the request carries the session's CSRF token.

    `csrf_cookie` is the profile's CSRF cookie name (`SecurityServices.cookies.csrf`).
    """
    if request.method.upper() in SAFE_METHODS:
        return
    header = request.headers.get(CSRF_HEADER)
    cookie = request.cookies.get(csrf_cookie)
    if not header or not cookie:
        raise CsrfRejectedError
    header_matches_cookie = hmac.compare_digest(header.encode(), cookie.encode())
    header_matches_session = tokens_match(header, session.csrf_token_hash)
    if not (header_matches_cookie and header_matches_session):
        raise CsrfRejectedError
