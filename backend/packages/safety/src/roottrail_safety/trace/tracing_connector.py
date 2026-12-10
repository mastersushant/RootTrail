"""``TracingConnector``: records every connector call (US7-3, SC-005).

Writes a ``TOOL_CALL`` step before and a ``TOOL_RESULT`` step after each call, and an
``EXTERNAL_CALL`` audit event with ``classification=READ`` for every call that reached the source
(success or source error). Calls refused before the wire (``ScopeViolation``,
``ReadOnlyViolation``) get a ``TOOL_RESULT`` error step but no ``EXTERNAL_CALL`` event; the policy
layer records those as ``POLICY_DECISION``/``EXTERNAL_CALL_BLOCKED``. It sits outside
``RedactingConnector``, so it only ever sees redacted results; its step content is scrubbed again
by the store. The step content carries the result summary, never the records themselves (they
are stored as the evidence item).
"""

import time
from typing import Any

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    Connector,
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    ReadOnlyViolation,
    ScopeViolation,
)
from roottrail_domain.model import TraceStepType
from roottrail_safety.trace.audit_events import AuditEvents, ExternalCallAudit
from roottrail_safety.trace.context import current_phase
from roottrail_safety.trace.hash_chain import canonical_json, sha256_hex
from roottrail_safety.trace.models import TraceStepDraft
from roottrail_safety.trace.writer import TraceWriter

__all__ = ["TracingConnector"]


class TracingConnector:
    def __init__(self, inner: Connector, writer: TraceWriter, *, actor: str = "executor") -> None:
        self._inner = inner
        self._writer = writer
        self._actor = actor

    @property
    def type(self) -> str:
        return self._inner.type

    @property
    def capabilities(self) -> frozenset[Capability]:
        return self._inner.capabilities

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        return await self._inner.health_check(ref)

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        phase = current_phase()
        await self._writer.step(
            TraceStepDraft(
                investigation_id=ctx.investigation_id,
                phase=phase,
                type=TraceStepType.TOOL_CALL,
                actor=self._actor,
                tool_calls=1,
                content={
                    "capability": query.capability.value,
                    "connector": self._inner.type,
                    "connection": ctx.connection.name,
                    "query": query.model_dump(mode="json"),
                    "page": ctx.page_token is not None,
                    "max_results": ctx.max_results,
                },
            )
        )
        started = time.monotonic()
        try:
            result = await self._inner.execute(query, ctx)
        except ConnectorError as exc:
            reached_wire = not isinstance(exc, ScopeViolation | ReadOnlyViolation)
            await self._result_step(
                ctx,
                phase,
                started,
                {
                    "error": type(exc).__name__,
                    "message": exc.message,
                    "reached_source": reached_wire,
                },
            )
            if reached_wire:
                await self._external_call(query, ctx)
            raise
        await self._result_step(ctx, phase, started, self._summary(result))
        await self._external_call(query, ctx)
        return result

    async def _result_step(
        self, ctx: ExecutionContext, phase: Any, started: float, content: dict[str, Any]
    ) -> None:
        await self._writer.step(
            TraceStepDraft(
                investigation_id=ctx.investigation_id,
                phase=phase,
                type=TraceStepType.TOOL_RESULT,
                actor=self._actor,
                duration_ms=int((time.monotonic() - started) * 1000),
                content=content,
            )
        )

    async def _external_call(self, query: ConnectorQuery, ctx: ExecutionContext) -> None:
        await self._writer.audit(
            AuditEvents.external_call(
                ExternalCallAudit(
                    connector=self._inner.type,
                    operation=query.capability.value,
                    data_source=ctx.connection.name,
                ),
                investigation_id=ctx.investigation_id,
            )
        )

    @staticmethod
    def _summary(result: ConnectorResult) -> dict[str, Any]:
        records = [r.model_dump(mode="json") for r in result.records]
        return {
            "status": result.status.value,
            "executed_query": result.executed_query,
            "range": result.range.model_dump(mode="json"),
            "record_count": len(records),
            "records_sha256": sha256_hex(canonical_json(records)),
            "truncated_records": sum(1 for r in result.records if r.truncated),
            "next_page": result.next_page_token is not None,
            "source_link": str(result.source_link),
            "metadata": dict(result.metadata),
        }
