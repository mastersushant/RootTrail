"""``MattermostCallbackClient``: the only Mattermost client of ``roottrail-api`` (plan P18, R13).

The API answers a button callback itself, without the worker: it looks up the clicking user
(``GET /api/v4/users/{id}``), opens the grade dialog (``POST /api/v4/actions/dialogs/open``) and
sends the ephemeral **Confirm** (``POST /api/v4/posts/ephemeral``). The client is the worker's
``MattermostClient`` bound to a ``ChatWriteGuard`` in the ``CALLBACK_ONLY`` profile, whose
allow-list is exactly those three method + path pairs: any other request (for example
``create_post``) is refused before it is sent, audited as ``EXTERNAL_CALL_BLOCKED`` and surfaces
as ``Permanent`` (D7). Built by ``roottrail_app.wiring``.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from roottrail_delivery.mattermost.mattermost_client import DEFAULT_TIMEOUT, MattermostClient
from roottrail_delivery.spi import Permanent
from roottrail_safety.policy import ChatTarget, ChatWriteGuard, ChatWriteProfile

__all__ = ["MattermostCallbackClient", "MattermostUser"]


@dataclass(frozen=True, slots=True)
class MattermostUser:
    """The fields of ``GET /api/v4/users/{id}`` used for the SSO mapping."""

    id: str
    username: str
    email: str | None = None
    auth_service: str | None = None
    """``openid``, ``gitlab``, ``saml``, ``ldap`` or empty for a local account."""
    auth_data: str | None = None
    """The identity provider's id of the user (the SSO subject for OpenID Connect logins)."""


class MattermostCallbackClient(MattermostClient):
    """The API's client; refuses to be built with any guard profile but ``CALLBACK_ONLY``."""

    def __init__(
        self,
        base_url: str,
        token: str,
        guard: ChatWriteGuard,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: httpx.Timeout = DEFAULT_TIMEOUT,
    ) -> None:
        if guard.profile is not ChatWriteProfile.CALLBACK_ONLY:
            msg = "MattermostCallbackClient needs a ChatWriteGuard in the CALLBACK_ONLY profile"
            raise ValueError(msg)
        super().__init__(base_url, token, guard, transport=transport, timeout=timeout)

    def __repr__(self) -> str:
        return "MattermostCallbackClient(" + super().__repr__().partition("(")[2]

    async def lookup_user(self, target: ChatTarget, user_id: str) -> MattermostUser:
        """The clicking user; ``Permanent`` if the answer is not that user."""
        raw = await self.get_user(target, user_id)
        user = _user(raw)
        if user is None or user.id != user_id:
            raise Permanent("mattermost: GET /api/v4/users/{id} returned no matching user")
        return user


def _user(raw: Mapping[str, Any]) -> MattermostUser | None:
    user_id = raw.get("id")
    username = raw.get("username")
    if not isinstance(user_id, str) or not isinstance(username, str) or not username:
        return None
    return MattermostUser(
        id=user_id,
        username=username,
        email=_optional(raw.get("email")),
        auth_service=_optional(raw.get("auth_service")),
        auth_data=_optional(raw.get("auth_data")),
    )


def _optional(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
