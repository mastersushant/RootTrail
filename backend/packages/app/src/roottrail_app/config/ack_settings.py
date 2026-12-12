"""Acknowledgement tracking and grade reminders in `roottrail-worker` (FR-036, FR-029, R20).

- `roottrail.ack-tracking.*`: the silences poll (`AckTracker`, every `interval`, 30 s). Each entry
  of `sources` names a configured alert source (`roottrail.alert-sources.<name>`) whose silences
  are read from `base-url` (Alertmanager: `GET /api/v2/silences`; Grafana: `GET
  /api/alertmanager/grafana/api/v2/silences`). `type` defaults to that alert source's type.
  Credentials are files of the source's own Secret, mounted only into `roottrail-worker` under
  `/var/run/secrets/roottrail/alertsource-<name>/` (research R14a; `secret-dir` overrides): `token`
  (Bearer, e.g. a Grafana service-account token) or `username` + `password` (Basic); none for an
  unauthenticated in-cluster Alertmanager. No sources = no polling. Environment (one JSON value):

      ROOTTRAIL__ACK_TRACKING__SOURCES='{"local-alertmanager": {"base-url": "http://am:9093"}}'

- `roottrail.grade-reminders.*`: the hourly reminder (`GradeReminderJob`): `delay` after the
  alerts resolved (24 h, FR-029), `lookback` (investigations resolved longer ago are no longer
  reminded), `batch-limit` per run.
"""

from datetime import timedelta
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
)

from roottrail_app.config.alert_sources import SOURCE_NAME_PATTERN, normalise_source_name
from roottrail_app.config.connector_settings import SECRETS_ROOT
from roottrail_domain.model import AlertSourceType


def _upper(value: object) -> object:
    return value.upper() if isinstance(value, str) else value


def _http_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = "base-url must be an http(s) URL"
        raise ValueError(msg)
    return value


class SilenceSourceSettings(BaseModel):
    """`roottrail.ack-tracking.sources.<name>`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_url: Annotated[str, AfterValidator(_http_url)] = Field(
        validation_alias=AliasChoices("base_url", "base-url")
    )
    type: Annotated[AlertSourceType | None, BeforeValidator(_upper)] = None
    """`ALERTMANAGER` or `GRAFANA`; `None` = the type of `roottrail.alert-sources.<name>`."""
    secret_dir: Path | None = Field(
        default=None, validation_alias=AliasChoices("secret_dir", "secret-dir")
    )

    def secrets_path(self, name: str) -> Path:
        return self.secret_dir or SECRETS_ROOT / f"alertsource-{name}"


def _normalise(sources: dict[str, SilenceSourceSettings]) -> dict[str, SilenceSourceSettings]:
    out: dict[str, SilenceSourceSettings] = {}
    for raw, source in sources.items():
        name = normalise_source_name(raw)
        if not SOURCE_NAME_PATTERN.fullmatch(name) or name in out:
            msg = f"ack-tracking source {raw!r} is invalid or configured twice"
            raise ValueError(msg)
        out[name] = source
    return out


class AckTrackingSettings(BaseModel):
    """`roottrail.ack-tracking.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    interval: timedelta = Field(default=timedelta(seconds=30), gt=timedelta(0))
    window: timedelta = Field(default=timedelta(hours=24), gt=timedelta(0))
    """Alerts received this long ago or less are checked for a silence (R20)."""
    timeout: timedelta = Field(default=timedelta(seconds=10), gt=timedelta(0))
    max_silences: int = Field(
        default=1000,
        ge=1,
        le=100_000,
        validation_alias=AliasChoices("max_silences", "max-silences"),
    )
    sources: Annotated[dict[str, SilenceSourceSettings], AfterValidator(_normalise)] = Field(
        default_factory=lambda: dict[str, SilenceSourceSettings]()
    )


class GradeReminderSettings(BaseModel):
    """`roottrail.grade-reminders.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    interval: timedelta = Field(default=timedelta(hours=1), gt=timedelta(0))
    delay: timedelta = Field(default=timedelta(hours=24), gt=timedelta(0))
    lookback: timedelta = Field(default=timedelta(days=7), gt=timedelta(0))
    batch_limit: int = Field(
        default=100, ge=1, le=10_000, validation_alias=AliasChoices("batch_limit", "batch-limit")
    )
