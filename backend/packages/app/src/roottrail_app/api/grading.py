"""`POST/GET /api/v1/investigations/{id}/grades`: grades from the web UI (US3; FR-028, FR-030,
FR-036, FR-040, FR-043; T139).

- `POST`: the caller must see the service (else 404, `require_visible`) and may grade it (else 403,
  `require_gradable`: a VIEWER or OPERATOR in an owning group, never AUDITOR). The body is
  normalised into a `GradeCommand` with `channel=WEB` and recorded by
  `roottrail_knowledge.grading.GradeService`, which redacts the actual cause and the postmortem
  before storage, never fetches the postmortem link, sets the grader from the authenticated
  subject (never from the body), keeps the history (latest wins), audits `GRADE_RECORDED` /
  `GRADE_CHANGED` with metadata only and records a `ROOTTRAIL_ACTION` acknowledgement.
  400 for a body of the wrong shape, 422 for a grading-rule violation, 409 for an investigation
  that has not ended or was purged.
- `GET`: the grade history, newest first, for every role that sees the service (the read-all
  AUDITOR included).

The API makes no model call (plan P15): memory entries written with a grade are embedded later by
the worker.
"""

from dataclasses import dataclass
from http import HTTPStatus
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.openapi import problem_responses
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.access import (
    VisibleServicesDep,
    require_gradable,
    require_visible,
)
from roottrail_app.security.dependencies import ForbiddenError, PrincipalDep, SecurityDep
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.errors import (
    AccessDeniedError,
    ConflictError,
    NotFoundError,
    ValidationFailedError,
)
from roottrail_domain.model import GradeChannel, GradeVerdict, RootCauseCategory, Usefulness
from roottrail_domain.ports import ServiceAccessPolicy
from roottrail_investigation.ack import AcknowledgementService
from roottrail_knowledge.grading import (
    ACTUAL_CAUSE_MAX,
    POSTMORTEM_URL_MAX,
    WEB_POSTMORTEM_TEXT_MAX,
    GradeCommand,
    GradedMemorySink,
    GradeService,
    NoOpGradedMemorySink,
    RedactedGrade,
)
from roottrail_safety.redaction import Redactor
from roottrail_safety.trace import AuditEventStore

__all__ = ["GradingEndpoint", "build_grading", "grade_json", "router"]

router = APIRouter(prefix="/api/v1/investigations", tags=["grading"])

# --- contract schemas (contracts/openapi.yaml) --------------------------------------------------
_VERDICTS: Final = [v.value for v in GradeVerdict]
_CATEGORIES: Final = [c.value for c in RootCauseCategory]
_USEFULNESS: Final = [u.value for u in Usefulness]
GRADE_REQUEST_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["verdict"],
    "properties": {
        "verdict": {"type": "string", "enum": _VERDICTS},
        "actualRootCause": {"type": "string", "maxLength": ACTUAL_CAUSE_MAX},
        "actualCategory": {"type": "string", "enum": _CATEGORIES},
        "usefulness": {"type": "string", "enum": _USEFULNESS},
        "postmortemUrl": {
            "type": "string",
            "format": "uri",
            "maxLength": POSTMORTEM_URL_MAX,
            "pattern": "^https?://",
        },
        "postmortemText": {"type": "string", "maxLength": WEB_POSTMORTEM_TEXT_MAX},
    },
}
GRADE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "verdict": {"type": ["string", "null"], "enum": [*_VERDICTS, None]},
        "actualRootCause": {"type": ["string", "null"], "maxLength": ACTUAL_CAUSE_MAX},
        "actualCategory": {"type": ["string", "null"], "enum": [*_CATEGORIES, None]},
        "usefulness": {"type": ["string", "null"], "enum": [*_USEFULNESS, None]},
        "id": {"type": "string", "format": "uuid"},
        "grader": {"type": "string"},
        "channel": {"type": "string", "enum": [c.value for c in GradeChannel]},
        "createdAt": {"type": "string", "format": "date-time"},
        "supersedes": {"type": ["string", "null"], "format": "uuid"},
        "postmortemUrl": {
            "type": ["string", "null"],
            "format": "uri",
            "maxLength": POSTMORTEM_URL_MAX,
        },
        "postmortemText": {"type": ["string", "null"], "maxLength": WEB_POSTMORTEM_TEXT_MAX},
    },
}


class GradeRequestBody(BaseModel):
    """`GradeRequest` shapes only; the grading rules (and limits) are `GradeCommand`'s (422)."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")

    verdict: GradeVerdict
    actual_root_cause: str | None = None
    actual_category: RootCauseCategory | None = None
    usefulness: Usefulness | None = None
    postmortem_url: str | None = None
    postmortem_text: str | None = None


def grade_json(grade: RedactedGrade) -> dict[str, Any]:
    """The contract's `Grade` (texts are the redacted stored values)."""
    return {
        "id": str(grade.id),
        "verdict": grade.verdict.value if grade.verdict is not None else None,
        "actualRootCause": grade.actual_root_cause,
        "actualCategory": grade.actual_category.value if grade.actual_category else None,
        "usefulness": grade.usefulness.value if grade.usefulness else None,
        "grader": grade.grader,
        "channel": grade.channel.value,
        "createdAt": grade.created_at.isoformat(),
        "supersedes": str(grade.supersedes_id) if grade.supersedes_id else None,
        "postmortemUrl": grade.postmortem_url,
        "postmortemText": grade.postmortem_text,
    }


# --- wiring -----------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class GradingEndpoint:
    service: GradeService


def build_grading(
    engine: AsyncEngine,
    redactor: Redactor,
    access: ServiceAccessPolicy,
    *,
    memory: GradedMemorySink | None = None,
    clock: Clock | None = None,
) -> GradingEndpoint:
    """`GradeService` over the `roottrail_app` engine. `memory` defaults to a no-op until the
    composition root passes `MemoryWriter` (T141)."""
    return GradingEndpoint(
        GradeService(
            async_sessionmaker[AsyncSession](engine, expire_on_commit=False),
            redactor=redactor,
            audit=AuditEventStore(redactor),
            access=access,
            acknowledgements=AcknowledgementService(engine),
            memory=memory or NoOpGradedMemorySink(),
            clock=clock or SystemClock(),
        )
    )


# --- errors -----------------------------------------------------------------------------------
class InvestigationNotFoundError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.NOT_FOUND, "No such investigation.", problem_type="not-found")


class GradeInvalidError(ProblemError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            detail,
            problem_type="grade-invalid",
            title="Invalid grade",
        )


class NotGradableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.CONFLICT,
            "The investigation cannot be graded: it has not ended or was purged.",
            problem_type="not-gradable",
        )


class GradingUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Grading is unavailable.")


async def grading_endpoint(request: Request) -> GradingEndpoint:
    endpoint: object = getattr(request.app.state, "grading", None)
    if not isinstance(endpoint, GradingEndpoint):
        raise GradingUnavailableError
    return endpoint


EndpointDep = Annotated[GradingEndpoint, Depends(grading_endpoint)]
IdPath = Annotated[UUID, Path(alias="id")]


async def _parse_body(request: Request) -> GradeRequestBody:
    raw = await request.body()
    try:
        return GradeRequestBody.model_validate_json(raw)
    except ValidationError as exc:
        # Shape errors only (no input echoed): 400 like every request-validation error.
        errors: list[Any] = [
            {"loc": ["body", *error["loc"][:2]], "type": error["type"]} for error in exc.errors()
        ]
        raise RequestValidationError(errors) from None


def _rule_message(exc: ValidationError) -> str:
    """The first rule message of a `GradeCommand` (our own texts; never the input)."""
    for error in exc.errors():
        message = str(error.get("msg", ""))
        if message:
            return message.removeprefix("Value error, ")
    return "The grade violates the grading rules."


# --- routes -----------------------------------------------------------------------------------
@router.get(
    "/{id}/grades",
    summary="Grade history, newest first (FR-030)",
    response_model=None,
    responses={
        200: {
            "description": "OK",
            "content": {"application/json": {"schema": {"type": "array", "items": GRADE_SCHEMA}}},
        },
        **problem_responses(
            {
                400: "Invalid id",
                401: None,
                404: "No such investigation, or its service is not visible to the caller",
                503: "Grading is unavailable",
            }
        ),
    },
)
async def list_grades(
    investigation_id: IdPath,
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    endpoint: EndpointDep,
) -> JSONResponse:
    del principal  # authentication only; the scope decides visibility
    target = await endpoint.service.target(investigation_id)
    require_visible(scope, target.service_id if target else None, "investigation")
    grades = await endpoint.service.history(investigation_id)
    return JSONResponse([grade_json(g) for g in grades])


@router.post(
    "/{id}/grades",
    summary="Record or change a grade from the web UI (FR-028, US3-1, US3-4)",
    status_code=HTTPStatus.CREATED,
    response_model=None,
    responses={
        201: {"description": "Created", "content": {"application/json": {"schema": GRADE_SCHEMA}}},
        **problem_responses(
            {
                400: "Invalid id or body",
                401: None,
                403: "AUDITOR, or not a member of one of the service's owning groups",
                404: "No such investigation, or its service is not visible to the caller",
                409: "The investigation has not ended or was purged",
                422: "The grade violates the grading rules",
                503: "Grading is unavailable",
            }
        ),
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": GRADE_REQUEST_SCHEMA}},
        }
    },
)
async def record_grade(
    request: Request,
    investigation_id: IdPath,
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    security: SecurityDep,
    endpoint: EndpointDep,
) -> JSONResponse:
    target = await endpoint.service.target(investigation_id)
    require_visible(scope, target.service_id if target else None, "investigation")
    assert target is not None  # noqa: S101 - require_visible raised otherwise
    require_gradable(principal, security, target.owning_groups)
    body = await _parse_body(request)
    try:
        command = GradeCommand(
            investigation_id=investigation_id,
            channel=GradeChannel.WEB,
            verdict=body.verdict,
            actual_cause=body.actual_root_cause,
            category=body.actual_category,
            usefulness=body.usefulness,
            postmortem_url=body.postmortem_url,
            postmortem_text=body.postmortem_text,
        )
    except ValidationError as exc:
        raise GradeInvalidError(_rule_message(exc)) from None
    try:
        grade = await endpoint.service.grade(command, principal.caller)
    except NotFoundError:
        raise InvestigationNotFoundError from None
    except AccessDeniedError:
        raise ForbiddenError from None
    except ConflictError:
        raise NotGradableError from None
    except ValidationFailedError as exc:
        raise GradeInvalidError(str(exc)) from None
    return JSONResponse(
        grade_json(grade),
        status_code=HTTPStatus.CREATED,
        headers={"Location": f"/api/v1/investigations/{investigation_id}/grades"},
    )
