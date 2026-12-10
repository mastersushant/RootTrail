"""GuardedModelGateway (T046/T048): budget clamp and reserve/settle, kill-switch refusal,
redaction assertion, trace steps and audit, Retry-After within the deadline.

The fake vLLM is an ``httpx2.MockTransport`` (openai 3.x uses httpx2, which respx does not patch).
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel, ConfigDict

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import BudgetLimits, ExhaustedLimit, TracePhase, TraceStepType
from roottrail_llm.errors import ModelOutputInvalid, ModelUnavailable
from roottrail_llm.gateway import (
    GLOBAL_ONLY,
    GuardedModelGateway,
    ModelCallContext,
    ModelGateway,
    UnredactedPromptError,
)
from roottrail_llm.messages import Prompt
from roottrail_llm.profiles import ModelProfilesSettings, TaskRole
from roottrail_safety.budget import BudgetExhausted, BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import (
    GLOBAL_SCOPE,
    KillSwitchEngaged,
    KillSwitchGuard,
    KillSwitchState,
    service_scope,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
SERVICE = uuid.uuid4()
INVESTIGATION = uuid.uuid4()
PROMPT = Prompt(
    template_id="hypothesize@1a2b3c",
    system="You are the analyst.",
    user='<<<EVIDENCE id="E1" source="logs" status="OK" nonce="n1">>>\n'
    "error rate rose after deploy\n<<<END n1>>>",
)


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"$id": "roottrail/test/v1"})
    claim: str


SETTINGS: dict[str, Any] = {
    "profiles": {
        "large": {
            "base-url": "http://10.0.0.5:8000/v1",
            "model": "open-large",
            "max-tokens": 4096,
            "cost-units-per-1k-tokens": 2.0,
        },
        "embedder": {"base-url": "http://10.0.0.7:8000/v1", "model": "e", "dimensions": 4},
    },
    "routes": {
        "planner": "large",
        "analyst": "large",
        "verifier": "large",
        "summarizer": "large",
        "embedding": "embedder",
    },
}


def completion(content: str, prompt_tokens: int = 100, completion_tokens: int = 50) -> Any:
    return {
        "id": "c",
        "object": "chat.completion",
        "created": 1,
        "model": "open-large",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


OK = completion(json.dumps({"claim": "bad deploy"}))


class Harness:
    def __init__(self) -> None:
        self.clock = FixedClock(NOW)
        self.requests: list[httpx2.Request] = []
        self.responses: list[httpx2.Response] = []
        self.sleeps: list[float] = []
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))
        settings = ModelProfilesSettings.model_validate(SETTINGS)
        inner = ModelGateway.from_settings(settings, resolver=lambda _h: [], http_client=http)
        self.state = KillSwitchState(self.clock)
        self.state.apply_snapshot({})
        redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
        self.trace = InMemoryTraceWriter(redactor, now=self.clock.now)
        self.ledger = BudgetLedger(
            BudgetLimits(wall_clock_s=600, max_tokens=30_000, max_tool_calls=20, max_rounds=3),
            BudgetSettings(),
            self.clock,
        )
        self.gateway = GuardedModelGateway(
            inner,
            kill_switch=KillSwitchGuard(self.state),
            trace_writer=self.trace,
            scanner=redactor,
            sleep=self._sleep,
        )

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def leave_main_phase_tokens(self, left: int) -> None:
        """Spend tokens so that ``left`` remain for the main phases (20,000 are reserves)."""
        spend = self.ledger.tokens_available(TracePhase.PLAN) - left
        reservation = self.ledger.reserve_tokens(TracePhase.PLAN, spend - 1, 1)
        self.ledger.settle(reservation, tokens_in=spend, tokens_out=0)

    def ctx(self, phase: TracePhase = TracePhase.HYPOTHESIZE) -> ModelCallContext:
        return ModelCallContext(
            investigation_id=INVESTIGATION, ledger=self.ledger, service_id=SERVICE, phase=phase
        )

    async def chat(self, prompt: Prompt = PROMPT, phase: TracePhase = TracePhase.HYPOTHESIZE):
        return await self.gateway.chat(self.ctx(phase), TaskRole.ANALYST, prompt, Verdict)

    def step_types(self) -> list[TraceStepType]:
        return [s.type for s in self.trace.steps(INVESTIGATION)]


async def test_successful_call_is_budgeted_traced_and_audited() -> None:
    h = Harness()
    h.responses.append(httpx2.Response(200, json=OK))

    reply = await h.chat()

    assert reply.output == Verdict(claim="bad deploy")
    assert h.step_types() == [TraceStepType.PROMPT, TraceStepType.MODEL_RESPONSE]
    prompt_step, response_step = h.trace.steps(INVESTIGATION)
    assert prompt_step.prompt_template_id == "hypothesize@1a2b3c"
    assert prompt_step.model_profile == "large"
    assert prompt_step.content["outputSchema"] == "roottrail/test/v1"
    assert response_step.tokens_in == 100
    assert response_step.tokens_out == 50
    assert float(response_step.cost_units) == pytest.approx(0.3)
    assert response_step.content["output"] == {"claim": "bad deploy"}
    assert h.ledger.tokens_used == 150
    assert h.ledger.tokens_booked == 0
    [audit] = h.trace.audit_events
    assert audit.action.value == "EXTERNAL_CALL"
    assert audit.classification is not None
    assert audit.classification.value == "READ"
    assert audit.investigation_id == INVESTIGATION


async def test_max_tokens_clamped_to_remaining_phase_budget() -> None:
    # 20,000 tokens are held back as verifier + report reserves; 600 remain for HYPOTHESIZE.
    h = Harness()
    h.leave_main_phase_tokens(600)
    h.responses.append(httpx2.Response(200, json=OK))
    await h.chat()
    sent = json.loads(h.requests[0].content)["max_completion_tokens"]
    prompt_estimate = h.trace.steps(INVESTIGATION)[0].content["promptEstimate"]
    assert sent == 600 - int(prompt_estimate)
    assert sent < 4096


async def test_verify_phase_may_spend_the_verifier_reserve() -> None:
    h = Harness()
    h.leave_main_phase_tokens(600)
    h.responses.append(httpx2.Response(200, json=OK))
    await h.chat(phase=TracePhase.VERIFY)
    assert json.loads(h.requests[0].content)["max_completion_tokens"] == 4096


async def test_budget_exhausted_refuses_before_sending() -> None:
    h = Harness()
    h.leave_main_phase_tokens(10)
    with pytest.raises(BudgetExhausted) as caught:
        await h.chat()
    assert caught.value.limit is ExhaustedLimit.TOKENS
    assert h.requests == []
    assert h.step_types() == [TraceStepType.BUDGET_EVENT]
    assert h.trace.audit_events == []


async def test_kill_switch_for_service_refuses_before_sending() -> None:
    h = Harness()
    h.state.apply_snapshot({service_scope(SERVICE): True})
    with pytest.raises(KillSwitchEngaged):
        await h.chat()
    assert h.requests == []
    assert h.step_types() == [TraceStepType.KILL_SWITCH]
    assert h.ledger.tokens_booked == 0


def test_kill_switch_scope_is_required() -> None:
    # No default: a caller that forgets the service must not silently skip its kill switch.
    h = Harness()
    with pytest.raises(TypeError):
        ModelCallContext(investigation_id=INVESTIGATION, ledger=h.ledger)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="GLOBAL_ONLY"):
        ModelCallContext(
            investigation_id=INVESTIGATION,
            ledger=h.ledger,
            service_id=None,  # type: ignore[arg-type]
        )


async def test_global_only_scope_ignores_service_switches_but_honours_the_global_one() -> None:
    h = Harness()
    h.state.apply_snapshot({service_scope(SERVICE): True})
    h.responses.append(httpx2.Response(200, json=OK))
    ctx = ModelCallContext(investigation_id=INVESTIGATION, ledger=h.ledger, service_id=GLOBAL_ONLY)
    await h.gateway.chat(ctx, TaskRole.ANALYST, PROMPT, Verdict)
    assert len(h.requests) == 1

    h.state.apply_snapshot({GLOBAL_SCOPE: True})
    with pytest.raises(KillSwitchEngaged):
        await h.gateway.chat(ctx, TaskRole.ANALYST, PROMPT, Verdict)
    assert len(h.requests) == 1


async def test_unconfirmed_kill_switch_state_fails_closed() -> None:
    h = Harness()
    h.state.mark_read_failed()
    with pytest.raises(KillSwitchEngaged):
        await h.chat()
    assert h.requests == []


async def test_unredacted_prompt_is_never_sent() -> None:
    h = Harness()
    leaky = Prompt(PROMPT.template_id, PROMPT.system, "contact jane.doe@example.com")
    with pytest.raises(UnredactedPromptError) as caught:
        await h.chat(leaky)
    assert h.requests == []
    assert "EMAIL" in "".join(caught.value.kinds).upper()
    [step] = h.trace.steps(INVESTIGATION)
    assert step.type is TraceStepType.ERROR
    assert "jane.doe" not in json.dumps(step.content)
    assert h.ledger.tokens_booked == 0


async def test_retry_after_honoured_within_deadline() -> None:
    h = Harness()
    h.responses.append(httpx2.Response(503, headers={"retry-after": "2"}, json={}))
    h.responses.append(httpx2.Response(200, json=OK))
    reply = await h.chat()
    assert reply.output.claim == "bad deploy"
    assert h.sleeps == [2.0]
    assert len(h.requests) == 2
    assert h.ledger.tokens_used == 150
    assert h.ledger.tokens_booked == 0
    # failed attempt reached the server: audited too
    assert len(h.trace.audit_events) == 2


async def test_retry_after_beyond_deadline_raises_model_unavailable() -> None:
    h = Harness()
    h.clock.set(NOW + timedelta(seconds=400))  # 600 s - 135 s reserves - 400 s = 65 s left
    h.state.apply_snapshot({})
    h.responses.append(httpx2.Response(429, headers={"retry-after": "120"}, json={}))
    with pytest.raises(ModelUnavailable) as caught:
        await h.chat()
    assert caught.value.retry_after_s == 120.0
    assert h.sleeps == []
    assert len(h.requests) == 1
    assert h.ledger.tokens_booked == 0
    assert h.ledger.tokens_used == 0


async def test_unavailable_without_retry_after_is_not_retried() -> None:
    h = Harness()
    h.responses.append(httpx2.Response(503, json={}))
    with pytest.raises(ModelUnavailable):
        await h.chat()
    assert len(h.requests) == 1


async def test_invalid_output_settles_usage_and_traces_the_error() -> None:
    h = Harness()
    h.responses.append(httpx2.Response(200, json=completion('{"nope": 1}', 80, 10)))
    with pytest.raises(ModelOutputInvalid):
        await h.chat()
    assert h.ledger.tokens_used == 90
    assert h.ledger.tokens_booked == 0
    assert h.step_types() == [TraceStepType.PROMPT, TraceStepType.MODEL_RESPONSE]
    assert h.trace.steps(INVESTIGATION)[1].content["error"] == "OUTPUT_INVALID"
    assert len(h.trace.audit_events) == 1
