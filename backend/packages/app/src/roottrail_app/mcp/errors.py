"""MCP tool error codes (contracts/mcp-tools.md "Execution"; data-model.md `WorkerCall.error_code`).

Besides these, a failed call carries the name of the `ConnectorError` subclass the connector
raised (`SourceUnavailable`, `SourceTimeout`, `SourceRejected`, `QueryInvalid`), and
`INTERNAL_ERROR` for an unexpected worker failure (`roottrail_app.workercall.executor`).
"""

from typing import Final

INVALID_ARGUMENTS: Final = "INVALID_ARGUMENTS"
"""The arguments do not validate against the tool's input schema (nothing is enqueued)."""
UNKNOWN_TOOL: Final = "UNKNOWN_TOOL"
"""No tool of that name (contracts/mcp-tools.md lists every tool)."""
ACCESS_DENIED: Final = "ACCESS_DENIED"
"""The caller may not use that service or investigation (FR-040), or it does not exist."""
POLICY_DENIED: Final = "POLICY_DENIED"
"""Scope, look-back or read-only guard refusal (also: no configured connection serves it)."""
BUDGET_EXHAUSTED: Final = "BUDGET_EXHAUSTED"
"""The investigation's budget or the caller's ad-hoc budget is spent."""
KILL_SWITCH_ACTIVE: Final = "KILL_SWITCH_ACTIVE"
"""The global or the service's kill switch is active (or its state is unconfirmed)."""
TIMEOUT: Final = "TIMEOUT"
"""No worker completed the call within `roottrail.worker-call.mcp-timeout`; it is cancelled."""
