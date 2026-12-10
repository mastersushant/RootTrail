"""`roottrail.worker-call.*`: the API → worker hand-off of `/mcp` tool calls (plan P15, R18)."""

from datetime import timedelta

from pydantic import BaseModel, ConfigDict, Field


class WorkerCallSettings(BaseModel):
    """Limits from data-model.md "Configuration"."""

    model_config = ConfigDict(frozen=True)

    mcp_timeout: timedelta = Field(
        default=timedelta(seconds=60), ge=timedelta(seconds=1), le=timedelta(seconds=300)
    )
    """How long `roottrail-api` awaits an MCP worker call before cancelling it."""

    slots: int = Field(default=4, ge=1, le=32)
    """Concurrent worker-call executions per worker replica, outside the investigation cap."""

    retention_hours: int = Field(default=24, ge=1, le=168)
    """Completed rows older than this are deleted by the retention task (T179)."""

    poll_interval: timedelta = Field(
        default=timedelta(milliseconds=500), gt=timedelta(0), le=timedelta(seconds=5)
    )
    """Polling fallback next to LISTEN/NOTIFY, for both the API await and the worker claim loop."""
