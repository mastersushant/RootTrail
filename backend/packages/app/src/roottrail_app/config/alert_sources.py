"""`roottrail.alert-sources.<name>`: the alert sources allowed to call the intake webhooks (FR-001).

Each source has a type (`ALERTMANAGER` or `GRAFANA`, which selects the intake endpoint it may use)
and a bearer token. The token is a file of the `roottrail-webhook-tokens` Secret mounted into
`roottrail-api` at `/var/run/secrets/roottrail/webhook-tokens/<name>` (research R14a); `token-file`
overrides the path. A `token` value given directly is for the `local` and `test` profiles only.
The caller names its source with `?source=<name>`.

Environment form (one JSON value, so names keep their dashes):

    ROOTTRAIL__ALERT_SOURCES='{"local-alertmanager": {"type": "ALERTMANAGER"}}'

Names are normalised to lower case with `-` for `_`, so the nested form
`ROOTTRAIL__ALERT_SOURCES__LOCAL_ALERTMANAGER__TYPE=ALERTMANAGER` names the same source.
The allow-list (`allowed-cidrs`) and rate limit (`rate-limit`) follow with US7 (T118); until then
they are rejected as unknown keys rather than silently ignored.

Interim flood guard (security review M3, until T111/T118):

- `max_new_investigations_per_hour`: investigations the source's alerts may open per rolling hour;
  further new alerts are recorded as `RATE_LIMITED` (no investigation) and audited
  (`ALERT_SOURCE_RATE_LIMITED`). Default 30, or 100 in the `local` and `test` profiles.
- `services`: service keys the source's alerts may be routed to; empty (the default, and the local
  setting) means every onboarded service. **Pilot deployments should set it** for every source, so
  a leaked webhook token can only start investigations of the services that source serves.
"""

import re
from pathlib import Path
from typing import Annotated, Final

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, SecretStr

from roottrail_app.config.connector_settings import SECRETS_ROOT
from roottrail_domain.model import SERVICE_KEY_PATTERN, AlertSourceType

WEBHOOK_TOKENS_DIR: Final = SECRETS_ROOT / "webhook-tokens"
DEFAULT_MAX_NEW_INVESTIGATIONS_PER_HOUR: Final = 30
LOCAL_MAX_NEW_INVESTIGATIONS_PER_HOUR: Final = 100
"""Default in the `local` and `test` profiles (demos and load tests fire many alerts)."""
SOURCE_NAME_PATTERN: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def normalise_source_name(name: str) -> str:
    """`Local_AlertManager` → `local-alertmanager` (env var keys cannot carry dashes)."""
    return name.strip().lower().replace("_", "-")


def _upper(value: object) -> object:
    return value.upper() if isinstance(value, str) else value


class AlertSourceSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Annotated[AlertSourceType, BeforeValidator(_upper)]
    token: SecretStr | None = None
    """Inline token (local/test profiles only); the token file is used otherwise."""
    token_file: Path | None = None
    """Defaults to `/var/run/secrets/roottrail/webhook-tokens/<name>`."""
    max_new_investigations_per_hour: Annotated[int, Field(ge=1, le=10_000)] | None = None
    """Flood guard; `None` = 30 (pilot) or 100 (local, test), see `investigation_cap`."""
    services: tuple[Annotated[str, Field(pattern=SERVICE_KEY_PATTERN)], ...] = ()
    """Service keys this source may route to; empty = all (set it in pilot)."""

    def investigation_cap(self, *, dev_profile: bool) -> int:
        if self.max_new_investigations_per_hour is not None:
            return self.max_new_investigations_per_hour
        if dev_profile:
            return LOCAL_MAX_NEW_INVESTIGATIONS_PER_HOUR
        return DEFAULT_MAX_NEW_INVESTIGATIONS_PER_HOUR

    def token_path(self, name: str) -> Path:
        return self.token_file or WEBHOOK_TOKENS_DIR / name

    def read_token(self, name: str) -> SecretStr | None:
        """The expected bearer token, or `None` when none is configured (fail closed)."""
        if self.token is not None:
            value = self.token.get_secret_value().strip()
            return SecretStr(value) if value else None
        path = self.token_path(name)
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return SecretStr(value) if value else None


def _normalise_names(sources: dict[str, AlertSourceSettings]) -> dict[str, AlertSourceSettings]:
    out: dict[str, AlertSourceSettings] = {}
    for raw, source in sources.items():
        name = normalise_source_name(raw)
        if not SOURCE_NAME_PATTERN.fullmatch(name):
            msg = f"alert source name {raw!r} is not a valid name ([a-z0-9-], up to 63)"
            raise ValueError(msg)
        if name in out:
            msg = f"alert source {name!r} is configured twice"
            raise ValueError(msg)
        out[name] = source
    return out


AlertSources = Annotated[dict[str, AlertSourceSettings], AfterValidator(_normalise_names)]
"""The `roottrail.alert-sources` map, keyed by normalised source name."""
