"""Trace routing for ad-hoc `/mcp` tool calls (T181a, research R18).

The worker's connectors are decorated once (`PolicyEnforcingConnector → TracingConnector →
RedactingConnector`) around one `TraceWriter`. An investigation's calls append to its hash-chained
`trace_step` chain; an ad-hoc MCP call (a `serviceKey`, no `investigationId`) has no investigation,
so it has no chain to append to. `AdHocTraceRouter` wraps the worker's writer: while
`adhoc_call(call_id)` is active (the MCP tool executor runs the call inside it, and the
`ExecutionContext.investigation_id` it builds is that call id), steps for that id are not stored
(the `worker_call` row is the call's record), and audit events (`EXTERNAL_CALL`,
`EXTERNAL_CALL_BLOCKED`) are stored without an investigation id.

Every MCP call (ad hoc or charged to an investigation) runs inside `mcp_call(...)`, which names the
MCP caller (SSO subject and role): the `EXTERNAL_CALL` / `EXTERNAL_CALL_BLOCKED` audit events of
that call record the caller as their actor instead of `system`. The context is task-local, so the
investigation pipeline's own audit events (another task) are untouched. Everything else passes
through.
"""

import uuid
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from roottrail_domain.model import AuditAction, Role
from roottrail_safety.trace import (
    SYSTEM_ACTOR,
    AuditEvent,
    AuditEventDraft,
    TraceStep,
    TraceStepDraft,
    TraceWriter,
)
from roottrail_safety.trace.chain_building import build_trace_step

__all__ = ["AdHocTraceRouter", "adhoc_call", "mcp_call"]


@dataclass(frozen=True, slots=True)
class _McpCall:
    trace_id: uuid.UUID
    """`ExecutionContext.investigation_id` of the call: the investigation, or the call id."""
    adhoc: bool
    actor: str
    role: Role | None


_MCP_CALL: Final[ContextVar[_McpCall | None]] = ContextVar("roottrail_mcp_call", default=None)
_EXTERNAL_CALL_ACTIONS: Final = frozenset(
    {AuditAction.EXTERNAL_CALL, AuditAction.EXTERNAL_CALL_BLOCKED}
)


@contextmanager
def mcp_call(
    *,
    call_id: uuid.UUID,
    investigation_id: uuid.UUID | None,
    actor: str,
    role: Role | None,
) -> Generator[None]:
    """Run an MCP tool call: audit it as `actor`; without an investigation, trace it ad hoc
    (`call_id` is then the pseudo investigation id of its `ExecutionContext`)."""
    token = _MCP_CALL.set(
        _McpCall(
            trace_id=investigation_id or call_id,
            adhoc=investigation_id is None,
            actor=actor,
            role=role,
        )
    )
    try:
        yield
    finally:
        _MCP_CALL.reset(token)


@contextmanager
def adhoc_call(call_id: uuid.UUID) -> Generator[None]:
    """An ad-hoc call without a named caller (audited as `system`)."""
    with mcp_call(call_id=call_id, investigation_id=None, actor=SYSTEM_ACTOR, role=None):
        yield


class _Value:
    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value


class _Unstored:
    """Scrubber of steps that are never stored (an ad-hoc call's step is only returned)."""

    def redact_json(self, value: Any, scope: str) -> _Value:
        del scope
        return _Value(value)


class AdHocTraceRouter:
    """A `TraceWriter` that keeps ad-hoc MCP calls out of the investigation trace."""

    def __init__(self, inner: TraceWriter) -> None:
        self._inner = inner

    @staticmethod
    def _call_of(investigation_id: uuid.UUID | None) -> _McpCall | None:
        current = _MCP_CALL.get()
        return current if current is not None and investigation_id == current.trace_id else None

    @classmethod
    def _is_adhoc(cls, investigation_id: uuid.UUID | None) -> bool:
        call = cls._call_of(investigation_id)
        return call is not None and call.adhoc

    async def step(self, draft: TraceStepDraft) -> TraceStep:
        if self._is_adhoc(draft.investigation_id):
            return build_trace_step(
                draft,
                last_seq=0,
                last_hash=None,
                created_at=datetime.now(UTC),
                scrubber=_Unstored(),
            )
        return await self._inner.step(draft)

    async def audit(self, draft: AuditEventDraft) -> AuditEvent:
        call = self._call_of(draft.investigation_id)
        if call is not None:
            update: dict[str, object] = {}
            if draft.action in _EXTERNAL_CALL_ACTIONS:
                update.update(actor=call.actor, actor_role=call.role)
            if call.adhoc:
                update["investigation_id"] = None
            draft = draft.model_copy(update=update)
        return await self._inner.audit(draft)
