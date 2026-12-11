"""Async Mattermost REST v4 client for ``roottrail-worker`` (research R13, plan P15/P18).

Every request is first shown to the injected ``ChatWriteGuard`` (method, path and the exact body
that is then sent); the guard audits it as ``EXTERNAL_CALL`` or refuses it before any request
exists. Errors map to the SPI's closed set: 5xx, 429, timeouts and transport failures are
``Retryable``; 4xx and guard refusals are ``Permanent``. Messages never carry the token, a request
body or a response body (D4).
"""

import asyncio
import json
from collections.abc import Generator, Mapping, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Final, cast

import httpx

from roottrail_delivery.spi import Permanent, Retryable
from roottrail_safety.policy import ChatTarget, ChatWriteGuard

__all__ = [
    "DEFAULT_TOKEN_FILE",
    "MattermostClient",
    "read_bot_token",
]

DEFAULT_TOKEN_FILE: Final = Path("/var/run/secrets/roottrail/mattermost/token")
"""Secret ``roottrail-mattermost``, key ``token`` (research R14a)."""
DEFAULT_TIMEOUT: Final = httpx.Timeout(10.0, connect=5.0)
_MAX_RETRY_AFTER_S: Final = 300.0
_TOO_MANY_REQUESTS: Final = 429
_SERVER_ERROR: Final = 500
_NOT_SUCCESS: Final = 300


def read_bot_token(path: Path = DEFAULT_TOKEN_FILE) -> str:
    """The bot token from its mounted Secret file. The error names only the path."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        msg = f"Mattermost bot token file not readable: {path}"
        raise RuntimeError(msg) from None
    if not token:
        msg = f"Mattermost bot token file is empty: {path}"
        raise RuntimeError(msg)
    return token


class _BearerAuth(httpx.Auth):
    def __init__(self, token: str) -> None:
        self._header = f"Bearer {token}"

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        request.headers["Authorization"] = self._header
        yield request

    def __repr__(self) -> str:
        return "_BearerAuth(<token>)"


class MattermostClient:
    """The worker's delivery client (``FULL`` guard profile)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        guard: ChatWriteGuard,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    ) -> None:
        self._guard = guard
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            auth=_BearerAuth(token),
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            headers={"Accept": "application/json"},
        )

    def __repr__(self) -> str:
        return f"MattermostClient({str(self._http.base_url)!r})"

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- operations (R13 allow-list) ---------------------------------------------------------

    async def create_post(self, target: ChatTarget, body: Mapping[str, Any]) -> Mapping[str, Any]:
        """``POST /api/v4/posts`` (new post, or thread reply with ``root_id``)."""
        return _as_object(await self._send("POST", "/api/v4/posts", target, body))

    async def patch_post(
        self, target: ChatTarget, post_id: str, channel_id: str, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """``PUT /api/v4/posts/{post_id}/patch`` of a post in ``channel_id``."""
        path = f"/api/v4/posts/{post_id}/patch"
        return _as_object(await self._send("PUT", path, target, body, channel_id=channel_id))

    async def create_direct_channel(
        self, target: ChatTarget, members: Sequence[str]
    ) -> Mapping[str, Any]:
        """``POST /api/v4/channels/direct`` between the bot and the resolver."""
        return _as_object(
            await self._send("POST", "/api/v4/channels/direct", target, list(members))
        )

    async def create_ephemeral_post(
        self, target: ChatTarget, body: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """``POST /api/v4/posts/ephemeral``."""
        return _as_object(await self._send("POST", "/api/v4/posts/ephemeral", target, body))

    async def open_dialog(self, target: ChatTarget, body: Mapping[str, Any]) -> None:
        """``POST /api/v4/actions/dialogs/open``."""
        await self._send("POST", "/api/v4/actions/dialogs/open", target, body)

    async def get_user(self, target: ChatTarget, user_id: str) -> Mapping[str, Any]:
        """``GET /api/v4/users/{user_id}`` (audited as ``READ``)."""
        return _as_object(await self._send("GET", f"/api/v4/users/{user_id}", target, None))

    # --- plumbing ----------------------------------------------------------------------------

    async def _send(
        self,
        method: str,
        path: str,
        target: ChatTarget,
        body: Mapping[str, Any] | Sequence[Any] | None,
        *,
        channel_id: str | None = None,
    ) -> object:
        operation = f"{method} {path.split('?', 1)[0]}"
        try:
            await self._guard.authorize(method, path, target, body=body, channel_id=channel_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the guard refused (ReadOnlyViolation) or could not audit
            # A refusal is final: nothing was sent (D7). ``ReadOnlyViolation`` lives in
            # roottrail_connectors.spi, which delivery may not import (r21-6-declared-deps).
            raise Permanent(
                f"mattermost: refused by the write guard ({type(exc).__name__})"
            ) from None
        content = None if body is None else json.dumps(body, separators=(",", ":")).encode()
        headers = {"Content-Type": "application/json"} if content is not None else None
        try:
            response = await self._http.request(method, path, content=content, headers=headers)
        except httpx.TimeoutException:
            raise Retryable(f"mattermost: {operation} timed out") from None
        except httpx.TransportError as exc:
            raise Retryable(
                f"mattermost: {operation} transport error ({type(exc).__name__})"
            ) from None
        return _result(operation, response)


def _result(operation: str, response: httpx.Response) -> object:
    status = response.status_code
    if status == _TOO_MANY_REQUESTS:
        raise Retryable(
            f"mattermost: {operation} rate limited (429)",
            retry_after=_retry_after(response.headers.get("Retry-After")),
        )
    if status >= _SERVER_ERROR:
        raise Retryable(f"mattermost: {operation} failed ({status})")
    if status >= _NOT_SUCCESS:
        # 3xx (redirects are not followed), 403 (bot not in channel), 404 (channel), other 4xx
        raise Permanent(f"mattermost: {operation} failed ({status})")
    if not response.content:
        return {}
    try:
        return cast("object", response.json())
    except ValueError:
        raise Retryable(f"mattermost: {operation} returned malformed JSON") from None


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        seconds = (when - datetime.now(UTC)).total_seconds()
    return min(max(seconds, 0.0), _MAX_RETRY_AFTER_S)


def _as_object(value: object) -> Mapping[str, Any]:
    if isinstance(value, dict):
        return cast("dict[str, Any]", value)
    return {}
