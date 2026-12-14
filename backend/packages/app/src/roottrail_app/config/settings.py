"""Root settings of the API and worker processes.

Settings named `roottrail.<group>.<key>` in the docs are fields of a nested group model and are
set by environment variables `ROOTTRAIL__<GROUP>__<KEY>` (e.g. `ROOTTRAIL__API__PORT`), normally
from Helm values. The environment profile is `ROOTTRAIL_PROFILE` (`local`, `test`, `pilot`); it has
no default, so a process never guesses its environment.
"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from roottrail_app.config.ack_settings import AckTrackingSettings, GradeReminderSettings
from roottrail_app.config.alert_sources import AlertSources
from roottrail_app.config.connector_settings import ConnectorsSettings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.governance_settings import (
    BenchmarkSettings,
    ContentAuditSettings,
    KpiSettings,
    PostingModeSettings,
    RetentionSettings,
)
from roottrail_app.config.intake_settings import IntakeSettings
from roottrail_app.config.mattermost_settings import MattermostSettings
from roottrail_app.config.mcp_settings import McpSettings
from roottrail_app.config.observability_settings import ObservabilitySettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.config.security_settings import SecuritySettings
from roottrail_app.config.ui_settings import UiSettings
from roottrail_app.config.worker_call_settings import WorkerCallSettings
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_investigation.queue import QueueSettings
from roottrail_knowledge.memory.memory_promotion_settings import MemorySettings
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.killswitch import KillSwitchSettings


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
    alert_sources: AlertSources = Field(default_factory=dict)
    intake: IntakeSettings = IntakeSettings()
    """`roottrail.intake.*`: the trusted proxy hops in front of the intake webhooks (FR-041)."""
    models: ModelProfilesSettings | None = None
    """`roottrail.models` (R7); required by `roottrail-worker`, unused by `roottrail-api`.
    Environment: one JSON value, `ROOTTRAIL__MODELS='{"profiles": ..., "routes": ...}'`."""
    budget: BudgetSettings = BudgetSettings()
    """`roottrail.budget.*`: the verifier and report reserves (R5)."""
    investigation: QueueSettings = QueueSettings()
    """`roottrail.investigation.*`: the queue (global concurrency cap, leases, poll interval)."""
    pipeline: PipelineSettings = PipelineSettings()
    """`roottrail.pipeline.*`: verification cap, per-call timeout, result caps (R1, R19)."""
    kill_switch: KillSwitchSettings = KillSwitchSettings()
    mattermost: MattermostSettings = MattermostSettings()
    ui: UiSettings = UiSettings()
    # --- Governance settings (T118, T119); ranges checked by SafetyConfigValidator ---
    benchmark: BenchmarkSettings = BenchmarkSettings()
    posting_mode: PostingModeSettings = PostingModeSettings()
    retention: RetentionSettings = RetentionSettings()
    content_audit: ContentAuditSettings = ContentAuditSettings()
    kpi: KpiSettings = KpiSettings()
    # --- Acknowledgement tracking and grade reminders (T143, T145) ---
    ack_tracking: AckTrackingSettings = AckTrackingSettings()
    grade_reminders: GradeReminderSettings = GradeReminderSettings()
    # --- Memory promotion gate (T175b): `roottrail.memory.promotion.*` ---
    memory: MemorySettings = MemorySettings()
    # --- /mcp (T181): `roottrail.mcp.*` ---
    mcp: McpSettings = McpSettings()
