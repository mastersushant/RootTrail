"""``QueryPlan`` (roles: planner in PLAN/REFINE, verifier in VERIFY)."""

from typing import Annotated, Literal, get_args

from pydantic import ConfigDict, Field

from roottrail_investigation.pipeline.schemas.base import SchemaModel

__all__ = ["TOOL_NAMES", "QueryIntent", "QueryPlan", "ToolName"]

ToolName = Literal[
    "metrics.range_query",
    "metrics.instant_query",
    "logs.search",
    "k8s.events",
    "k8s.workload_state",
    "k8s.rollout_history",
    "git.recent_changes",
]
TOOL_NAMES: tuple[str, ...] = get_args(ToolName)


class QueryIntent(SchemaModel):
    tool: ToolName
    args: dict[str, object]
    """Validated against the tool's input model after parsing (contracts/mcp-tools.md)."""
    reason: Annotated[str, Field(max_length=300)]


class QueryPlan(SchemaModel):
    model_config = ConfigDict(json_schema_extra={"$id": "roottrail/query-plan/v1"})

    done: bool
    intents: Annotated[list[QueryIntent], Field(max_length=8)]
