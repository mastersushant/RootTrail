"""`/api/v1/admin/memory-batches`: memory promotion batches and their waivers (T175c, FR-042, R22).

- `GET /admin/memory-batches` (`status`, `cursor`) and `GET /admin/memory-batches/{id}`: OPERATOR,
  AUDITOR, and members of `roottrail.benchmark.waiver.approver-groups` (they must see what they
  approve), else 403. Newest first, keyset-paginated (`nextCursor`). Metadata only: counts, run ids,
  per-metric report, waiver; never memory content.
- `POST /admin/memory-batches/{id}/waiver-approvals`: members of the approver groups only (else 403;
  AUDITOR is read-only). The caller's own SSO subject and group are recorded with the redacted
  reason (3-2000 characters, else 422); a second approval by the same user or group is 409; a batch
  that is not `REJECTED` with a regression is 422. The batch is `PROMOTED` once both groups have
  approved, by two different users (`roottrail_domain.dual_approval`, as the assist-gate waiver).

The API has no model access (P15): it never runs a promotion, it only records approvals.
"""

import base64
import binascii
import json
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.openapi import problem_responses
from roottrail_app.config import Settings
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.dependencies import (
    ForbiddenError,
    Principal,
    PrincipalDep,
    SecurityDep,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.dual_approval import (
    ApproverGroups,
    DuplicateApprovalError,
    NotAnApproverError,
)
from roottrail_domain.errors import NotFoundError, ValidationFailedError
from roottrail_domain.model import PromotionBatchStatus, Role
from roottrail_knowledge.benchmark.memory_promotion_service import (
    BatchNotWaivableError,
    BatchView,
    MemoryPromotionService,
)
from roottrail_safety.redaction import PipelineRedactor

__all__ = ["MEMORY_BATCH_SCHEMA", "batch_json", "build_memory_batches", "router"]

router = APIRouter(prefix="/api/v1/admin/memory-batches", tags=["imports"])

MAX_CURSOR: Final = 200

_UUID: Final = {"type": "string", "format": "uuid"}
_NULLABLE_UUID: Final = {"type": ["string", "null"], "format": "uuid"}
_NULLABLE_TIMESTAMP: Final = {"type": ["string", "null"], "format": "date-time"}
_NUMBER: Final = {"type": "number"}
WAIVER_SCHEMA: Final[dict[str, Any]] = {
    "type": ["object", "null"],
    "properties": {
        "reason": {"type": "string"},
        "approvals": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "group": {"type": "string"},
                    "reason": {"type": "string", "minLength": 3, "maxLength": 2000},
                    "at": {"type": "string", "format": "date-time"},
                },
            },
        },
    },
}
MEMORY_BATCH_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "id": _UUID,
        "status": {"type": "string", "enum": [s.value for s in PromotionBatchStatus]},
        "openedAt": {"type": "string", "format": "date-time"},
        "closedAt": _NULLABLE_TIMESTAMP,
        "entryCount": {"type": "integer"},
        "benchmarkRunId": _NULLABLE_UUID,
        "baselineRunId": _NULLABLE_UUID,
        "regression": {"type": ["boolean", "null"]},
        "report": {
            "type": ["object", "null"],
            "additionalProperties": {
                "type": "object",
                "properties": {"baseline": _NUMBER, "candidate": _NUMBER, "delta": _NUMBER},
            },
        },
        "waiver": WAIVER_SCHEMA,
        "decidedAt": _NULLABLE_TIMESTAMP,
        "decidedBy": {"type": ["string", "null"]},
    },
}


def _json_response(schema: dict[str, Any], description: str = "OK") -> dict[str, Any]:
    return {"description": description, "content": {"application/json": {"schema": schema}}}


# --- errors -----------------------------------------------------------------------------------


class MemoryBatchesUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Memory batches are unavailable.")


class BatchNotFoundError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.NOT_FOUND, "No such memory batch.", problem_type="not-found")


class InvalidCursorError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.BAD_REQUEST,
            "The cursor is not valid; start again without it.",
            problem_type="invalid-cursor",
            title="Bad request",
        )


class NotAWaiverApproverError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.FORBIDDEN,
            "Only members of the waiver approver groups may approve a waiver.",
            problem_type="forbidden",
            title="Forbidden",
        )


class DuplicateWaiverApprovalError(ProblemError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            HTTPStatus.CONFLICT, detail, problem_type="duplicate-approval", title="Conflict"
        )


class NotWaivableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "Only a REJECTED batch with a regression can be waived.",
            problem_type="not-waivable",
            title="Not waivable",
        )


class WaiverReasonRequiredError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "A reason of 3-2000 characters is required to approve a waiver.",
            problem_type="reason-required",
            title="Reason required",
        )


# --- dependencies -----------------------------------------------------------------------------


async def memory_batches(request: Request) -> MemoryPromotionService:
    service: object = getattr(request.app.state, "memory_batches", None)
    if not isinstance(service, MemoryPromotionService):
        raise MemoryBatchesUnavailableError
    return service


BatchesDep = Annotated[MemoryPromotionService, Depends(memory_batches)]
IdPath = Annotated[UUID, Path(alias="id")]


async def batch_reader(principal: PrincipalDep, security: SecurityDep) -> Principal:
    """OPERATOR, AUDITOR, or a member of a waiver approver group (else 403)."""
    caller = principal.caller
    if caller.roles & {Role.OPERATOR, Role.AUDITOR}:
        return principal
    if caller.groups & security.waiver_approver_groups:
        return principal
    raise ForbiddenError


ReaderDep = Annotated[Principal, Depends(batch_reader)]


class WaiverApprovalBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reason: str


def encode_cursor(opened_at: datetime, batch_id: UUID) -> str:
    raw = json.dumps([opened_at.isoformat(), str(batch_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    if len(cursor) > MAX_CURSOR:
        raise InvalidCursorError
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        at, batch_id = json.loads(raw)
        position = (datetime.fromisoformat(str(at)), UUID(str(batch_id)))
    except (binascii.Error, ValueError, TypeError) as exc:
        raise InvalidCursorError from exc
    if position[0].tzinfo is None:
        raise InvalidCursorError
    return position


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _str(value: UUID | None) -> str | None:
    return str(value) if value is not None else None


def batch_json(batch: BatchView) -> dict[str, Any]:
    return {
        "id": str(batch.id),
        "status": batch.status.value,
        "openedAt": batch.opened_at.isoformat(),
        "closedAt": _iso(batch.closed_at),
        "entryCount": batch.entry_count,
        "benchmarkRunId": _str(batch.benchmark_run_id),
        "baselineRunId": _str(batch.baseline_run_id),
        "regression": batch.regression,
        "report": dict(batch.report) if batch.report is not None else None,
        "waiver": dict(batch.waiver) if batch.waiver is not None else None,
        "decidedAt": _iso(batch.decided_at),
        "decidedBy": batch.decided_by,
    }


# --- routes -----------------------------------------------------------------------------------


@router.get(
    "",
    summary="Incident memory promotion batches and their benchmark results (FR-042, research R22)"
    " - OPERATOR, AUDITOR",
    response_model=None,
    responses={
        200: _json_response(
            {
                "type": "object",
                "properties": {
                    "items": {"type": "array", "items": MEMORY_BATCH_SCHEMA},
                    "nextCursor": {"type": ["string", "null"]},
                },
            }
        ),
        **problem_responses(
            {
                400: "Invalid cursor or status",
                401: None,
                403: "Neither OPERATOR, AUDITOR nor a waiver approver",
                503: "Memory batches are unavailable",
            }
        ),
    },
)
async def list_memory_batches(
    principal: ReaderDep,
    batches: BatchesDep,
    status: Annotated[PromotionBatchStatus | None, Query()] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    del principal
    page = await batches.list_batches(
        status=status, after=decode_cursor(cursor) if cursor else None
    )
    next_cursor = encode_cursor(*page.next_after) if page.next_after is not None else None
    return JSONResponse({"items": [batch_json(b) for b in page.items], "nextCursor": next_cursor})


@router.get(
    "/{id}",
    summary="One memory promotion batch (FR-042) - OPERATOR, AUDITOR",
    response_model=None,
    responses={
        200: _json_response(MEMORY_BATCH_SCHEMA),
        **problem_responses(
            {
                400: "Invalid id",
                401: None,
                403: "Neither OPERATOR, AUDITOR nor a waiver approver",
                404: "No such batch",
                503: "Memory batches are unavailable",
            }
        ),
    },
)
async def get_memory_batch(
    batch_id: IdPath, principal: ReaderDep, batches: BatchesDep
) -> JSONResponse:
    del principal
    batch = await batches.get(batch_id)
    if batch is None:
        raise BatchNotFoundError
    return JSONResponse(batch_json(batch))


@router.post(
    "/{id}/waiver-approvals",
    summary="Approve a waiver for a REJECTED batch (FR-042, Principle IV) - member of a configured"
    " approver group",
    response_model=None,
    responses={
        200: _json_response(
            MEMORY_BATCH_SCHEMA,
            "Approval recorded; batch PROMOTED when both approver groups have approved",
        ),
        **problem_responses(
            {
                400: "Invalid id or body",
                401: None,
                403: "Not a member of a waiver approver group (AUDITOR is read-only)",
                404: "No such batch",
                409: "The same user already approved this waiver, or the caller's approver"
                " group already approved it",
                422: "The batch is not a REJECTED batch with a regression, or no valid reason",
                503: "Memory batches are unavailable",
            }
        ),
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["reason"],
                        "properties": {"reason": {"type": "string", "maxLength": 2000}},
                    }
                }
            },
        }
    },
)
async def approve_memory_batch_waiver(
    request: Request, batch_id: IdPath, principal: PrincipalDep, batches: BatchesDep
) -> JSONResponse:
    """The caller's own SSO subject and approver group are recorded (none from the request)."""
    if not batches.is_approver(principal.caller):
        raise NotAWaiverApproverError
    try:
        body = WaiverApprovalBody.model_validate_json(await request.body())
    except ValidationError as exc:
        errors: list[Any] = [
            {"loc": ["body", *error["loc"][:2]], "type": error["type"]} for error in exc.errors()
        ]
        raise RequestValidationError(errors) from None
    try:
        batch = await batches.approve_waiver(batch_id, principal.caller, body.reason)
    except NotAnApproverError:
        raise NotAWaiverApproverError from None
    except DuplicateApprovalError as exc:
        raise DuplicateWaiverApprovalError(str(exc)) from None
    except NotFoundError:
        raise BatchNotFoundError from None
    except BatchNotWaivableError:
        raise NotWaivableError from None
    except ValidationFailedError:
        raise WaiverReasonRequiredError from None
    return JSONResponse(batch_json(batch))


def build_memory_batches(
    settings: Settings,
    engine: AsyncEngine,
    redactor: PipelineRedactor,
    *,
    clock: Clock | None = None,
) -> MemoryPromotionService:
    """The API's promotion service: reads batches and records waiver approvals (no model access)."""
    promotion = settings.memory.promotion
    return MemoryPromotionService(
        engine,
        clock or SystemClock(),
        redactor,
        tolerance=promotion.tolerance,
        evaluation_timeout=promotion.evaluation_timeout,
        approvers=ApproverGroups(settings.benchmark.waiver.approver_groups),
        redactor=redactor,
    )
