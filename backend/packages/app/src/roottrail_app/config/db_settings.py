"""`roottrail.db.*`: database URLs per role (research R9, R16).

Set by Helm from the CNPG role Secrets (`ROOTTRAIL__DB__URL`, `ROOTTRAIL__DB__RETENTION_URL`,
`ROOTTRAIL__DB__MIGRATOR_URL`). URLs carry passwords, so they are `SecretStr` and never logged.
`migrator_url` is needed only by `roottrail-worker job migrate`; `retention_url` only by the
worker's retention task.
"""

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class DbSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: SecretStr | None = None
    """`roottrail_app` (DML only), used by `roottrail-api` and `roottrail-worker`."""

    retention_url: SecretStr | None = None
    """`roottrail_retention`, used only by the retention task's own small pool."""

    migrator_url: SecretStr | None = None
    """`roottrail_migrator`, used only by `roottrail-worker job migrate`."""

    auditor_url: SecretStr | None = None
    """`roottrail_auditor` (SELECT only), used only by the content-audit CronJob (T186a)."""

    pool_size: int = Field(default=10, ge=1, le=100)
    pool_timeout_s: float = Field(default=10.0, gt=0)

    def require_url(self) -> str:
        """The app URL; raises when it is not configured."""
        if self.url is None:
            msg = "ROOTTRAIL__DB__URL is not set"
            raise ValueError(msg)
        return self.url.get_secret_value()
