"""``MattermostChatDelivery``: the Chat Delivery SPI v1 over Mattermost REST v4 (R13, FR-020).

Constructed and called only in ``roottrail-worker`` (plan P15/P18); the API uses only the
``CALLBACK_ONLY`` ``MattermostCallbackClient`` (T114). The channels a call may reach come from the
service's configuration (``ServiceCatalog``) and are enforced by the ``ChatWriteGuard`` inside
``MattermostClient``.
"""

import asyncio
import uuid
from collections.abc import Mapping
from typing import Any, Final, override

from roottrail_delivery.mattermost.mattermost_client import MattermostClient
from roottrail_delivery.mattermost.message_layout import (
    render_attachments,
    render_markdown,
    safe_markdown,
)
from roottrail_delivery.mattermost.opener_context import OpenerSigner, opener_expiry
from roottrail_delivery.spi import (
    ChannelRef,
    DeliveryReceipt,
    Permanent,
    RcaMessage,
    Retryable,
    UserRef,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.ports import ServiceCatalog
from roottrail_safety.policy import ChatTarget

__all__ = ["PLATFORM", "MattermostChatDelivery"]

PLATFORM: Final = "mattermost"


class MattermostChatDelivery:
    def __init__(
        self,
        client: MattermostClient,
        catalog: ServiceCatalog,
        *,
        bot_user_id: str,
        actions_url: str,
        signer: OpenerSigner,
        clock: Clock | None = None,
    ) -> None:
        """``actions_url``: the button callback ``/api/v1/integrations/mattermost/actions`` as
        Mattermost reaches it; ``bot_user_id``: the bot account's user id (direct messages)."""
        self._client = client
        self._catalog = catalog
        self._bot_user_id = bot_user_id
        self._actions_url = actions_url
        self._signer = signer
        self._clock: Clock = clock if clock is not None else SystemClock()

    @property
    def platform(self) -> str:
        return PLATFORM

    @override
    def __repr__(self) -> str:
        return f"MattermostChatDelivery({self._client!r})"

    async def post(self, channel: ChannelRef, message: RcaMessage) -> DeliveryReceipt:
        target = await self._target(channel.service_id, channel.investigation_id)
        body = {"channel_id": channel.id, **self._content(message)}
        created = await self._client.create_post(target, body)
        return DeliveryReceipt(platform=PLATFORM, channel=channel, post_id=_post_id(created))

    async def update(self, original: DeliveryReceipt, message: RcaMessage) -> DeliveryReceipt:
        self._require_own(original)
        channel = original.channel
        target = await self._target(channel.service_id, channel.investigation_id)
        await self._client.patch_post(target, original.post_id, channel.id, self._content(message))
        return original

    async def reply(self, root: DeliveryReceipt, markdown: str) -> DeliveryReceipt:
        self._require_own(root)
        channel = root.channel
        target = await self._target(channel.service_id, channel.investigation_id)
        thread = root.root_id or root.post_id
        body = {"channel_id": channel.id, "root_id": thread, "message": safe_markdown(markdown)}
        created = await self._client.create_post(target, body)
        return DeliveryReceipt(
            platform=PLATFORM, channel=channel, post_id=_post_id(created), root_id=thread
        )

    async def send_direct(self, user: UserRef, markdown: str) -> None:
        target = await self._target(user.service_id, user.investigation_id, resolver=user.id)
        direct = await self._client.create_direct_channel(target, [self._bot_user_id, user.id])
        dm_channel = direct.get("id")
        if not isinstance(dm_channel, str) or not dm_channel:
            raise Retryable("mattermost: direct channel response without an id")
        target = await self._target(
            user.service_id, user.investigation_id, resolver=user.id, dm_channel=dm_channel
        )
        await self._client.create_post(
            target, {"channel_id": dm_channel, "message": safe_markdown(markdown)}
        )

    # --- helpers -----------------------------------------------------------------------------

    def _content(self, message: RcaMessage) -> dict[str, Any]:
        attachments = render_attachments(
            message,
            actions_url=self._actions_url,
            signer=self._signer,
            exp=opener_expiry(self._clock.now()),
        )
        content: dict[str, Any] = {"message": render_markdown(message)}
        content["props"] = {"attachments": attachments}
        return content

    @staticmethod
    def _require_own(receipt: DeliveryReceipt) -> None:
        if receipt.platform != PLATFORM:
            raise Permanent(f"mattermost: receipt of another platform ({receipt.platform[:40]})")

    async def _target(
        self,
        service_id: uuid.UUID,
        investigation_id: uuid.UUID | None,
        *,
        resolver: str | None = None,
        dm_channel: str | None = None,
    ) -> ChatTarget:
        try:
            service = await self._catalog.get(service_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - catalog (database) unavailable: try again later
            raise Retryable("mattermost: service configuration unavailable") from None
        if service is None:
            raise Permanent("mattermost: service not found")
        return ChatTarget(
            service_id=service.id,
            shadow_channel=service.shadow_channel_ref,
            incident_channel=service.incident_channel_ref,
            bot_user_id=self._bot_user_id,
            investigation_id=investigation_id,
            resolver_user_id=resolver,
            resolver_dm_channel=dm_channel,
        )


def _post_id(created: Mapping[str, Any]) -> str:
    post_id = created.get("id")
    if not isinstance(post_id, str) or not post_id:
        raise Retryable("mattermost: post response without an id")
    return post_id
