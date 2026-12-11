"""One model call of a phase: overload retries, the single validation retry, soft failure.

* Model unavailable or overloaded (429/503, connection refused, timeout; ``ModelUnavailable``):
  the gateway already honours a ``Retry-After`` that fits the phase's time; on top of that this
  caller retries with bounded exponential backoff, but only while the phase's remaining wall-clock
  budget still fits the wait plus a minimal call (T065a). When it gives up it raises
  ``ModelUnavailableError`` (``exhausted=WALL_CLOCK`` when the phase's time ran out), which the
  orchestrator turns into ``FAILED`` with reason ``MODEL_UNAVAILABLE`` (or the deadline path in
  VERIFY).
* Invalid output (schema validation in the gateway, or the deterministic checks of
  ``schemas.models``): retried once with the validation error appended, inside the data channel
  (it may echo model text); a second invalid reply raises ``ModelPhaseFailed`` and the phase
  fails soft (contracts/agent-structured-outputs.md).
* ``BudgetExhausted`` and ``KillSwitchEngaged`` propagate unchanged.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta

from pydantic import BaseModel

from roottrail_domain.model import ExhaustedLimit, TracePhase
from roottrail_investigation.pipeline.ports import ChatGateway
from roottrail_investigation.pipeline.prompt_envelope import PromptTemplate
from roottrail_investigation.pipeline.run_context import RunContext
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_llm.errors import ModelCallFailed, ModelOutputInvalid, ModelUnavailable
from roottrail_llm.gateway import UnredactedPromptError
from roottrail_llm.messages import ModelReply, Prompt
from roottrail_llm.profiles import TaskRole
from roottrail_safety.budget import BudgetExhausted

__all__ = ["ModelCaller", "ModelPhaseFailed", "ModelUnavailableError", "Sleep"]

type Sleep = Callable[[float], Awaitable[None]]


class ModelUnavailableError(Exception):
    """The model stayed unavailable (or failed non-retryably) within the phase's time."""

    def __init__(self, reason: str, *, exhausted: ExhaustedLimit | None, attempts: int) -> None:
        super().__init__(f"{reason} after {attempts} attempt(s)")
        self.reason = reason
        self.exhausted = exhausted
        self.attempts = attempts


class ModelPhaseFailed(Exception):  # noqa: N818 - a soft phase failure, not a crash
    """The phase gets no usable output (invalid twice, or the prompt was withheld)."""

    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


class ModelCaller:
    def __init__(
        self, gateway: ChatGateway, settings: PipelineSettings, sleep: Sleep = asyncio.sleep
    ) -> None:
        self._gateway = gateway
        self._settings = settings
        self._sleep = sleep

    async def call[T: BaseModel](
        self,
        run: RunContext,
        phase: TracePhase,
        role: TaskRole,
        template: PromptTemplate,
        sections: Sequence[str],
        output_type: type[T],
        check: Callable[[T], list[str]] | None = None,
        *,
        lenient_checks: bool = False,
    ) -> ModelReply[T]:
        """One phase call. ``lenient_checks``: a retry reply that parses but still fails the
        deterministic checks is returned anyway (the caller cleans it, e.g. RANK drops
        unresolvable citations) instead of failing the phase."""
        prompt = run.envelope.prompt(template, sections)
        reply, problem = await self._attempt_checked(run, phase, role, prompt, output_type, check)
        if reply is not None and problem is None:
            return reply
        await run.note(phase, {"event": "OUTPUT_INVALID_RETRY", "role": role.value})
        feedback = run.envelope.block(
            "EVIDENCE",
            {"id": "VALIDATION", "source": "validator", "status": "ERROR"},
            run.redact((problem or "invalid")[:1500]),
        )
        retry = run.envelope.prompt(
            template,
            [
                *sections,
                "Your previous reply was rejected by the validator. Reply again, fixing the"
                " problems listed in the VALIDATION block.",
                feedback,
            ],
        )
        second, problem = await self._attempt_checked(run, phase, role, retry, output_type, check)
        if second is not None and (problem is None or lenient_checks):
            return second
        await run.note(phase, {"event": "OUTPUT_INVALID", "role": role.value})
        raise ModelPhaseFailed(f"{role.value}: output invalid after one retry")

    async def _attempt_checked[T: BaseModel](
        self,
        run: RunContext,
        phase: TracePhase,
        role: TaskRole,
        prompt: Prompt,
        output_type: type[T],
        check: Callable[[T], list[str]] | None,
    ) -> tuple[ModelReply[T] | None, str | None]:
        """(reply or ``None`` if it did not parse, the problem or ``None`` if valid)."""
        try:
            reply = await self._available(run, phase, role, prompt, output_type)
        except ModelOutputInvalid as exc:
            return None, exc.validation_error
        except UnredactedPromptError as exc:
            raise ModelPhaseFailed(
                f"{role.value}: prompt withheld ({', '.join(exc.kinds)})"
            ) from None
        problems = check(reply.output) if check is not None else []
        return reply, ("; ".join(problems) if problems else None)

    async def _available[T: BaseModel](
        self,
        run: RunContext,
        phase: TracePhase,
        role: TaskRole,
        prompt: Prompt,
        output_type: type[T],
    ) -> ModelReply[T]:
        attempt = 0
        while True:
            run.cancel.raise_if_cancelled()
            attempt += 1
            try:
                return await self._gateway.chat(run.model_ctx(phase), role, prompt, output_type)
            except ModelCallFailed:
                raise ModelUnavailableError(
                    "MODEL_CALL_FAILED", exhausted=None, attempts=attempt
                ) from None
            except ModelUnavailable as exc:
                wait = await self._backoff(run, phase, exc, attempt)
                if wait is None:
                    raise ModelUnavailableError(
                        "MODEL_UNAVAILABLE",
                        exhausted=ExhaustedLimit.WALL_CLOCK
                        if self._out_of_time(run, phase)
                        else None,
                        attempts=attempt,
                    ) from None
                await self._sleep(wait)

    def _out_of_time(self, run: RunContext, phase: TracePhase) -> bool:
        try:
            left = run.ledger.remaining(phase)
        except BudgetExhausted:
            return True
        return left <= timedelta(seconds=self._settings.min_call_seconds)

    async def _backoff(
        self, run: RunContext, phase: TracePhase, exc: ModelUnavailable, attempt: int
    ) -> float | None:
        if attempt >= self._settings.model_max_attempts or self._out_of_time(run, phase):
            return None
        backoff = min(
            self._settings.model_backoff_max_s,
            self._settings.model_backoff_initial_s * (2 ** (attempt - 1)),
        )
        wait = max(backoff, exc.retry_after_s or 0.0)
        left = run.time_left(phase).total_seconds() - self._settings.min_call_seconds
        if left <= 0:
            return None
        wait = min(wait, left)
        await run.note(
            phase,
            {
                "event": "MODEL_RETRY_BACKOFF",
                "attempt": attempt,
                "waitS": round(wait, 3),
                "statusCode": exc.status_code,
            },
        )
        return wait
