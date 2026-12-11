"""Mattermost implementation of the Chat Delivery SPI (worker only; R13, plan P15/P18).

Only the composition root (``roottrail_app.wiring``, ``api_main``, ``worker_main``) imports this
sub-package (import-linter ``r21-5-mattermost``)."""

from roottrail_delivery.mattermost.mattermost_chat_delivery import PLATFORM, MattermostChatDelivery
from roottrail_delivery.mattermost.mattermost_client import (
    DEFAULT_TOKEN_FILE,
    MattermostClient,
    read_bot_token,
)
from roottrail_delivery.mattermost.message_layout import (
    ACTION_LABELS,
    SHADOW_TAG,
    UNVERIFIED_LABEL,
    render_attachments,
    render_markdown,
)
from roottrail_delivery.mattermost.opener_context import (
    OPENER_DOMAIN,
    OPENER_TTL,
    HmacOpenerSigner,
    OpenerSigner,
    opener_expiry,
    opener_signature_input,
)

__all__ = [
    "ACTION_LABELS",
    "DEFAULT_TOKEN_FILE",
    "OPENER_DOMAIN",
    "OPENER_TTL",
    "PLATFORM",
    "SHADOW_TAG",
    "UNVERIFIED_LABEL",
    "HmacOpenerSigner",
    "MattermostChatDelivery",
    "MattermostClient",
    "OpenerSigner",
    "opener_expiry",
    "opener_signature_input",
    "read_bot_token",
    "render_attachments",
    "render_markdown",
]
