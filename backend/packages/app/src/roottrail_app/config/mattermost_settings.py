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

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretBytes

from roottrail_app.config.connector_settings import SECRETS_ROOT

DEFAULT_TOKEN_FILE: Final = SECRETS_ROOT / "mattermost" / "token"
DEFAULT_CALLBACK_HMAC_KEY_FILE: Final = SECRETS_ROOT / "callback-hmac" / "key"
DEFAULT_CALLBACK_HMAC_PREVIOUS_KEY_FILE: Final = SECRETS_ROOT / "callback-hmac" / "previous-key"


class MattermostIdentitySettings(BaseModel):
    """`roottrail.mattermost.identity.*`: how a clicking Mattermost user is matched to the SSO
    subject of a recent RootTrail web session (decision 2026-12-11, security review M3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    auth_service: str = Field(default="openid", min_length=1)
    """`auth-service`: the user's `auth_data` is matched only when Mattermost signed them in
    through this service (`openid`, `gitlab`, `saml`, ...), i.e. the same IdP as RootTrail."""
    allow_username_email_fallback: bool = False
    """`allow-username-email-fallback`: also match the Mattermost username and email against the
    session subject. Only for the local profile (its Mattermost has no SSO); never in pilot."""


class CallbackRateLimitSettings(BaseModel):
    """`roottrail.mattermost.callback-rate-limit.*`: token bucket per caller address in front of
    the button callback (security review H1b); over it, 429 without an audit event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    requests_per_second: float = Field(default=5.0, gt=0, le=1000)
    burst: int = Field(default=20, ge=1, le=10_000)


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
    # --- Callback hardening (security review H1, M3, L9) ---------------------------------------
    identity: MattermostIdentitySettings = MattermostIdentitySettings()
    callback_rate_limit: CallbackRateLimitSettings = CallbackRateLimitSettings()
    callback_hmac_previous_key_not_after: AwareDatetime | None = None
    """`callback-hmac-previous-key-not-after`: after this instant contexts signed with the
    previous key no longer verify (remove the key within 30 days of a rotation, research R13)."""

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

    # --- Callback key rotation (T113, FR-039) ---------------------------------------------------
    callback_hmac_previous_key_file: Path = DEFAULT_CALLBACK_HMAC_PREVIOUS_KEY_FILE
    """Key `previous-key` of `roottrail-callback-hmac`, present only during a rotation: contexts
    signed with it still verify in `roottrail-api`; new contexts are signed with `key`."""

    def load_callback_hmac_previous_key(self) -> SecretBytes | None:
        """The key being rotated out, or `None` when its file is absent (no rotation)."""
        path = self.callback_hmac_previous_key_file
        if not path.is_file():
            return None
        key = path.read_bytes().strip()
        return SecretBytes(key) if key else None
