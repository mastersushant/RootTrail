"""Kill switch endpoints and the API replica's kill-switch state (T105, T106; FR-017, FR-038).

- `GET /api/v1/kill-switch`: any role; the global switch and the switches of the services the
  caller may see (`SERVICE:<key>`).
- `PUT /api/v1/kill-switch/global`: OPERATOR plus the platform-operator group (a global action),
  else 403.
- `PUT /api/v1/services/{key}/kill-switch`: OPERATOR allowed to configure the service through the
  `ServiceAccessPolicy` port (`roottrail_app.security.access`: 404 outside the caller's services,
  403 when visible but not configurable, e.g. AUDITOR or a non-owning operator; T108 decides the
  group rule, this module only asks the port).

Each change is one transaction in `KillSwitchService` (row, `KILL_SWITCH_ACTIVATED`/`RELEASED`
audit, `NOTIFY`); every replica's listener applies it within seconds (poll fallback 2 s). Errors
(400/401/403/404/503, as each operation declares) are problem details.

`KillSwitchApi` also holds this replica's `KillSwitchState`, kept current by a `KillSwitchListener`
started with the app: intake records new alerts `STOPPED` while a switch is active or the state is
unconfirmed (fail closed, T106).
"""

import asyncio
import contextlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Annotated, Any, Final

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_app.api.openapi import problem_responses
from roottrail_app.api.services import CatalogDep, KeyParam
from roottrail_app.config.settings import Settings
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.access import (
    NotVisibleError,
    VisibleServicesDep,
    require_configurable,
    require_visible,
)
from roottrail_app.security.dependencies import (
    Principal,
    SecurityDep,
    require_platform_operator,
    require_role,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import Role
from roottrail_safety.killswitch import (
    GLOBAL_SCOPE,
    MAX_REASON_LENGTH,
    KillSwitchGuard,
    KillSwitchListener,
    KillSwitchRecord,
    KillSwitchService,
    KillSwitchState,
)
from roottrail_safety.trace import AuditEventStore, ContentScrubber

__all__ = ["KillSwitchApi", "KillSwitchChange", "build_kill_switch_api", "router"]

router = APIRouter(prefix="/api/v1", tags=["safety"])

KILL_SWITCH_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "scope": {"type": "string"},
        "active": {"type": "boolean"},
        "reason": {"type": "string"},
        "changedBy": {"type": "string"},
        "changedAt": {"type": "string", "format": "date-time"},
    },
}


class KillSwitchChange(BaseModel):
    """contracts/openapi.yaml `KillSwitchChange` (at most 2000 characters, checked in the route)."""

    active: bool
    reason: str = Field(min_length=3)


@dataclass(slots=True)
class KillSwitchApi:
    """What the kill-switch routes and intake need; stored on `app.state.kill_switch`."""

    service: KillSwitchService
    state: KillSwitchState
    guard: KillSwitchGuard
    listener: KillSwitchListener | None = None
    """Keeps `state` current; `None` in tests that drive `state` directly."""
    _task: asyncio.Task[None] | None = field(default=None, repr=False)

    def start(self) -> None:
        """Start the listener (idempotent); call on the running event loop."""
        if self.listener is not None and self._task is None:
            self._task = asyncio.create_task(self.listener.run(), name="kill-switch-listener")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def build_kill_switch_api(
    settings: Settings,
    sessions: async_sessionmaker[AsyncSession],
    scrubber: ContentScrubber,
    conninfo: str,
    clock: Clock | None = None,
) -> KillSwitchApi:
    """`conninfo`: libpq connection string of the `roottrail_app` role (the listener's own
    connection). The state is fail closed (`UNCONFIRMED`) until the listener's first read."""
    state = KillSwitchState(clock or SystemClock(), settings.kill_switch)
    return KillSwitchApi(
        service=KillSwitchService(sessions, AuditEventStore(scrubber)),
        state=state,
        guard=KillSwitchGuard(state),
        listener=KillSwitchListener.from_conninfo(
            state, conninfo, poll_interval_s=settings.kill_switch.poll_interval.total_seconds()
        ),
    )


class KillSwitchUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "The kill switch is unavailable.")


class InvalidReasonError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.BAD_REQUEST,
            f"The reason must be 3-{MAX_REASON_LENGTH} characters.",
            problem_type="invalid-request",
            title="Invalid request",
        )


async def kill_switch_api(request: Request) -> KillSwitchApi:
    api: object = getattr(request.app.state, "kill_switch", None)
    if not isinstance(api, KillSwitchApi):
        raise KillSwitchUnavailableError
    return api


KillSwitchDep = Annotated[KillSwitchApi, Depends(kill_switch_api)]
PlatformOperatorDep = Annotated[Principal, Depends(require_platform_operator)]
OperatorDep = Annotated[Principal, Depends(require_role(Role.OPERATOR))]
ReaderDep = Annotated[Principal, Depends(require_role(Role.VIEWER, Role.OPERATOR, Role.AUDITOR))]
"""Reading the switches needs a role (security review L1): a session without one gets 403."""
ChangeBody = Annotated[KillSwitchChange, Body()]


def _to_json(record: KillSwitchRecord, scope: str) -> dict[str, Any]:
    out: dict[str, Any] = {
        "scope": scope,
        "active": record.active,
        "changedBy": record.changed_by,
        "changedAt": record.changed_at.isoformat(),
    }
    if record.reason is not None:
        out["reason"] = record.reason
    return out


def _reason(change: KillSwitchChange) -> str:
    reason = change.reason.strip()
    if len(reason) < 3 or len(reason) > MAX_REASON_LENGTH:
        raise InvalidReasonError
    return reason


def _sorted(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(entries, key=lambda e: (e["scope"] != GLOBAL_SCOPE, str(e["scope"])))


@router.get(
    "/kill-switch",
    summary="Current kill switch states (global and per service)",
    response_model=None,
    responses={
        200: {
            "description": "OK",
            "content": {
                "application/json": {"schema": {"type": "array", "items": KILL_SWITCH_SCHEMA}}
            },
        },
        **problem_responses(
            {401: None, 403: "No role", 503: "The kill switch store is unavailable"}
        ),
    },
)
async def list_kill_switches(
    principal: ReaderDep,
    scope: VisibleServicesDep,
    catalog: CatalogDep,
    api: KillSwitchDep,
) -> JSONResponse:
    del principal  # authentication only; the scope filters the service switches
    keys = {r.id: r.definition.key for r in await catalog.records(scope)}
    entries: list[dict[str, Any]] = []
    for record in await api.service.states():
        if record.scope == GLOBAL_SCOPE:
            entries.append(_to_json(record, GLOBAL_SCOPE))
            continue
        service_id = record.service_id
        key = keys.get(service_id) if service_id is not None else None
        if key is not None:
            entries.append(_to_json(record, f"SERVICE:{key}"))
    return JSONResponse(_sorted(entries))


_ONE: Final[dict[int | str, dict[str, Any]]] = {
    200: {"description": "OK", "content": {"application/json": {"schema": KILL_SWITCH_SCHEMA}}}
}
_INVALID_CHANGE: Final = "Malformed body, or a reason that is too short or too long"
_GLOBAL_ERRORS: Final = problem_responses(
    {
        400: _INVALID_CHANGE,
        401: None,
        403: "Not an OPERATOR of the platform-operator group, or no CSRF token",
        503: "The kill switch store is unavailable",
    }
)
_SERVICE_ERRORS: Final = problem_responses(
    {
        400: _INVALID_CHANGE,
        401: None,
        403: "Not an OPERATOR allowed to configure this service, or no CSRF token",
        404: "No such service (or outside the caller's services)",
        503: "The kill switch store is unavailable",
    }
)


@router.put(
    "/kill-switch/global",
    summary="Activate or release the global kill switch (FR-017, US7-1) - OPERATOR, audited",
    response_model=None,
    responses={**_ONE, **_GLOBAL_ERRORS},
)
async def set_global_kill_switch(
    change: ChangeBody, principal: PlatformOperatorDep, api: KillSwitchDep
) -> JSONResponse:
    record = await api.service.set_global(
        active=change.active,
        reason=_reason(change),
        actor=principal.caller.subject,
        role=Role.OPERATOR,
    )
    return JSONResponse(_to_json(record, GLOBAL_SCOPE))


@router.put(
    "/services/{key}/kill-switch",
    summary="Activate or release a per-service kill switch - OPERATOR, audited",
    response_model=None,
    responses={**_ONE, **_SERVICE_ERRORS},
)
async def set_service_kill_switch(
    key: KeyParam,
    change: ChangeBody,
    principal: OperatorDep,
    security: SecurityDep,
    scope: VisibleServicesDep,
    catalog: CatalogDep,
    api: KillSwitchDep,
) -> JSONResponse:
    service = await catalog.find(key, scope)
    if service is None:
        raise NotVisibleError("service")
    require_visible(scope, service.id, "service")
    require_configurable(principal, security, frozenset(service.definition.owning_groups))
    record = await api.service.set_service(
        service.id,
        active=change.active,
        reason=_reason(change),
        actor=principal.caller.subject,
        role=Role.OPERATOR,
    )
    return JSONResponse(_to_json(record, f"SERVICE:{key}"))
