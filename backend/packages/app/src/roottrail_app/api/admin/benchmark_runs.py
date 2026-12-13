"""`/api/v1/admin/benchmark-runs`: replay-benchmark runs and release-gate waivers (T175d, R17).

- `GET /admin/benchmark-runs` (`suite`, `releaseVersion`, `cursor`) and
  `GET /admin/benchmark-runs/{id}`: OPERATOR, AUDITOR and members of
  `roottrail.benchmark.waiver.approver-groups` (they must see what they approve), else 403. Newest
  first, keyset-paginated (`nextCursor`). Metadata, metrics and the published report (per-metric
  baseline, candidate and delta); never case content.
- `POST /admin/benchmark-runs/{id}/waiver-approvals`: members of the approver groups only (else 403;
  AUDITOR is read-only). The caller's own SSO subject and group are recorded with the redacted
  reason (3-2000 characters, else 422); a second approval by the same user or group is 409; a run
  that is not a `FAILED` `PILOT` run is 422. The gate is `WAIVED` once both groups have approved,
  by two different users (`BenchmarkRunWaiverService`, `roottrail_domain.dual_approval`); the
  release-gate hook then lets the upgrade proceed.

The API has no model access (P15): it never runs a suite, it only reads runs and records approvals.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.admin.memory_batches import (
    WAIVER_SCHEMA,
    DuplicateWaiverApprovalError,
    NotAWaiverApproverError,
    WaiverApprovalBody,
    WaiverReasonRequiredError,
    batch_reader,
    decode_cursor,
    encode_cursor,
)
from roottrail_app.api.openapi import problem_responses
from roottrail_app.config import Settings
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.dependencies import Principal, PrincipalDep
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.dual_approval import (
    ApproverGroups,
    DuplicateApprovalError,
    NotAnApproverError,
)
from roottrail_domain.errors import NotFoundError, ValidationFailedError
from roottrail_domain.model import BenchmarkGateStatus, BenchmarkRunStatus, BenchmarkSuite, Role
from roottrail_knowledge.benchmark.benchmark_run_waiver import (
    BenchmarkRunWaiverService,
    RunNotWaivableError,
)
from roottrail_safety.redaction import Redactor

__all__ = [
    "BENCHMARK_RUN_SCHEMA",
    "BenchmarkRunQuery",
    "BenchmarkRuns",
    "build_benchmark_runs",
    "router",
]

router = APIRouter(prefix="/api/v1/admin/benchmark-runs", tags=["imports"])

PAGE_SIZE: Final = 50
MAX_RELEASE: Final = 200

_UUID: Final = {"type": "string", "format": "uuid"}
_NULLABLE_UUID: Final = {"type": ["string", "null"], "format": "uuid"}
_NULLABLE_TIMESTAMP: Final = {"type": ["string", "null"], "format": "date-time"}
_NULLABLE_NUMBER: Final = {"type": ["number", "null"]}
REPORT_KEYS: Final = (
    "release",
    "gateStatus",
    "baselineRunId",
    "baselineRelease",
    "gatedMetrics",
    "regressed",
    "cases",
)
REPORT_SCHEMA: Final[dict[str, Any]] = {
    "type": ["object", "null"],
    "properties": {
        "release": {"type": "string"},
        "gateStatus": {"type": "string"},
        "baselineRunId": _NULLABLE_UUID,
        "baselineRelease": {"type": ["string", "null"]},
        "gatedMetrics": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "baseline": _NULLABLE_NUMBER,
                    "candidate": _NULLABLE_NUMBER,
                    "delta": _NULLABLE_NUMBER,
                },
            },
        },
        "regressed": {"type": "array", "items": {"type": "string"}},
        "cases": {"type": "integer"},
    },
}
BENCHMARK_RUN_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "id": _UUID,
        "suite": {"type": "string", "enum": [s.value for s in BenchmarkSuite]},
        "releaseVersion": {"type": "string"},
        "modelRoutingVersion": {"type": "string"},
        "status": {"type": "string", "enum": [s.value for s in BenchmarkRunStatus]},
        "failureReason": {"type": ["string", "null"]},
        "startedAt": {"type": "string", "format": "date-time"},
        "finishedAt": _NULLABLE_TIMESTAMP,
        "caseCount": {"type": "integer"},
        "metrics": {"type": "object", "additionalProperties": _NULLABLE_NUMBER},
        "baselineRunId": _NULLABLE_UUID,
        "regression": {"type": ["boolean", "null"]},
        "gateStatus": {"type": "string", "enum": [s.value for s in BenchmarkGateStatus]},
        "waiver": WAIVER_SCHEMA,
        "publishedAt": _NULLABLE_TIMESTAMP,
        "report": REPORT_SCHEMA,
    },
}

_COLUMNS: Final = (
    "id, suite, release_version, model_routing_version, status, failure_reason, started_at, "
    "finished_at, case_count, metrics, baseline_run_id, regression, gate_status, waiver, "
    "published_at, report"
)


def _json_response(schema: dict[str, Any], description: str = "OK") -> dict[str, Any]:
    return {"description": description, "content": {"application/json": {"schema": schema}}}


# --- errors -----------------------------------------------------------------------------------


class BenchmarkRunsUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Benchmark runs are unavailable.")


class RunNotFoundError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.NOT_FOUND, "No such benchmark run.", problem_type="not-found")


class BenchmarkRunNotWaivableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            "Only a PILOT run whose release gate FAILED can be waived.",
            problem_type="not-waivable",
            title="Not waivable",
        )


# --- reads ------------------------------------------------------------------------------------


def _mapping(value: object) -> Mapping[str, Any] | None:
    if isinstance(value, str):
        value = json.loads(value)
    if isinstance(value, Mapping):
        return value  # pyright: ignore[reportUnknownVariableType]
    return None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def run_json(row: Mapping[str, Any]) -> dict[str, Any]:
    """One `roottrail.benchmark_run` row as the contract's `BenchmarkRun`."""
    report = _mapping(row["report"])
    baseline: UUID | None = row["baseline_run_id"]
    return {
        "id": str(row["id"]),
        "suite": row["suite"],
        "releaseVersion": row["release_version"],
        "modelRoutingVersion": row["model_routing_version"],
        "status": row["status"],
        "failureReason": row["failure_reason"],
        "startedAt": row["started_at"].isoformat(),
        "finishedAt": _iso(row["finished_at"]),
        "caseCount": row["case_count"],
        "metrics": dict(_mapping(row["metrics"]) or {}),
        "baselineRunId": str(baseline) if baseline is not None else None,
        "regression": row["regression"],
        "gateStatus": row["gate_status"],
        "waiver": dict(waiver) if (waiver := _mapping(row["waiver"])) is not None else None,
        "publishedAt": _iso(row["published_at"]),
        "report": {k: report[k] for k in REPORT_KEYS if k in report} if report else None,
    }


class BenchmarkRunQuery:
    """Reads `roottrail.benchmark_run` (revision 0014) as the runtime `roottrail_app` role."""

    def __init__(self, engine: AsyncEngine, page_size: int = PAGE_SIZE) -> None:
        self._engine = engine
        self.page_size = page_size

    async def page(
        self,
        *,
        suite: BenchmarkSuite | None = None,
        release: str | None = None,
        after: tuple[datetime, UUID] | None = None,
    ) -> list[dict[str, Any]]:
        """Up to `page_size + 1` rows, newest first (the extra row says a next page exists)."""
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": self.page_size + 1}
        if suite is not None:
            clauses.append("suite = :suite")
            params["suite"] = suite.value
        if release is not None:
            clauses.append("release_version = :release")
            params["release"] = release
        if after is not None:
            clauses.append("(started_at, id) < (:after_at, :after_id)")
            params["after_at"], params["after_id"] = after
        condition = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = text(
            f"SELECT {_COLUMNS} FROM roottrail.benchmark_run{condition} "  # noqa: S608 - constant
            "ORDER BY started_at DESC, id DESC LIMIT :limit"
        )
        async with self._engine.connect() as conn:
            return [dict(row) for row in (await conn.execute(sql, params)).mappings()]

    async def get(self, run_id: UUID) -> dict[str, Any] | None:
        sql = text(f"SELECT {_COLUMNS} FROM roottrail.benchmark_run WHERE id = :id")  # noqa: S608
        async with self._engine.connect() as conn:
            row = (await conn.execute(sql, {"id": run_id})).mappings().first()
        return dict(row) if row is not None else None


@dataclass(frozen=True, slots=True)
class BenchmarkRuns:
    """`app.state.benchmark_runs`: the run reader and the release-gate waiver service."""

    query: BenchmarkRunQuery
    waivers: BenchmarkRunWaiverService


# --- dependencies -----------------------------------------------------------------------------


async def benchmark_runs(request: Request) -> BenchmarkRuns:
    runs: object = getattr(request.app.state, "benchmark_runs", None)
    if not isinstance(runs, BenchmarkRuns):
        raise BenchmarkRunsUnavailableError
    return runs


RunsDep = Annotated[BenchmarkRuns, Depends(benchmark_runs)]
ReaderDep = Annotated[Principal, Depends(batch_reader)]
IdPath = Annotated[UUID, Path(alias="id")]


# --- routes -----------------------------------------------------------------------------------


@router.get(
    "",
    summary="Replay-benchmark runs and reports per release (Principle IV, research R17)"
    " - OPERATOR, AUDITOR, waiver approvers",
    response_model=None,
    responses={
        200: _json_response(
            {
                "type": "object",
                "properties": {
                    "items": {"type": "array", "items": BENCHMARK_RUN_SCHEMA},
                    "nextCursor": {"type": ["string", "null"]},
                },
            }
        ),
        **problem_responses(
            {
                400: "Invalid cursor, suite or release version",
                401: None,
                403: "Neither OPERATOR, AUDITOR nor a waiver approver",
                503: "Benchmark runs are unavailable",
            }
        ),
    },
)
async def list_benchmark_runs(
    principal: ReaderDep,
    runs: RunsDep,
    suite: Annotated[BenchmarkSuite | None, Query()] = None,
    release_version: Annotated[
        str | None, Query(alias="releaseVersion", max_length=MAX_RELEASE)
    ] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    del principal
    found = await runs.query.page(
        suite=suite, release=release_version, after=decode_cursor(cursor) if cursor else None
    )
    page = found[: runs.query.page_size]
    next_cursor = (
        encode_cursor(page[-1]["started_at"], page[-1]["id"])
        if len(found) > runs.query.page_size
        else None
    )
    return JSONResponse({"items": [run_json(r) for r in page], "nextCursor": next_cursor})


@router.get(
    "/{id}",
    summary="One replay-benchmark run with its published report (Principle IV) - OPERATOR,"
    " AUDITOR, waiver approvers",
    response_model=None,
    responses={
        200: _json_response(BENCHMARK_RUN_SCHEMA),
        **problem_responses(
            {
                400: "Invalid id",
                401: None,
                403: "Neither OPERATOR, AUDITOR nor a waiver approver",
                404: "No such run",
                503: "Benchmark runs are unavailable",
            }
        ),
    },
)
async def get_benchmark_run(run_id: IdPath, principal: ReaderDep, runs: RunsDep) -> JSONResponse:
    del principal
    row = await runs.query.get(run_id)
    if row is None:
        raise RunNotFoundError
    return JSONResponse(run_json(row))


@router.post(
    "/{id}/waiver-approvals",
    summary="Approve a waiver for a regressing release-gate run (Principle IV) - member of a"
    " configured approver group",
    response_model=None,
    responses={
        200: _json_response(
            BENCHMARK_RUN_SCHEMA,
            "Approval recorded; gateStatus WAIVED when both approver groups have approved",
        ),
        **problem_responses(
            {
                400: "Invalid id or body",
                401: None,
                403: "Not a member of a waiver approver group (AUDITOR is read-only)",
                404: "No such run",
                409: "The same user already approved this waiver, or the caller's approver"
                " group already approved it",
                422: "The run is not a FAILED PILOT run, or no valid reason",
                503: "Benchmark runs are unavailable",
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
async def approve_benchmark_run_waiver(
    request: Request, run_id: IdPath, principal: PrincipalDep, runs: RunsDep
) -> JSONResponse:
    """The caller's own SSO subject and approver group are recorded (none from the request)."""
    if not runs.waivers.is_approver(principal.caller):
        raise NotAWaiverApproverError
    try:
        body = WaiverApprovalBody.model_validate_json(await request.body())
    except ValidationError as exc:
        errors: list[Any] = [
            {"loc": ["body", *error["loc"][:2]], "type": error["type"]} for error in exc.errors()
        ]
        raise RequestValidationError(errors) from None
    try:
        role = next((r for r in (Role.OPERATOR, Role.VIEWER) if r in principal.caller.roles), None)
        await runs.waivers.approve(run_id, principal.caller, body.reason, role=role)
    except NotAnApproverError:
        raise NotAWaiverApproverError from None
    except DuplicateApprovalError as exc:
        raise DuplicateWaiverApprovalError(str(exc)) from None
    except NotFoundError:
        raise RunNotFoundError from None
    except RunNotWaivableError:
        raise BenchmarkRunNotWaivableError from None
    except ValidationFailedError:
        raise WaiverReasonRequiredError from None
    row = await runs.query.get(run_id)
    if row is None:  # pragma: no cover - runs are never deleted (revision 0014)
        raise RunNotFoundError
    return JSONResponse(run_json(row))


def build_benchmark_runs(
    settings: Settings,
    engine: AsyncEngine,
    redactor: Redactor,
    *,
    clock: Clock | None = None,
    page_size: int = PAGE_SIZE,
) -> BenchmarkRuns:
    """The API's run reader and waiver service (no model access, P15)."""
    return BenchmarkRuns(
        query=BenchmarkRunQuery(engine, page_size),
        waivers=BenchmarkRunWaiverService(
            engine,
            ApproverGroups(settings.benchmark.waiver.approver_groups),
            redactor,
            clock or SystemClock(),
        ),
    )
