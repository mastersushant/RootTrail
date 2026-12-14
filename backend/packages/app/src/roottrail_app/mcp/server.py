"""The `/mcp` endpoint of `roottrail-api` (T181; contracts/mcp-tools.md, R18, plan P3, P15).

Built with the official MCP Python SDK (`mcp`): a low-level `Server` publishing the seven read-only
tools of `roottrail_investigation.pipeline.tool_definitions`, served over Streamable HTTP in
stateless JSON mode by a `StreamableHTTPSessionManager` mounted in the FastAPI app at `/mcp` (the
internal Ingress only, plan P3).

Every HTTP request first passes `McpEndpoint.__call__`:

- `Authorization: Bearer <access token>` from the org IdP, validated by `roottrail_app.security`
  (`OidcClient.validate_access_token`: JWKS signature, `iss`, `aud` in `roottrail.mcp.audiences`
  or the client id, `exp`, `sub`); missing or invalid → 401. A session cookie is never accepted:
  the `Cookie` header is dropped before the MCP handler runs.
- The OPERATOR role, from the token's group claim (`roottrail.security.roles.operator`) → else 403.

`tools/call` then (contracts/mcp-tools.md "Execution"):

1. takes `investigationId` or `serviceKey` (exactly one) from the arguments and checks per-service
   access (FR-040; unknown or not visible → tool error `ACCESS_DENIED`);
2. validates the remaining arguments against the tool's Pydantic input model (→ tool error
   `INVALID_ARGUMENTS`, nothing enqueued);
3. enqueues a `MCP_TOOL_CALL` worker call (`roottrail_app.workercall.client`, T052a) with the
   validated arguments and awaits it for at most `roottrail.worker-call.mcp-timeout`;
4. returns the stored (redacted, capped) result, or a tool error with the stored error code
   (`POLICY_DENIED`, `BUDGET_EXHAUSTED`, `KILL_SWITCH_ACTIVE`, a `ConnectorError` subclass name) or
   `TIMEOUT` (the call was cancelled).

The API never executes a tool: it holds no `ConnectorRegistry` and imports no connector wiring.
"""

import contextlib
import json
import uuid
from collections.abc import AsyncGenerator, Mapping
from typing import Any, Final, cast

import structlog
from mcp import types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from roottrail_app.config.mcp_settings import McpSettings
from roottrail_app.mcp.errors import (
    ACCESS_DENIED,
    INVALID_ARGUMENTS,
    TIMEOUT,
    UNKNOWN_TOOL,
)
from roottrail_app.security.oidc import OidcClient, OidcError
from roottrail_app.security.role_mapper import RoleMapper, groups_from_claim
from roottrail_app.workercall.client import (
    WorkerCallClient,
    WorkerCallRequest,
    WorkerCallTimeoutError,
)
from roottrail_connectors.spi import TimeRange
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import Caller, Role, WorkerCallKind, WorkerCallStatus
from roottrail_domain.ports import ServiceAccessPolicy
from roottrail_investigation.pipeline.tool_definitions import (
    TOOLS,
    ToolArgumentsInvalid,
    ToolDefinition,
    ToolWindow,
)

__all__ = ["MCP_PATH", "McpEndpoint", "McpRoute", "tool_list"]

_log = structlog.get_logger(__name__)

MCP_PATH: Final = "/mcp"
SERVER_NAME: Final = "roottrail"
CALLER_STATE_KEY: Final = "roottrail_mcp_caller"
INVESTIGATION_ARG: Final = "investigationId"
SERVICE_ARG: Final = "serviceKey"

_SERVICE_BY_KEY: Final = text("SELECT id FROM roottrail.service WHERE key = :key")
_SERVICE_OF_INVESTIGATION: Final = text(
    "SELECT service_id FROM roottrail.investigation WHERE id = :id"
)

_TARGET_PROPERTIES: Final[dict[str, Any]] = {
    INVESTIGATION_ARG: {
        "type": "string",
        "format": "uuid",
        "description": "The investigation to charge this call to (its budget, its trace).",
    },
    SERVICE_ARG: {
        "type": "string",
        "pattern": r"^[a-z0-9-]{2,63}$",
        "description": (
            "The service whose scope applies, with the caller's ad-hoc budget"
            " (20 tool calls per 10 minutes by default). Give this or investigationId."
        ),
    },
}


def tool_input_schema(tool: ToolDefinition) -> dict[str, Any]:
    """The tool's input model schema plus the `investigationId` / `serviceKey` target."""
    schema = tool.input_schema()
    properties = dict(cast("dict[str, Any]", schema.get("properties", {})))
    properties.update(_TARGET_PROPERTIES)
    schema["properties"] = properties
    return schema


def tool_list() -> list[types.Tool]:
    """The published tools: exactly the definitions of contracts/mcp-tools.md (no write tools)."""
    return [
        types.Tool(
            name=tool.name, description=tool.description, input_schema=tool_input_schema(tool)
        )
        for tool in TOOLS.values()
    ]


def _tool_error(code: str, message: str | None = None) -> types.CallToolResult:
    body: dict[str, Any] = {"error": code}
    if message:
        body["message"] = message[:600]
    return types.CallToolResult(
        content=[types.TextContent(text=json.dumps(body))],
        structured_content=body,
        is_error=True,
    )


class _Refused(Exception):  # noqa: N818 - control flow inside the call handler
    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


class McpEndpoint:
    """The authenticated ASGI app behind `/mcp`; `run()` must be active while it serves."""

    def __init__(
        self,
        *,
        engine: AsyncEngine,
        oidc: OidcClient | None,
        role_mapper: RoleMapper,
        access_policy: ServiceAccessPolicy,
        worker_calls: WorkerCallClient,
        settings: McpSettings,
        clock: Clock | None = None,
    ) -> None:
        self._engine = engine
        self._oidc = oidc
        self._roles = role_mapper
        self._access = access_policy
        self._worker_calls = worker_calls
        self._audiences = frozenset(settings.audiences)
        self._telemetry_window = settings.telemetry_window
        self._clock: Clock = clock or SystemClock()
        self._server: Server[Any] = Server(
            SERVER_NAME,
            version="1",
            instructions="Read-only RootTrail investigation tools. There are no write tools.",
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
        )
        self._manager = StreamableHTTPSessionManager(
            app=self._server, json_response=True, stateless=True
        )
        self._running = False

    @contextlib.asynccontextmanager
    async def run(self) -> AsyncGenerator[None]:
        """The session manager's task group (enter once, in the API lifespan)."""
        async with self._manager.run():
            self._running = True
            try:
                yield
            finally:
                self._running = False

    # -- HTTP: authentication and role -------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        caller = await self._authenticate(scope, receive, send)
        if caller is None:
            return
        if not self._running:
            await JSONResponse({"error": "mcp_unavailable"}, status_code=503)(scope, receive, send)
            return
        # A session cookie never authenticates /mcp: drop it before the MCP handler runs.
        headers = [(k, v) for k, v in scope["headers"] if k.lower() != b"cookie"]
        state = dict(cast("Mapping[str, Any]", scope.get("state") or {}))
        state[CALLER_STATE_KEY] = caller
        await self._manager.handle_request(
            {**scope, "headers": headers, "state": state}, receive, send
        )

    async def _authenticate(self, scope: Scope, receive: Receive, send: Send) -> Caller | None:
        authorization = Headers(scope=scope).get("authorization", "")
        scheme, _, token = authorization.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            await _unauthorized("missing_token")(scope, receive, send)
            return None
        if self._oidc is None:
            await JSONResponse({"error": "oidc_not_configured"}, status_code=503)(
                scope, receive, send
            )
            return None
        try:
            claims = await self._oidc.validate_access_token(token, audiences=self._audiences)
        except OidcError:
            await _unauthorized("invalid_token")(scope, receive, send)
            return None
        except Exception as exc:  # noqa: BLE001 - IdP unreachable: fail closed, never 200
            _log.warning("mcp_token_validation_failed", error=type(exc).__name__)
            await JSONResponse({"error": "idp_unavailable"}, status_code=503)(scope, receive, send)
            return None
        groups = groups_from_claim(claims.groups_claim)
        roles = frozenset(self._roles.roles(groups))
        if Role.OPERATOR not in roles:
            await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
            return None
        return Caller(subject=claims.subject, groups=frozenset(groups), roles=roles)

    # -- MCP handlers ------------------------------------------------------------------------

    async def _list_tools(
        self, ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        del ctx, params
        return types.ListToolsResult(tools=tool_list())

    async def _call_tool(
        self, ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        caller = _caller_of(ctx)
        if caller is None:  # never reached through __call__; refuse rather than run unauthenticated
            return _tool_error(ACCESS_DENIED)
        tool = TOOLS.get(params.name)
        if tool is None:
            return _tool_error(UNKNOWN_TOOL, f"no tool named {params.name[:100]!r}")
        try:
            request = await self._prepare(caller, tool, dict(params.arguments or {}))
        except _Refused as refused:
            return _tool_error(refused.code, refused.message)
        try:
            outcome = await self._worker_calls.call(request)
        except WorkerCallTimeoutError:
            return _tool_error(TIMEOUT, "no worker completed the call in time; it was cancelled")
        if outcome.status is WorkerCallStatus.SUCCEEDED and outcome.result is not None:
            result = dict(outcome.result)
            return types.CallToolResult(
                content=[types.TextContent(text=json.dumps(result, separators=(",", ":")))],
                structured_content=result,
            )
        if outcome.status in {WorkerCallStatus.CANCELLED, WorkerCallStatus.TIMED_OUT}:
            return _tool_error(TIMEOUT)
        return _tool_error(outcome.error_code or "INTERNAL_ERROR")

    async def _prepare(
        self, caller: Caller, tool: ToolDefinition, arguments: dict[str, Any]
    ) -> WorkerCallRequest:
        investigation_arg = arguments.pop(INVESTIGATION_ARG, None)
        service_arg = arguments.pop(SERVICE_ARG, None)
        if (investigation_arg is None) == (service_arg is None):
            raise _Refused(
                INVALID_ARGUMENTS, f"give exactly one of {INVESTIGATION_ARG}, {SERVICE_ARG}"
            )
        investigation_id: uuid.UUID | None = None
        if investigation_arg is not None:
            try:
                investigation_id = uuid.UUID(str(investigation_arg))
            except ValueError:
                raise _Refused(INVALID_ARGUMENTS, f"{INVESTIGATION_ARG}: not a UUID") from None
            service_id = await self._service_of_investigation(investigation_id)
        else:
            if not isinstance(service_arg, str):
                raise _Refused(INVALID_ARGUMENTS, f"{SERVICE_ARG}: not a string")
            service_id = await self._service_by_key(service_arg)
        if service_id is None:
            raise _Refused(ACCESS_DENIED)
        visible = await self._access.visible_services(caller)
        if not visible.contains(service_id):
            raise _Refused(ACCESS_DENIED)
        try:
            args = tool.parse_args(arguments)
            now = self._clock.now()
            # Rebuilding the SPI query catches what the model alone cannot (an inverted range).
            tool.to_query(
                args,
                ToolWindow(
                    now=now, telemetry=TimeRange(start=now - self._telemetry_window, end=now)
                ),
            )
        except ToolArgumentsInvalid as exc:
            raise _Refused(INVALID_ARGUMENTS, exc.errors) from None
        return WorkerCallRequest(
            kind=WorkerCallKind.MCP_TOOL_CALL,
            requested_by=caller.subject,
            requested_groups=caller.groups,
            service_id=service_id,
            investigation_id=investigation_id,
            tool=tool.name,
            request=args.model_dump(mode="json", by_alias=True),
        )

    async def _service_by_key(self, key: str) -> uuid.UUID | None:
        async with self._engine.connect() as conn:
            return (await conn.execute(_SERVICE_BY_KEY, {"key": key})).scalar_one_or_none()

    async def _service_of_investigation(self, investigation_id: uuid.UUID) -> uuid.UUID | None:
        async with self._engine.connect() as conn:
            return (
                await conn.execute(_SERVICE_OF_INVESTIGATION, {"id": investigation_id})
            ).scalar_one_or_none()


def _caller_of(ctx: ServerRequestContext[Any]) -> Caller | None:
    request: object = ctx.request
    if not isinstance(request, Request):
        return None
    scope = cast("Mapping[str, object]", request.scope)
    state = scope.get("state")
    caller = cast("Mapping[str, object]", state).get(CALLER_STATE_KEY) if state else None
    return caller if isinstance(caller, Caller) else None


def _unauthorized(error: str) -> JSONResponse:
    return JSONResponse(
        {"error": error},
        status_code=401,
        headers={"WWW-Authenticate": f'Bearer error="{error}"'},
    )


class McpRoute:
    """The ASGI endpoint mounted at `/mcp`: dispatches to `app.state.mcp` (built at start-up)."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        app: object = scope.get("app")
        state: object = getattr(app, "state", None)
        endpoint: object = getattr(state, "mcp", None)
        if not isinstance(endpoint, McpEndpoint):
            await JSONResponse({"error": "mcp_not_configured"}, status_code=404)(
                scope, receive, send
            )
            return
        await endpoint(scope, receive, send)
