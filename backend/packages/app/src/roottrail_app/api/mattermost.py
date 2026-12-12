"""`POST /api/v1/integrations/mattermost/actions`: Mattermost button callbacks (FR-039, T114), and
`POST /api/v1/integrations/mattermost/dialogs`: grade dialog submissions (FR-028, FR-043, T140).

Authentication is the HMAC-signed context in the body (Mattermost cannot set headers; the
`mattermostContext` scheme of the contract only documents that). The flow lives in
`roottrail_delivery.mattermost.callback_handler`, built by `roottrail_app.wiring.callback_wiring`
and stored on `app.state.mattermost_actions`; this router only reads the body and maps the
handler's answer to HTTP. Routers may not import `roottrail_delivery.mattermost` (import-linter
`r21-5-mattermost`), so the handler is seen through the `MattermostActions` protocol.

- 200: the Mattermost integration response (`ephemeral_text`, `update`).
- 401: signature invalid or expired, or the acting user differs from the bound user.
- 409: the nonce was already used (replay).
- 429: too many requests from this caller address (`CallbackGate`, security review H1b); not
  audited, counted in `roottrail.mattermost.callback_rate_limited`.
- 503: callbacks are not configured on this API.

A dialog submission is authenticated by its signed, user-bound, single-use `state` (same 401/409
rules and audit). Its 200 body follows the Mattermost dialog protocol: empty on success (the
dialog closes), `{"errors": {field: message}}` for field errors or `{"error": message}` for a
general error (the dialog stays open; nothing was recorded). The handler is
`roottrail_delivery.mattermost.grade_dialog_handler.GradeDialogHandler` on
`app.state.mattermost_dialogs` (only when grading is wired).

The endpoint is unauthenticated until the body's signature is checked, so `CallbackGate` (on
`app.state.mattermost_callback_gate`) rate-limits each caller address before the body is read, and
hands the handler the caller's network (/24 or /64), which keys the de-duplication of
`CALLBACK_REJECTED` audit events. The caller address is found like the intake's
(`roottrail.intake.trusted-proxy-hops` and `trusted-proxy-cidrs`).
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Annotated, Any, Final, Protocol, cast, runtime_checkable

from fastapi import APIRouter, Request, Response, Security
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from opentelemetry import metrics
from opentelemetry.metrics import Counter

from roottrail_app.problem_details import ProblemError
from roottrail_app.security.webhook_guard import (
    UNKNOWN_ADDRESS,
    IpNetwork,
    caller_address,
    caller_network,
    parse_networks,
)
from roottrail_safety.policy import KeyedRateLimiter

__all__ = ["CallbackGate", "MattermostActions", "MattermostDialogs", "router"]

router = APIRouter(prefix="/api/v1/integrations/mattermost", tags=["integrations"])

MAX_BODY_BYTES: Final = 64 * 1024
"""A button callback is small; a larger body is treated as malformed (invalid context)."""

mattermost_context = APIKeyHeader(
    name="X-RootTrail-Unused",
    scheme_name="mattermostContext",
    description="Verified from the HMAC signature carried in the callback body's `context`"
    " (Mattermost cannot set headers).",
    auto_error=False,
)
ContextParam = Annotated[str | None, Security(mattermost_context)]

_CONTEXT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "required": ["investigationId", "action", "exp", "sig"],
    "properties": {
        "investigationId": {"type": "string", "format": "uuid"},
        "action": {
            "type": "string",
            "enum": [
                "ACKNOWLEDGE",
                "GRADE_CORRECT",
                "GRADE_PARTIAL",
                "GRADE_WRONG",
                "USEFUL",
                "NOT_USEFUL",
            ],
        },
        "mattermostUserId": {"type": "string"},
        "nonce": {"type": "string"},
        "exp": {"type": "integer"},
        "sig": {"type": "string"},
    },
}
_REQUEST_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "user_id": {"type": "string"},
        "user_name": {"type": "string"},
        "channel_id": {"type": "string"},
        "post_id": {"type": "string"},
        "trigger_id": {"type": "string"},
        "context": _CONTEXT_SCHEMA,
    },
}
_DIALOG_REQUEST_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "type": {"type": "string"},
        "callback_id": {"type": "string"},
        "state": {"type": "string"},
        "user_id": {"type": "string"},
        "channel_id": {"type": "string"},
        "submission": {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["CORRECT", "PARTIALLY_CORRECT", "WRONG"]},
                "actual_root_cause": {"type": "string"},
                "actual_category": {"type": "string"},
                "usefulness": {"type": "string", "enum": ["USEFUL", "NOT_USEFUL"]},
                "postmortem_url": {"type": "string", "maxLength": 2048},
                "postmortem_text": {"type": "string", "maxLength": 3000},
            },
        },
        "cancelled": {"type": "boolean"},
    },
}
_DIALOG_RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "error": {"type": "string"},
        "errors": {"type": "object", "additionalProperties": {"type": "string"}},
    },
}
_RESPONSE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {"ephemeral_text": {"type": "string"}, "update": {"type": "object"}},
}


@runtime_checkable
class CallbackAnswer(Protocol):
    @property
    def status_code(self) -> int: ...

    @property
    def body(self) -> Mapping[str, Any] | None: ...


@runtime_checkable
class MattermostActions(Protocol):
    """`roottrail_delivery.mattermost.callback_handler.MattermostActionHandler`."""

    async def handle_action(
        self, payload: Mapping[str, Any], caller_network: str | None = None
    ) -> CallbackAnswer: ...


@runtime_checkable
class MattermostDialogs(Protocol):
    """`roottrail_delivery.mattermost.grade_dialog_handler.GradeDialogHandler`."""

    async def handle_submission(
        self, payload: Mapping[str, Any], caller_network: str | None = None
    ) -> CallbackAnswer: ...


class CallbacksUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Mattermost callbacks are not configured.")


class CallbackRateLimitedError(ProblemError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(
            HTTPStatus.TOO_MANY_REQUESTS,
            "Too many callback requests from this address; retry later.",
            problem_type="rate-limited",
            headers={"Retry-After": str(retry_after)},
        )


def _rate_limited_counter() -> Counter:
    return metrics.get_meter("roottrail_app").create_counter(
        "roottrail.mattermost.callback_rate_limited",
        unit="{request}",
        description="Mattermost callback requests refused by the per-address rate limit (429)",
    )


@dataclass(slots=True)
class CallbackGate:
    """Per-address token bucket in front of the callback handler (security review H1b)."""

    limiter: KeyedRateLimiter
    trusted_proxy_hops: int = 0
    trusted_proxies: tuple[IpNetwork, ...] = ()
    limited: Counter = field(default_factory=_rate_limited_counter)

    @classmethod
    def create(
        cls,
        *,
        requests_per_second: float,
        burst: int,
        trusted_proxy_hops: int,
        trusted_proxy_cidrs: Iterable[str],
    ) -> "CallbackGate":
        return cls(
            KeyedRateLimiter(rate_per_second=requests_per_second, burst=burst),
            trusted_proxy_hops,
            parse_networks(trusted_proxy_cidrs),
        )

    def admit(self, request: Request) -> str:
        """The caller's network; raises `CallbackRateLimitedError` (429) over the limit."""
        address = caller_address(request, self.trusted_proxy_hops, self.trusted_proxies)
        key = str(address) if address is not None else UNKNOWN_ADDRESS
        retry_after = self.limiter.try_acquire(key)
        if retry_after is not None:
            self.limited.add(1)
            raise CallbackRateLimitedError(retry_after)
        return caller_network(key)


@router.post(
    "/actions",
    summary="Mattermost interactive message button callback (FR-028, research R13)",
    response_model=None,
    responses={
        200: {
            "description": "Mattermost integration response (ephemeral text and/or post update)",
            "content": {"application/json": {"schema": _RESPONSE_SCHEMA}},
        },
        401: {
            "description": "Signature invalid or expired, or acting user differs from the bound"
            " user (audited as CALLBACK_REJECTED, FR-039)"
        },
        409: {"description": "Nonce already used (replay; audited as CALLBACK_REJECTED, FR-039)"},
        429: {
            "description": "Too many requests from this caller address; Retry-After set"
            " (not audited)"
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _REQUEST_SCHEMA}},
        }
    },
)
async def mattermost_action(request: Request, _context: ContextParam = None) -> Response:
    handler: object = getattr(request.app.state, "mattermost_actions", None)
    if not isinstance(handler, MattermostActions):
        raise CallbacksUnavailableError
    gate: object = getattr(request.app.state, "mattermost_callback_gate", None)
    network = gate.admit(request) if isinstance(gate, CallbackGate) else None
    answer = await handler.handle_action(await _payload(request), network)
    if answer.body is None:
        return Response(status_code=answer.status_code)
    return JSONResponse(dict(answer.body), status_code=answer.status_code)


@router.post(
    "/dialogs",
    summary="Mattermost interactive dialog submission (grade + actual cause + usefulness)",
    response_model=None,
    responses={
        200: {
            "description": 'Empty body on success, or `{"errors": {field: message}}` /'
            ' `{"error": message}` (Mattermost dialog protocol; nothing recorded)',
            "content": {"application/json": {"schema": _DIALOG_RESPONSE_SCHEMA}},
        },
        401: {
            "description": "State signature invalid or expired, or submitting user differs from"
            " the bound user (audited as CALLBACK_REJECTED, FR-039)"
        },
        409: {"description": "Nonce already used (replay; audited as CALLBACK_REJECTED, FR-039)"},
        429: {
            "description": "Too many requests from this caller address; Retry-After set"
            " (not audited)"
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _DIALOG_REQUEST_SCHEMA}},
        }
    },
)
async def mattermost_dialog(request: Request, _context: ContextParam = None) -> Response:
    handler: object = getattr(request.app.state, "mattermost_dialogs", None)
    if not isinstance(handler, MattermostDialogs):
        raise CallbacksUnavailableError
    gate: object = getattr(request.app.state, "mattermost_callback_gate", None)
    network = gate.admit(request) if isinstance(gate, CallbackGate) else None
    answer = await handler.handle_submission(await _payload(request), network)
    if answer.body is None:
        return Response(status_code=answer.status_code)
    return JSONResponse(dict(answer.body), status_code=answer.status_code)


async def _payload(request: Request) -> Mapping[str, Any]:
    """The JSON object Mattermost posted; anything else is an empty payload (whose missing
    context the handler rejects as `SIGNATURE_INVALID`)."""
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > MAX_BODY_BYTES:
            return {}
    try:
        value: object = json.loads(bytes(raw))
    except ValueError:
        return {}
    if not isinstance(value, dict):
        return {}
    return cast("dict[str, Any]", value)
