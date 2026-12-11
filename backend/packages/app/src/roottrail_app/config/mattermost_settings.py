"""`roottrail.mattermost.*`: the Mattermost server the worker delivers RCAs to (R13, FR-020).

The bot token is the `token` key of the `roottrail-mattermost` Secret, mounted at
`/var/run/secrets/roottrail/mattermost/token`; the callback HMAC key (opener buttons, FR-039) is the
`key` of `roottrail-callback-hmac` at `/var/run/secrets/roottrail/callback-hmac/key`, mounted in
`roottrail-api` (verification, T113) and in `roottrail-worker` (signing the opener buttons of the
posts it creates) (research R14a). Neither is ever logged.

`bot-user-id` is configured because the bot cannot call `GET /api/v4/users/me` (the delivery
client's `ChatWriteGuard` allow-list has no such operation). `actions-url` is the button callback
`/api/v1/integrations/mattermost/actions` as Mattermost reaches it; `dialog-callback-urls` is the
`ChatWriteGuard` allow-list of interactive-dialog callback URLs.
"""

from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, SecretBytes

from roottrail_app.config.connector_settings import SECRETS_ROOT

DEFAULT_TOKEN_FILE: Final = SECRETS_ROOT / "mattermost" / "token"
DEFAULT_CALLBACK_HMAC_KEY_FILE: Final = SECRETS_ROOT / "callback-hmac" / "key"


class MattermostSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: str | None = None
    """E.g. `https://mattermost.example`; delivery is off (the worker refuses to start) without
    it."""
    bot_user_id: str | None = None
    actions_url: str | None = None
    dialog_callback_urls: tuple[str, ...] = ()
    token_file: Path = DEFAULT_TOKEN_FILE
    callback_hmac_key_file: Path = DEFAULT_CALLBACK_HMAC_KEY_FILE

    def load_callback_hmac_key(self) -> SecretBytes:
        """The opener-signing key; raises when the file is missing or empty (fail closed)."""
        path = self.callback_hmac_key_file
        if not path.is_file():
            msg = f"callback HMAC key file {path} is missing"
            raise ValueError(msg)
        key = path.read_bytes().strip()
        if not key:
            msg = f"callback HMAC key file {path} is empty"
            raise ValueError(msg)
        return SecretBytes(key)
