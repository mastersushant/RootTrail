"""`GET /health/live` and `GET /health/ready` for `roottrail-api` and `roottrail-worker` (T051).

Each process registers named checks. Readiness *conditions* decide the status (API: `db`, `schema`,
`killSwitch`; worker: the same with a confirmed kill-switch state). Readiness *details* are reported
but never make the process unready (API: `mattermost`, plan P18; worker: `vllm`, `mattermost`).
Liveness checks decide `/health/live` (worker: the scheduler loop ticked within 30 s).

Responses contain only check names and `UP`/`DOWN`: no error messages, hosts or versions. The
routes are not part of the OpenAPI document (`include_in_schema=False`, plan P17).
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from http import HTTPStatus
from typing import Final

import structlog
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

_log = structlog.get_logger(__name__)
DEFAULT_CHECK_TIMEOUT: Final = timedelta(seconds=2)

CheckFn = Callable[[], Awaitable[bool]]


class CheckKind(StrEnum):
    LIVENESS = "liveness"
    READINESS = "readiness"
    DETAIL = "detail"
    """Reported on `/health/ready`, never a readiness condition."""


class HealthStatus(StrEnum):
    UP = "UP"
    DOWN = "DOWN"


@dataclass(frozen=True, slots=True)
class HealthCheck:
    name: str
    kind: CheckKind
    check: CheckFn


@dataclass(slots=True)
class HealthRegistry:
    checks: list[HealthCheck] = field(default_factory=lambda: list[HealthCheck]())
    timeout: timedelta = DEFAULT_CHECK_TIMEOUT

    def add(self, name: str, kind: CheckKind, check: CheckFn) -> None:
        if any(existing.name == name for existing in self.checks):
            msg = f"duplicate health check {name!r}"
            raise ValueError(msg)
        self.checks.append(HealthCheck(name=name, kind=kind, check=check))

    async def _run(self, check: HealthCheck) -> HealthStatus:
        try:
            ok = await asyncio.wait_for(check.check(), timeout=self.timeout.total_seconds())
        except Exception as exc:  # noqa: BLE001 - any failure means DOWN
            _log.warning("health_check_failed", check=check.name, error=type(exc).__name__)
            return HealthStatus.DOWN
        return HealthStatus.UP if ok else HealthStatus.DOWN

    async def evaluate(
        self, kinds: Sequence[CheckKind]
    ) -> tuple[HealthStatus, dict[str, str], dict[str, str]]:
        """Overall status, condition results and detail results for checks of `kinds`."""
        selected = [check for check in self.checks if check.kind in kinds]
        results = await asyncio.gather(*(self._run(check) for check in selected))
        conditions: dict[str, str] = {}
        details: dict[str, str] = {}
        for check, result in zip(selected, results, strict=True):
            target = details if check.kind is CheckKind.DETAIL else conditions
            target[check.name] = result.value
        overall = (
            HealthStatus.UP
            if all(value == HealthStatus.UP for value in conditions.values())
            else HealthStatus.DOWN
        )
        return overall, conditions, details


async def _respond(registry: HealthRegistry, kinds: Sequence[CheckKind]) -> JSONResponse:
    overall, conditions, details = await registry.evaluate(kinds)
    body: dict[str, object] = {"status": overall.value, "checks": conditions}
    if details:
        body["details"] = details
    status = HTTPStatus.OK if overall is HealthStatus.UP else HTTPStatus.SERVICE_UNAVAILABLE
    return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store"})


def health_router(registry: HealthRegistry) -> APIRouter:
    router = APIRouter(prefix="/health", include_in_schema=False)

    @router.get("/live")
    async def live() -> JSONResponse:
        return await _respond(registry, (CheckKind.LIVENESS,))

    @router.get("/ready")
    async def ready() -> JSONResponse:
        return await _respond(registry, (CheckKind.READINESS, CheckKind.DETAIL))

    return router


def database_check(engine: AsyncEngine) -> CheckFn:
    """`db`: a `SELECT 1` round trip through the pool."""

    async def check() -> bool:
        async with engine.connect() as conn:
            return (await conn.execute(text("SELECT 1"))).scalar_one() == 1

    return check
