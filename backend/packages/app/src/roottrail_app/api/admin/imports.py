"""`POST /api/v1/admin/imports` and `GET /api/v1/admin/imports/{id}` (T172; FR-033, US6-3, R6).

Both need OPERATOR plus the platform-operator group (the import is a global action). The upload
is read in bounded chunks (413 beyond `BundleLimits.max_bundle_bytes`), checked cheaply here (zip
layout, size and entry limits, manifest schema: 422 with a reason code, never content), stored in
`import_run.bundle` and queued (`status=VALIDATING`, unclaimed). `roottrail-worker`
(`roottrail_app.worker.import_runner`) claims it, validates every line, redacts, imports and
writes the report and the `IMPORT_RUN` audit event; the caller polls `GET .../{id}`. The API never
embeds (plan P15) and never persists any incident content.
"""

import asyncio
import hashlib
import uuid
from http import HTTPStatus
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, File, Path, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.openapi import problem_responses
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.dependencies import Principal, require_platform_operator
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import Role
from roottrail_knowledge.importer import (
    BundleError,
    BundleLimits,
    ImportValidator,
    ManifestError,
    read_bundle,
)
from roottrail_knowledge.importer.import_store import ImportRunRow, ImportStore

__all__ = ["IMPORT_RUN_SCHEMA", "ImportEndpoint", "import_run_json", "router"]

router = APIRouter(prefix="/api/v1/admin/imports", tags=["imports"])

_CHUNK: Final = 1024 * 1024
_INT: Final = {"type": "integer"}
IMPORT_RUN_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "dryRun": {"type": "boolean"},
        "status": {"type": "string", "enum": ["VALIDATING", "IMPORTING", "COMPLETED", "FAILED"]},
        "promotionBatchId": {"type": ["string", "null"], "format": "uuid"},
        "startedBy": {"type": "string"},
        "startedAt": {"type": "string", "format": "date-time"},
        "finishedAt": {"type": ["string", "null"], "format": "date-time"},
        "failureReason": {"type": ["string", "null"]},
        "counts": {
            "type": "object",
            "properties": {
                "total": _INT,
                "imported": _INT,
                "updated": _INT,
                "unchanged": _INT,
                "skipped": _INT,
                "benchmarkReplayable": _INT,
                "benchmarkLabelOnly": _INT,
                "redactions": {"type": "object", "additionalProperties": _INT},
            },
        },
        "skipped": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": _INT,
                    "sourceId": {"type": "string"},
                    "reason": {"type": "string"},
                    "detail": {"type": "string"},
                },
            },
        },
    },
}
_RUN_RESPONSE: Final = {"application/json": {"schema": IMPORT_RUN_SCHEMA}}


class ImportEndpoint:
    """What the import routes need; stored on `app.state.imports`."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        limits: BundleLimits | None = None,
        clock: Clock | None = None,
        store: ImportStore | None = None,
    ) -> None:
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.limits = limits or BundleLimits()
        self.clock: Clock = clock or SystemClock()
        self.store = store or ImportStore()
        self.validator = ImportValidator()


class ImportsUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Imports are unavailable.")


class BundleTooLargeError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            "The bundle exceeds the upload size limit.",
            problem_type="bundle-too-large",
            title="Bundle too large",
        )


class InvalidBundleError(ProblemError):
    def __init__(self, reason: str) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            f"The bundle was refused: {reason}.",
            problem_type="invalid-bundle",
            title="Invalid bundle",
        )


class ImportRunNotFoundError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.NOT_FOUND, "No such import run.")


async def import_endpoint(request: Request) -> ImportEndpoint:
    endpoint: object = getattr(request.app.state, "imports", None)
    if not isinstance(endpoint, ImportEndpoint):
        raise ImportsUnavailableError
    return endpoint


EndpointDep = Annotated[ImportEndpoint, Depends(import_endpoint)]
PlatformOperatorDep = Annotated[Principal, Depends(require_platform_operator)]


def import_run_json(run: ImportRunRow) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "dryRun": run.dry_run,
        "status": run.status.value,
        "promotionBatchId": str(run.promotion_batch_id) if run.promotion_batch_id else None,
        "startedBy": run.started_by,
        "startedAt": run.started_at.isoformat(),
        "finishedAt": run.finished_at.isoformat() if run.finished_at else None,
        "failureReason": run.failure_reason,
        "counts": dict(run.counts),
        "skipped": list(run.skipped),
    }


async def _read_upload(upload: UploadFile, limit: int) -> bytes:
    out = bytearray()
    while chunk := await upload.read(_CHUNK):
        out += chunk
        if len(out) > limit:
            raise BundleTooLargeError
    return bytes(out)


def _precheck(endpoint: ImportEndpoint, data: bytes) -> None:
    bundle = read_bundle(data, endpoint.limits)
    endpoint.validator.manifest(bundle.manifest)


@router.post(
    "",
    summary="Run the one-time historical incident import (FR-033, US6-3) - OPERATOR",
    status_code=HTTPStatus.ACCEPTED,
    response_model=None,
    responses={
        202: {"description": "Accepted; poll the run", "content": _RUN_RESPONSE},
        **problem_responses(
            {
                400: None,
                401: None,
                403: None,
                413: "Bundle too large",
                422: "Invalid bundle or manifest",
                503: None,
            }
        ),
    },
)
async def start_import(
    principal: PlatformOperatorDep,
    endpoint: EndpointDep,
    bundle: Annotated[
        UploadFile,
        File(
            description=(
                "zip with manifest.json, incidents.jsonl, attachments/ "
                "(historical-incident-import.v1.schema.json)"
            )
        ),
    ],
    dry_run: Annotated[bool, Query(alias="dryRun")] = True,  # noqa: FBT002 - query parameter
) -> JSONResponse:
    data = await _read_upload(bundle, endpoint.limits.max_bundle_bytes)
    try:
        await asyncio.to_thread(_precheck, endpoint, data)
    except (BundleError, ManifestError) as exc:
        raise InvalidBundleError(exc.reason) from exc
    run_id = uuid.uuid4()
    role = Role.OPERATOR if Role.OPERATOR in principal.caller.roles else None
    async with endpoint.sessions.begin() as db:
        await endpoint.store.queue_run(
            db,
            run_id=run_id,
            started_by=principal.caller.subject,
            started_role=role,
            dry_run=dry_run,
            bundle=data,
            bundle_sha256=hashlib.sha256(data).hexdigest(),
            now=endpoint.clock.now(),
        )
    run = await _get(endpoint.sessions, endpoint.store, run_id)
    return JSONResponse(import_run_json(run), status_code=HTTPStatus.ACCEPTED)


async def _get(
    sessions: async_sessionmaker[AsyncSession], store: ImportStore, run_id: uuid.UUID
) -> ImportRunRow:
    async with sessions() as db:
        run = await store.get_run(db, run_id)
    if run is None:
        raise ImportRunNotFoundError
    return run


@router.get(
    "/{id}",
    summary="An import run and its report",
    response_model=None,
    responses={
        200: {"description": "OK", "content": _RUN_RESPONSE},
        **problem_responses({400: None, 401: None, 403: None, 404: None, 503: None}),
    },
)
async def get_import(
    principal: PlatformOperatorDep,
    endpoint: EndpointDep,
    run_id: Annotated[uuid.UUID, Path(alias="id")],
) -> JSONResponse:
    del principal
    return JSONResponse(import_run_json(await _get(endpoint.sessions, endpoint.store, run_id)))
