"""``QueryPlanExecutor``: the deterministic GATHER step (research R1 step 3, R2, FR-005, FR-007).

Models never call tools. Every intent of a ``QueryPlan`` (planner) or of the verifier's
falsification queries is

1. validated against its tool's input model (``tool_definitions``),
2. mapped to a connection of *this* service's scope and checked by
   ``roottrail_safety.policy.ScopeValidator`` (data source, matchers, index pattern, namespace,
   repo, look-back caps) before anything is sent,
3. recorded as a ``POLICY_DECISION`` step (``allow`` / ``deny`` + rule id), then
4. executed through the decorated connector (policy → tracing → redaction → implementation), which
   checks the kill switch and spends the tool-call budget,

and its result becomes an ``EvidenceItem`` with the next label ``E<n>``, the query as executed,
the queried time range, its status and source link, a deterministic summary and the observe-only
injection flag. Unavailable or erroring sources become ``limitations`` (FR-014).
"""

import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from roottrail_connectors.spi import (
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    ReadOnlyViolation,
    ScopeViolation,
    SourceTimeout,
    SourceUnavailable,
)
from roottrail_domain.model import EvidenceStatus, TracePhase, TraceStepType, new_id
from roottrail_investigation.pipeline.evidence_summariser import result_body, summarise_result
from roottrail_investigation.pipeline.records import EvidenceRecord, LimitationProblem
from roottrail_investigation.pipeline.run_context import RunContext
from roottrail_investigation.pipeline.schemas import QueryIntent
from roottrail_investigation.pipeline.tool_definitions import (
    TOOLS,
    ToolArgumentsInvalid,
    ToolDefinition,
    ToolInput,
    ToolWindow,
)
from roottrail_safety.policy import ScopeValidator
from roottrail_safety.redaction import redaction_counts, redaction_status

__all__ = ["PolicyRule", "QueryPlanExecutor"]


class PolicyRule:
    """Rule ids of ``POLICY_DECISION`` steps written by the executor."""

    ALLOWED = "ALLOWED"
    SCHEMA = "TOOL_ARGUMENTS_INVALID"
    NOT_IN_SCOPE = "DATA_SOURCE_NOT_IN_SCOPE"
    NOT_CONFIGURED = "CONNECTION_NOT_CONFIGURED"
    CAPABILITY = "CAPABILITY_NOT_SERVED"
    SCOPE = "SCOPE_VIOLATION"
    DUPLICATE = "DUPLICATE_QUERY"


def _query_key(connection: str, query: ConnectorQuery) -> str:
    return connection + "|" + json.dumps(query.model_dump(mode="json"), sort_keys=True)


class QueryPlanExecutor:
    def __init__(self, scope_validator: ScopeValidator) -> None:
        self._scope = scope_validator

    async def execute(
        self, run: RunContext, phase: TracePhase, intents: Sequence[QueryIntent]
    ) -> list[EvidenceRecord]:
        """Run the allowed intents in order; returns the new evidence items.

        ``BudgetExhausted`` and ``KillSwitchEngaged`` from the policy decorator propagate (the
        orchestrator short-circuits or halts); every other connector failure becomes evidence.
        """
        added: list[EvidenceRecord] = []
        for intent in intents:
            run.cancel.raise_if_cancelled()
            item = await self._one(run, phase, intent)
            if item is not None:
                added.append(item)
        return added

    async def _decision(
        self,
        run: RunContext,
        phase: TracePhase,
        intent: QueryIntent,
        decision: str,
        rule: str,
        *,
        connection: str | None = None,
        reason: str | None = None,
    ) -> None:
        content: dict[str, object] = {
            "decision": decision,
            "rule": rule,
            "tool": intent.tool,
            "connection": connection,
        }
        if reason is not None:
            content["reason"] = reason[:300]
        await run.note(phase, content, actor="policy", step_type=TraceStepType.POLICY_DECISION)

    async def _one(
        self, run: RunContext, phase: TracePhase, intent: QueryIntent
    ) -> EvidenceRecord | None:
        tool = TOOLS[intent.tool]
        try:
            args = tool.parse_args(intent.args)
            query = tool.to_query(
                args, ToolWindow(now=run.clock.now(), telemetry=run.windows.telemetry)
            )
        except ToolArgumentsInvalid as exc:
            await self._decision(run, phase, intent, "deny", PolicyRule.SCHEMA, reason=exc.errors)
            return None
        connection = tool.connection_for(args, run.sources.scope)
        if connection is None:
            await self._decision(run, phase, intent, "deny", PolicyRule.NOT_IN_SCOPE)
            return await self._denied(run, tool, args, query, None, "data source not in scope")
        binding = run.sources.bindings.get(connection)
        if binding is None:
            await self._decision(
                run, phase, intent, "deny", PolicyRule.NOT_CONFIGURED, connection=connection
            )
            return None
        if tool.capability not in binding.connector.capabilities:
            await self._decision(
                run, phase, intent, "deny", PolicyRule.CAPABILITY, connection=connection
            )
            return None
        ctx = ExecutionContext(
            investigation_id=run.investigation_id,
            scope=run.sources.scope,
            connection=binding.ref,
            timeout=timedelta(seconds=run.settings.per_call_timeout_s),
            max_results=run.settings.max_results_per_query,
        )
        try:
            self._scope.validate(query, ctx)
        except ScopeViolation as exc:
            await self._decision(
                run,
                phase,
                intent,
                "deny",
                PolicyRule.SCOPE,
                connection=connection,
                reason=exc.message,
            )
            return await self._denied(run, tool, args, query, connection, exc.message)
        key = _query_key(connection, query)
        if key in run.executed_queries:
            await self._decision(
                run, phase, intent, "deny", PolicyRule.DUPLICATE, connection=connection
            )
            return None
        await self._decision(run, phase, intent, "allow", PolicyRule.ALLOWED, connection=connection)
        run.executed_queries.add(key)
        try:
            result = await binding.connector.execute(query, ctx)
        except ConnectorError as exc:
            return await self._failed(run, tool, args, query, connection, exc)
        return await self._succeeded(run, phase, tool, args, query, connection, result)

    def _base(
        self,
        run: RunContext,
        tool: ToolDefinition,
        args: ToolInput,
        query: ConnectorQuery,
        connection: str | None,
        executed: str | None,
    ) -> dict[str, Any]:
        binding = run.sources.bindings.get(connection) if connection else None
        return {
            "investigation_id": run.investigation_id,
            "label": run.evidence.next_label(),
            "source_kind": tool.source_kind,
            "data_source_id": binding.data_source_id if binding else None,
            "data_source": connection,
            "query": {
                "tool": tool.name,
                "connection": connection,
                "args": args.model_dump(mode="json", by_alias=True),
                "executedQuery": executed,
            },
            "time_from": query.range.start,
            "time_to": query.range.end,
            "created_at": run.clock.now(),
        }

    async def _record(self, run: RunContext, item: EvidenceRecord) -> EvidenceRecord:
        await run.store.add_evidence(item)
        run.evidence.add(item)
        return item

    async def _denied(
        self,
        run: RunContext,
        tool: ToolDefinition,
        args: ToolInput,
        query: ConnectorQuery,
        connection: str | None,
        reason: str,
    ) -> EvidenceRecord:
        item = EvidenceRecord(
            id=new_id(),
            status=EvidenceStatus.DENIED,
            result_summary=f"DENIED by policy (not executed): {reason[:200]}",
            **self._base(run, tool, args, query, connection, None),
        )
        return await self._record(run, item)

    async def _failed(
        self,
        run: RunContext,
        tool: ToolDefinition,
        args: ToolInput,
        query: ConnectorQuery,
        connection: str,
        exc: ConnectorError,
    ) -> EvidenceRecord:
        if isinstance(exc, SourceTimeout):
            status, problem = EvidenceStatus.TIMEOUT, LimitationProblem.SOURCE_TIMEOUT
            impact = "the source timed out; its data is missing from this analysis"
        elif isinstance(exc, ScopeViolation | ReadOnlyViolation):
            status, problem = EvidenceStatus.DENIED, LimitationProblem.QUERY_DENIED
            impact = "a query was refused by the read-only/scope guard"
        elif isinstance(exc, SourceUnavailable):
            status, problem = EvidenceStatus.ERROR, LimitationProblem.SOURCE_UNAVAILABLE
            impact = "the source was unavailable; its data is missing from this analysis"
        else:
            status, problem = EvidenceStatus.ERROR, LimitationProblem.SOURCE_ERROR
            impact = "the source rejected a query; its data is missing from this analysis"
        run.limit(connection, problem, f"{tool.name}: {impact}")
        item = EvidenceRecord(
            id=new_id(),
            status=status,
            result_summary=f"{status.value}: {type(exc).__name__}: {run.redact(exc.message)[:300]}",
            **self._base(run, tool, args, query, connection, None),
        )
        return await self._record(run, item)

    async def _succeeded(
        self,
        run: RunContext,
        phase: TracePhase,
        tool: ToolDefinition,
        args: ToolInput,
        query: ConnectorQuery,
        connection: str,
        result: ConnectorResult,
    ) -> EvidenceRecord:
        status = redaction_status(result)
        evidence_id = new_id()
        base = self._base(run, tool, args, query, connection, result.executed_query)
        if status is EvidenceStatus.REDACTION_FAILED:
            run.limit(
                connection,
                LimitationProblem.REDACTION_FAILED,
                f"{tool.name}: redaction failed, the result was withheld",
            )
            item = EvidenceRecord(
                id=evidence_id,
                status=status,
                result_summary="REDACTION_FAILED: content withheld",
                **base,
            )
            return await self._record(run, item)
        summary = summarise_result(result, run.settings.summary_max_chars)
        body, digest, _ = result_body(result, run.settings.result_body_max_bytes)
        suspected = await run.detector.observe(
            run.investigation_id,
            phase,
            subject=base["label"],
            # The body is JSON: un-escape quotes so JSON-shaped payloads inside messages match.
            text=f"{summary}\n{body.replace(chr(92) + chr(34), chr(34))}",
            evidence_id=evidence_id,
        )
        item = EvidenceRecord(
            id=evidence_id,
            status=status,
            result_summary=summary,
            result_body=body,
            result_sha256=digest,
            source_link=str(result.source_link),
            redaction_counts=redaction_counts(result),
            injection_suspected=suspected,
            **base,
        )
        return await self._record(run, item)
