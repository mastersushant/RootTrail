"""`roottrail.security.*`: OIDC BFF client, role mapping and session lifetimes (research R14)."""

from datetime import timedelta
from pathlib import Path
from typing import Final, Literal, get_args

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)

DEFAULT_CLIENT_SECRET_FILE: Final = Path("/var/run/secrets/roottrail/oidc/client-secret")


class OidcSettings(BaseModel):
    """`roottrail.security.oidc.*`: the organisation IdP (Authorization Code + PKCE).

    The client secret is read from the OIDC client Secret mounted into `roottrail-api` only
    (`client_secret_file`, default `/var/run/secrets/roottrail/oidc/client-secret`); a
    `client_secret` value given directly (local development) takes precedence. It is never logged.
    `redirect_uri` is the registered redirect URI, `https://<host>/auth/callback`.
    """

    model_config = ConfigDict(frozen=True)

    issuer: AnyHttpUrl | None = None
    client_id: str | None = None
    client_secret: SecretStr | None = None
    client_secret_file: Path | None = DEFAULT_CLIENT_SECRET_FILE
    redirect_uri: AnyHttpUrl | None = None
    post_logout_redirect_uri: AnyHttpUrl | None = None
    scopes: tuple[str, ...] = ("openid", "profile", "email")
    groups_claim: str = "groups"
    allowed_algorithms: tuple[str, ...] = ("RS256", "PS256", "ES256")
    clock_skew: timedelta = Field(default=timedelta(seconds=60), ge=timedelta(0))
    http_timeout: timedelta = Field(default=timedelta(seconds=10), gt=timedelta(0))
    metadata_ttl: timedelta = Field(default=timedelta(hours=1), gt=timedelta(0))
    jwks_max_age: timedelta = Field(
        default=timedelta(hours=1), ge=timedelta(minutes=5), le=timedelta(hours=24)
    )
    """`roottrail.security.oidc.jwks-max-age`: the cached JWKS is refetched on the first
    validation after this age, so a key the IdP revoked without a new `kid` stops being trusted
    (security review L-R7b)."""

    @property
    def configured(self) -> bool:
        """Issuer, client id and redirect URI are set (the secret is resolved at start-up)."""
        return (
            self.issuer is not None and self.client_id is not None and self.redirect_uri is not None
        )

    def resolve_client_secret(self) -> SecretStr | None:
        """The client secret: the direct value, else the content of `client_secret_file`."""
        if self.client_secret is not None:
            return self.client_secret
        if self.client_secret_file is None or not self.client_secret_file.is_file():
            return None
        value = self.client_secret_file.read_text(encoding="utf-8").strip()
        return SecretStr(value) if value else None

    @model_validator(mode="after")
    def _openid_scope(self) -> "OidcSettings":
        if "openid" not in self.scopes:
            msg = "roottrail.security.oidc.scopes must include 'openid'"
            raise ValueError(msg)
        return self


RESTRICTED_SERVICE_FIELDS: Final = frozenset(
    {
        "budget",
        "dataSources",
        "incidentChannel",
        "maxInvestigationsPerHour",
        "owningGroups",
        "routingRules",
        "shadowChannel",
    }
)
"""The restricted service fields (`roottrail_investigation.catalog.RESTRICTED_FIELDS`)."""

OwnerChangeableServiceField = Literal["incidentChannel", "shadowChannel"]
"""The restricted fields an owner may be allowed to change (decided 2026-12-11: channels only;
routing rules, data sources and owning groups stay with the platform-operator group, and so do
the budget and the hourly investigation cap, decided 2026-12-12)."""

DEFAULT_OWNER_CHANGEABLE_SERVICE_FIELDS: Final[tuple[OwnerChangeableServiceField, ...]] = (
    "shadowChannel",
    "incidentChannel",
)


class RoleGroupSettings(BaseModel):
    """`roottrail.security.roles.*`: SSO groups (from the OIDC group claim) granting each role."""

    model_config = ConfigDict(frozen=True)

    viewer: tuple[str, ...] = ()
    operator: tuple[str, ...] = ()
    auditor: tuple[str, ...] = ()


class SecuritySettings(BaseModel):
    """`roottrail.security.*`."""

    model_config = ConfigDict(frozen=True)

    oidc: OidcSettings = OidcSettings()
    roles: RoleGroupSettings = RoleGroupSettings()
    platform_operator_group: str | None = None
    """`roottrail.security.platform-operator-group`: global actions need OPERATOR + this group."""

    # --- T108: restricted service fields (security review H1, research R14) -------------------
    owner_changeable_service_fields: tuple[str, ...] = DEFAULT_OWNER_CHANGEABLE_SERVICE_FIELDS
    """`roottrail.security.owner-changeable-service-fields`: restricted service fields an
    owning-group OPERATOR may change on their own services. Only `shadowChannel` and
    `incidentChannel` are allowed (decided 2026-12-11, research R14; the budget and the hourly
    cap stay with the platform-operator group, decided 2026-12-12); both by default. An empty
    list keeps every restricted field with the platform-operator group."""

    owner_allowed_channel_ids: tuple[str, ...] = ()
    """`roottrail.security.owner-allowed-channel-ids` (security review L8): the Mattermost channel
    ids (of the configured team) an owning-group OPERATOR may set as `shadowChannel` or
    `incidentChannel`. A channel outside it stays a platform-operator change; empty: owners
    cannot change channels. (`roottrail-api` has no Mattermost channel lookup: its
    `CALLBACK_ONLY` guard allows only user lookups, ephemeral posts and dialogs.)"""

    session_idle_timeout: timedelta = Field(default=timedelta(minutes=30), gt=timedelta(0))
    session_absolute_timeout: timedelta = Field(default=timedelta(hours=8), gt=timedelta(0))
    login_timeout: timedelta = Field(default=timedelta(minutes=10), gt=timedelta(0))
    """How long a started login (state, nonce, PKCE verifier) may wait for the IdP callback."""

    @field_validator("owner_changeable_service_fields")
    @classmethod
    def _channels_only(cls, fields: tuple[str, ...]) -> tuple[str, ...]:
        allowed = set(get_args(OwnerChangeableServiceField))
        refused = sorted(f for f in fields if f not in allowed)
        if refused:
            kind = (
                "stay with the platform-operator group"
                if set(refused) <= RESTRICTED_SERVICE_FIELDS
                else "are not service fields"
            )
            msg = (
                "roottrail.security.owner-changeable-service-fields allows only shadowChannel and "
                f"incidentChannel; {', '.join(refused)} {kind} "
                "(decisions 2026-12-11 and 2026-12-12, research R14)"
            )
            raise ValueError(msg)
        return fields

    @model_validator(mode="after")
    def _idle_within_absolute(self) -> "SecuritySettings":
        if self.session_idle_timeout > self.session_absolute_timeout:
            msg = "session-idle-timeout must not exceed session-absolute-timeout"
            raise ValueError(msg)
        return self
