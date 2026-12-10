"""``GuardedModelGateway``: the safety wrapper around every chat model call (R5, R7, R10, R11).

Per call, in this order:

1. kill-switch check for the investigation's service (fail closed; ``KILL_SWITCH`` step on refusal);
2. redaction assertion: the prompt must contain nothing the production detectors still flag
   (nothing is sent otherwise, ``ERROR`` step naming only the finding kinds);
3. budget: the wall-clock budget bounds the call timeout, then ``prompt + max_tokens`` is reserved
   and ``max_tokens`` clamped to what the phase may spend (``BUDGET_EVENT`` step on exhaustion);
4. ``PROMPT`` step (template id, profile, the redacted prompt), the call, then settle the actual
   usage and write the ``MODEL_RESPONSE`` step (tokens, cost units, duration) and one
   ``EXTERNAL_CALL`` audit event classified ``READ`` (FR-035);
5. an OpenTelemetry span and metrics without content.

429/503/connection errors surface as :class:`ModelUnavailable`; the call is retried after the
server's ``Retry-After`` only if that wait (plus a minimal call) still fits in the phase's time
budget, otherwise the error is raised to the pipeline.
"""

import asyncio
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Final, Literal, Protocol

from opentelemetry import metrics, trace
from pydantic import BaseModel

from roottrail_domain.model import TracePhase, TraceStepType
from roottrail_llm.errors import (
    ModelCallFailed,
    ModelGatewayError,
    ModelOutputInvalid,
    ModelUnavailable,
)
from roottrail_llm.gateway.model_gateway import ModelGateway
from roottrail_llm.messages import ModelReply, Prompt, TokenUsage
from roottrail_llm.profiles import TaskRole
from roottrail_safety.budget import BudgetExhausted, BudgetLedger, TokenReservation
from roottrail_safety.killswitch import KillSwitchEngaged, KillSwitchGuard
from roottrail_safety.redaction import Finding
from roottrail_safety.trace import (
    AuditEvents,
    ExternalCallAudit,
    TraceStepDraft,
    TraceWriter,
    current_phase,
)

ACTOR = "model-gateway"
MIN_RETRY_CALL = timedelta(seconds=5)
"""Time a retried call needs at least after waiting ``Retry-After``."""

_tracer = trace.get_tracer("roottrail_llm")
_meter = metrics.get_meter("roottrail_llm")
_calls = _meter.create_counter(
    "roottrail.model.calls", unit="{call}", description="Model calls by role, profile, outcome"
)
_tokens = _meter.create_counter(
    "roottrail.model.tokens", unit="{token}", description="Prompt and completion tokens"
)
_duration = _meter.create_histogram(
    "roottrail.model.duration", unit="s", description="Model call latency"
)


class PromptScanner(Protocol):
    """The production detectors (``roottrail_safety.redaction.Redactor.find``)."""

    def find(self, text: str) -> Sequence[Finding]: ...


class PromptTokenCounter(Protocol):
    def __call__(self, prompt: Prompt) -> int: ...


def estimate_prompt_tokens(prompt: Prompt) -> int:
    """Conservative estimate (chars / 3, R5) when the tokenizer endpoint is not used."""
    return (len(prompt.system) + len(prompt.user)) // 3 + 8


class UnredactedPromptError(ModelGatewayError):
    """The redaction assertion failed: the prompt still contains sensitive content."""

    def __init__(self, kinds: Sequence[str]) -> None:
        super().__init__(f"prompt not redacted: {', '.join(kinds)}")
        self.kinds = tuple(kinds)


class KillSwitchScope(Enum):
    """Explicit marker for calls that belong to no service (evals, global-only callers)."""

    GLOBAL_ONLY = "GLOBAL_ONLY"


GLOBAL_ONLY: Final = KillSwitchScope.GLOBAL_ONLY
"""``ModelCallContext.service_id`` for a call checked against the global kill switch only."""


@dataclass(frozen=True, slots=True)
class ModelCallContext:
    """Which investigation pays for and traces a call."""

    investigation_id: uuid.UUID
    ledger: BudgetLedger
    service_id: uuid.UUID | Literal[KillSwitchScope.GLOBAL_ONLY]
    """The service whose kill switch (besides the global one) gates the call. Required, with no
    default, so a caller cannot skip a per-service switch by omission: pass :data:`GLOBAL_ONLY`
    explicitly for calls that belong to no service (evals, global-only callers)."""
    service_key: str | None = None
    phase: TracePhase | None = None
    """Defaults to the trace phase in force (``roottrail_safety.trace.current_phase``)."""

    def __post_init__(self) -> None:
        if not isinstance(self.service_id, uuid.UUID) and self.service_id is not GLOBAL_ONLY:
            raise TypeError(
                "ModelCallContext.service_id must be a service UUID or GLOBAL_ONLY, "
                f"not {self.service_id!r}"
            )


class GuardedModelGateway:
    """Budgeted, kill-switch-checked, redaction-asserted and traced :class:`ModelGateway`."""

    def __init__(
        self,
        inner: ModelGateway,
        *,
        kill_switch: KillSwitchGuard,
        trace_writer: TraceWriter,
        scanner: PromptScanner,
        count_tokens: PromptTokenCounter = estimate_prompt_tokens,
        max_retries: int = 2,
        sleep: Any = asyncio.sleep,
    ) -> None:
        self._inner = inner
        self._kill_switch = kill_switch
        self._trace = trace_writer
        self._scanner = scanner
        self._count_tokens = count_tokens
        self._max_retries = max_retries
        self._sleep = sleep

    async def chat[T: BaseModel](
        self,
        ctx: ModelCallContext,
        role: TaskRole,
        prompt: Prompt,
        output_type: type[T],
    ) -> ModelReply[T]:
        phase = ctx.phase or current_phase()
        attempt = 0
        while True:
            try:
                return await self._attempt(ctx, phase, role, prompt, output_type)
            except ModelUnavailable as exc:
                wait = self._retry_wait(ctx, phase, exc, attempt)
                if wait is None:
                    raise
                attempt += 1
                await self._sleep(wait)

    def _retry_wait(
        self, ctx: ModelCallContext, phase: TracePhase, exc: ModelUnavailable, attempt: int
    ) -> float | None:
        if exc.retry_after_s is None or attempt >= self._max_retries:
            return None
        try:
            left = ctx.ledger.remaining(phase)
        except BudgetExhausted:
            return None
        if timedelta(seconds=exc.retry_after_s) + MIN_RETRY_CALL > left:
            return None
        return exc.retry_after_s

    async def _attempt[T: BaseModel](
        self,
        ctx: ModelCallContext,
        phase: TracePhase,
        role: TaskRole,
        prompt: Prompt,
        output_type: type[T],
    ) -> ModelReply[T]:
        profile_name, profile = self._inner.profile_for(role, ctx.service_key)
        await self._check_kill_switch(ctx, phase, role, profile_name)
        await self._assert_redacted(ctx, phase, role, profile_name, prompt)
        reservation, timeout = await self._reserve(ctx, phase, role, profile_name, prompt)

        base = {"role": role.value, "profile": profile_name}
        with _tracer.start_as_current_span(
            "roottrail.model.chat",
            attributes={
                "roottrail.model.role": role.value,
                "roottrail.model.profile": profile_name,
                "roottrail.model.name": profile.model,
                "roottrail.investigation.id": str(ctx.investigation_id),
                "roottrail.trace.phase": phase.value,
            },
        ) as span:
            span_id = f"{span.get_span_context().span_id:016x}"
            await self._trace.step(
                TraceStepDraft(
                    investigation_id=ctx.investigation_id,
                    phase=phase,
                    type=TraceStepType.PROMPT,
                    actor=ACTOR,
                    model_profile=profile_name,
                    model_name=profile.model,
                    prompt_template_id=prompt.template_id,
                    otel_span_id=span_id,
                    content={
                        "role": role.value,
                        "system": prompt.system,
                        "user": prompt.user,
                        "outputSchema": _schema_id(output_type),
                        "promptEstimate": reservation.prompt_tokens,
                        "completionLimit": reservation.max_tokens,
                    },
                )
            )
            started = time.monotonic()
            try:
                reply = await self._inner.chat(
                    role,
                    prompt,
                    output_type,
                    service_key=ctx.service_key,
                    max_tokens=reservation.max_tokens,
                    timeout_s=timeout.total_seconds(),
                )
            except ModelOutputInvalid as exc:
                elapsed = time.monotonic() - started
                cost = self._settle(ctx, reservation, profile_name, exc.usage)
                await self._response_step(
                    ctx,
                    phase,
                    profile_name,
                    profile.model,
                    exc.usage,
                    cost,
                    elapsed,
                    span_id,
                    {"error": "OUTPUT_INVALID", "validationError": exc.validation_error[:2000]},
                )
                await self._audit_call(ctx, role, profile_name)
                self._record(base, "output_invalid", exc.usage, elapsed)
                span.set_attribute("roottrail.model.outcome", "output_invalid")
                raise
            except (ModelUnavailable, ModelCallFailed) as exc:
                elapsed = time.monotonic() - started
                ctx.ledger.release(reservation)
                await self._error_step(
                    ctx,
                    phase,
                    profile_name,
                    {
                        "event": "MODEL_CALL_FAILED",
                        "error": type(exc).__name__,
                        "statusCode": exc.status_code,
                        "retryAfterS": getattr(exc, "retry_after_s", None),
                    },
                    duration_s=elapsed,
                )
                if exc.status_code is not None:  # the request reached the model server
                    await self._audit_call(ctx, role, profile_name)
                outcome = "unavailable" if isinstance(exc, ModelUnavailable) else "failed"
                self._record(base, outcome, TokenUsage(), elapsed)
                span.set_attribute("roottrail.model.outcome", outcome)
                raise
            except BaseException:
                ctx.ledger.release(reservation)
                raise
            elapsed = time.monotonic() - started
            cost = self._settle(ctx, reservation, profile_name, reply.usage)
            await self._response_step(
                ctx,
                phase,
                profile_name,
                reply.model_name,
                reply.usage,
                cost,
                elapsed,
                span_id,
                {"output": reply.output.model_dump(mode="json", by_alias=True)},
            )
            await self._audit_call(ctx, role, profile_name)
            self._record(base, "ok", reply.usage, elapsed)
            span.set_attribute("roottrail.model.outcome", "ok")
            span.set_attribute("roottrail.model.tokens_in", reply.usage.input_tokens)
            span.set_attribute("roottrail.model.tokens_out", reply.usage.output_tokens)
            return reply

    # -- guards ------------------------------------------------------------------------------

    async def _check_kill_switch(
        self, ctx: ModelCallContext, phase: TracePhase, role: TaskRole, profile_name: str
    ) -> None:
        try:
            self._kill_switch.check(None if ctx.service_id is GLOBAL_ONLY else ctx.service_id)
        except KillSwitchEngaged as engaged:
            _calls.add(1, {"role": role.value, "profile": profile_name, "outcome": "halted"})
            try:
                await self._trace.step(
                    TraceStepDraft(
                        investigation_id=ctx.investigation_id,
                        phase=phase,
                        type=TraceStepType.KILL_SWITCH,
                        actor=ACTOR,
                        model_profile=profile_name,
                        content={"event": "MODEL_CALL_REFUSED", "reason": engaged.reason.value},
                    )
                )
            except Exception as exc:
                raise engaged from exc
            raise

    async def _assert_redacted(
        self,
        ctx: ModelCallContext,
        phase: TracePhase,
        role: TaskRole,
        profile_name: str,
        prompt: Prompt,
    ) -> None:
        findings = [*self._scanner.find(prompt.system), *self._scanner.find(prompt.user)]
        if not findings:
            return
        kinds = sorted({f.kind.value for f in findings})
        _calls.add(1, {"role": role.value, "profile": profile_name, "outcome": "unredacted"})
        await self._error_step(
            ctx,
            phase,
            profile_name,
            {
                "event": "PROMPT_NOT_REDACTED",
                "kinds": kinds,
                "rules": sorted({f.rule_id for f in findings}),
                "promptTemplateId": prompt.template_id,
                "detail": "prompt withheld; nothing sent to the model",
            },
        )
        raise UnredactedPromptError(kinds)

    async def _reserve(
        self,
        ctx: ModelCallContext,
        phase: TracePhase,
        role: TaskRole,
        profile_name: str,
        prompt: Prompt,
    ) -> tuple[TokenReservation, timedelta]:
        profile = self._inner.settings.profiles[profile_name]
        ledger = ctx.ledger
        prompt_tokens = self._count_tokens(prompt)
        try:
            timeout = ledger.call_timeout(phase, timedelta(seconds=profile.timeout_seconds))
            wanted = self._inner.effective_max_tokens(role, ctx.service_key)
            if wanted is None:
                wanted = max(1, ledger.tokens_available(phase) - prompt_tokens)
            reservation = ledger.reserve_tokens(phase, prompt_tokens, wanted)
        except BudgetExhausted as exhausted:
            _calls.add(1, {"role": role.value, "profile": profile_name, "outcome": "budget"})
            await self._trace.step(
                TraceStepDraft(
                    investigation_id=ctx.investigation_id,
                    phase=phase,
                    type=TraceStepType.BUDGET_EVENT,
                    actor=ACTOR,
                    model_profile=profile_name,
                    content={
                        "event": "BUDGET_EXHAUSTED",
                        "limit": exhausted.limit.value,
                        "promptEstimate": prompt_tokens,
                    },
                )
            )
            raise
        return reservation, timeout

    # -- recording ---------------------------------------------------------------------------

    def _settle(
        self,
        ctx: ModelCallContext,
        reservation: TokenReservation,
        profile_name: str,
        usage: TokenUsage,
    ) -> Decimal:
        profile = self._inner.settings.profiles[profile_name]
        cost = Decimal(str(profile.cost_units(usage.total_tokens)))
        ctx.ledger.settle(
            reservation,
            tokens_in=usage.input_tokens,
            tokens_out=usage.output_tokens,
            cost_units=cost,
        )
        return cost

    async def _response_step(
        self,
        ctx: ModelCallContext,
        phase: TracePhase,
        profile_name: str,
        model_name: str,
        usage: TokenUsage,
        cost: Decimal,
        elapsed_s: float,
        span_id: str,
        content: dict[str, Any],
    ) -> None:
        await self._trace.step(
            TraceStepDraft(
                investigation_id=ctx.investigation_id,
                phase=phase,
                type=TraceStepType.MODEL_RESPONSE,
                actor=ACTOR,
                model_profile=profile_name,
                model_name=model_name,
                tokens_in=usage.input_tokens,
                tokens_out=usage.output_tokens,
                cost_units=cost,
                duration_ms=int(elapsed_s * 1000),
                otel_span_id=span_id,
                content=content,
            )
        )

    async def _error_step(
        self,
        ctx: ModelCallContext,
        phase: TracePhase,
        profile_name: str,
        content: dict[str, Any],
        *,
        duration_s: float | None = None,
    ) -> None:
        await self._trace.step(
            TraceStepDraft(
                investigation_id=ctx.investigation_id,
                phase=phase,
                type=TraceStepType.ERROR,
                actor=ACTOR,
                model_profile=profile_name,
                duration_ms=None if duration_s is None else int(duration_s * 1000),
                content=content,
            )
        )

    async def _audit_call(self, ctx: ModelCallContext, role: TaskRole, profile_name: str) -> None:
        await self._trace.audit(
            AuditEvents.external_call(
                ExternalCallAudit(
                    connector="model",
                    operation=f"chat.completions:{role.value}",
                    data_source=profile_name,
                ),
                investigation_id=ctx.investigation_id,
            )
        )

    @staticmethod
    def _record(attrs: dict[str, str], outcome: str, usage: TokenUsage, elapsed: float) -> None:
        labels = {**attrs, "outcome": outcome}
        _calls.add(1, labels)
        _duration.record(elapsed, labels)
        if usage.input_tokens:
            _tokens.add(usage.input_tokens, {**attrs, "kind": "prompt"})
        if usage.output_tokens:
            _tokens.add(usage.output_tokens, {**attrs, "kind": "completion"})


def _schema_id(output_type: type[BaseModel]) -> str:
    schema_id = output_type.model_json_schema().get("$id")
    return schema_id if isinstance(schema_id, str) else output_type.__name__
