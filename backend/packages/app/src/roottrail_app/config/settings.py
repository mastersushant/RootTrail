"""Root settings of the API and worker processes.

Settings named `roottrail.<group>.<key>` in the docs are fields of a nested group model and are
set by environment variables `ROOTTRAIL__<GROUP>__<KEY>` (e.g. `ROOTTRAIL__API__PORT`), normally
from Helm values. The environment profile is `ROOTTRAIL_PROFILE` (`local`, `test`, `pilot`); it has
no default, so a process never guesses its environment.
"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from roottrail_app.config.connector_settings import ConnectorsSettings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.observability_settings import ObservabilitySettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.config.security_settings import SecuritySettings
from roottrail_app.config.worker_call_settings import WorkerCallSettings


class Profile(StrEnum):
    """Deployment profile; `local` and `test` enable dev-only switches such as `--clock-offset`."""

    LOCAL = "local"
    TEST = "test"
    PILOT = "pilot"

    @property
    def allows_dev_overrides(self) -> bool:
        return self in {Profile.LOCAL, Profile.TEST}


class ApiSettings(BaseModel):
    """`roottrail.api.*`: where `roottrail-api` listens (the container sets host 0.0.0.0)."""

    model_config = ConfigDict(frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8080, ge=1, le=65535)


class Settings(BaseSettings):
    """Root settings; one instance per process, built at start-up."""

    model_config = SettingsConfigDict(
        env_prefix="ROOTTRAIL__",
        env_nested_delimiter="__",
        extra="ignore",
        frozen=True,
    )

    profile: Profile = Field(validation_alias="ROOTTRAIL_PROFILE")
    api: ApiSettings = ApiSettings()
    db: DbSettings = DbSettings()
    security: SecuritySettings = SecuritySettings()
    worker_call: WorkerCallSettings = WorkerCallSettings()
    observability: ObservabilitySettings = ObservabilitySettings()
    connectors: ConnectorsSettings = ConnectorsSettings()
    redaction: RedactionSettings = RedactionSettings()
