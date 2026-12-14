"""`roottrail.mcp.*`: the `/mcp` endpoint of `roottrail-api` and its ad-hoc budget (T181, R18)."""

from datetime import timedelta

from pydantic import BaseModel, ConfigDict, Field


class McpSettings(BaseModel):
    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    """`roottrail.mcp.enabled`: serve `/mcp` in `roottrail-api` (else 404)."""

    audiences: tuple[str, ...] = ()
    """`roottrail.mcp.audiences`: accepted `aud` values of `/mcp` bearer access tokens; empty
    accepts the OIDC client id (`roottrail.security.oidc.client-id`), allowed only with the
    local and test profiles (`SafetyConfigValidator`: pilot refuses to start without it)."""

    adhoc_max_tool_calls: int = Field(default=20, ge=1, le=1000)
    """`roottrail.mcp.adhoc-max-tool-calls`: tool calls per caller and service in
    `adhoc-window` when the call names a `serviceKey` instead of an `investigationId`."""

    adhoc_window: timedelta = Field(
        default=timedelta(minutes=10), ge=timedelta(minutes=1), le=timedelta(hours=24)
    )
    """`roottrail.mcp.adhoc-window`: the sliding window of the ad-hoc budget."""

    telemetry_window: timedelta = Field(
        default=timedelta(hours=1), ge=timedelta(minutes=1), le=timedelta(days=7)
    )
    """`roottrail.mcp.telemetry-window`: the look-back of tools without time arguments
    (`k8s.workload_state`), ending at the call's time."""
