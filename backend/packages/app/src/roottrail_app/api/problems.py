"""RFC 7807 / RFC 9457 problem details for every error the API returns (T050).

Every error leaves the API as `application/problem+json` with the members of the contract's
`Problem` schema (`type`, `title`, `status`, `detail`, `instance`). Handlers never echo request
content: validation problems name the offending location and error type only, never the input, and
unexpected exceptions become a generic 500 whose detail says nothing about the cause (the exception
is logged by type only).

Request-validation errors are 400, not FastAPI's default 422: the contract documents malformed
requests as 400 (`contracts/openapi.yaml`), and the generated OpenAPI drops FastAPI's automatic
422 entries accordingly (`roottrail_app.api.openapi`).
"""

from http import HTTPStatus

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from roottrail_app.problem_details import (
    ABOUT_BLANK,
    PROBLEM_MEDIA_TYPE,
    PROBLEM_TYPE_PREFIX,
    Problem,
    ProblemError,
)

__all__ = [
    "PROBLEM_MEDIA_TYPE",
    "Problem",
    "ProblemError",
    "install_problem_handlers",
    "problem_response",
]

_log = structlog.get_logger(__name__)


def problem_response(
    status: int,
    *,
    detail: str | None = None,
    problem_type: str | None = None,
    title: str | None = None,
    instance: str | None = None,
    headers: dict[str, str] | None = None,
    extensions: dict[str, object] | None = None,
) -> JSONResponse:
    """Build an `application/problem+json` response."""
    problem = Problem(
        type=PROBLEM_TYPE_PREFIX + problem_type if problem_type else ABOUT_BLANK,
        title=title or _phrase(status),
        status=status,
        detail=detail,
        instance=instance,
    )
    body: dict[str, object] = problem.model_dump(exclude_none=True)
    if extensions:
        body.update({k: v for k, v in extensions.items() if k not in body})
    return JSONResponse(body, status_code=status, media_type=PROBLEM_MEDIA_TYPE, headers=headers)


def _phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Error"


def _instance(request: Request) -> str:
    # The path only: the query string may carry codes, states or other secrets.
    return request.url.path


async def _handle_problem(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, ProblemError):
        raise exc
    return problem_response(
        exc.status,
        detail=exc.detail,
        problem_type=exc.problem_type,
        title=exc.title,
        instance=_instance(request),
        headers=exc.headers,
    )


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        raise exc
    detail = exc.detail if exc.detail and exc.detail != _phrase(exc.status_code) else None
    return problem_response(
        exc.status_code,
        detail=detail,
        instance=_instance(request),
        headers=dict(exc.headers) if exc.headers else None,
    )


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise exc
    # Location and error type only; the rejected input is never echoed back.
    errors = [
        {
            "loc": [str(part) for part in error.get("loc", ())],
            "type": str(error.get("type", "invalid")),
        }
        for error in exc.errors()
    ]
    return problem_response(
        HTTPStatus.BAD_REQUEST,
        detail="The request is not valid.",
        problem_type="request-validation",
        title="Invalid request",
        instance=_instance(request),
        extensions={"errors": errors},
    )


async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
    # Type only: exception messages may contain content.
    _log.error("unhandled_exception", exception_type=type(exc).__name__, path=request.url.path)
    return problem_response(HTTPStatus.INTERNAL_SERVER_ERROR, instance=_instance(request))


def install_problem_handlers(app: FastAPI) -> None:
    """Register the problem handlers on `app` (incl. request-validation errors)."""
    app.add_exception_handler(ProblemError, _handle_problem)
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected)
