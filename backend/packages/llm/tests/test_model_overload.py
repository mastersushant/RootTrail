"""T065a (gateway side): the model endpoint saturated, refusing or slow.

Every overload shape surfaces as ``ModelUnavailable`` (never a hang, never a generic error), a
``Retry-After`` is honoured only while it fits in the phase's time, and nothing is retried beyond
that. Bounded backoff without ``Retry-After`` is the pipeline's job (``ModelCaller``), see
``investigation/tests/pipeline/test_model_unavailable.py``.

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
from roottrail_domain.model import BudgetLimits, TracePhase, TraceStepType
from roottrail_llm.errors import ModelUnavailable
from roottrail_llm.gateway import GuardedModelGateway, ModelCallContext, ModelGateway
from roottrail_llm.messages import Prompt
from roottrail_llm.profiles import ModelProfilesSettings, TaskRole
from roottrail_safety.budget import BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
INVESTIGATION = uuid.uuid4()
PROMPT = Prompt(template_id="analyst@1a2b3c", system="You are the analyst.", user="E1: ok")


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"$id": "roottrail/test/v1"})
    claim: str


SETTINGS: dict[str, Any] = {
    "profiles": {
        "large": {"base-url": "http://10.0.0.5:8000/v1", "model": "open-large", "max-tokens": 512},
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

OK = {
    "id": "c",
    "object": "chat.completion",
    "created": 1,
    "model": "open-large",
    "choices": [
        {
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": json.dumps({"claim": "x"})},
        }
    ],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}

Reply = httpx2.Response | Exception


class Overload:
    def __init__(self, *replies: Reply) -> None:
        self.clock = FixedClock(NOW)
        self.replies = list(replies)
        self.requests: list[httpx2.Request] = []
        self.sleeps: list[float] = []
        http = httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))
        settings = ModelProfilesSettings.model_validate(SETTINGS)
        inner = ModelGateway.from_settings(settings, resolver=lambda _h: [], http_client=http)
        state = KillSwitchState(self.clock)
        state.apply_snapshot({})
        redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
        self.trace = InMemoryTraceWriter(redactor, now=self.clock.now)
        self.ledger = BudgetLedger(
            BudgetLimits(wall_clock_s=600, max_tokens=30_000, max_tool_calls=20, max_rounds=3),
            BudgetSettings(),
            self.clock,
        )
        self.gateway = GuardedModelGateway(
            inner,
            kill_switch=KillSwitchGuard(state),
            trace_writer=self.trace,
            scanner=redactor,
            sleep=self._sleep,
        )

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.advance(timedelta(seconds=seconds))

    async def chat(self) -> Verdict:
        ctx = ModelCallContext(
            investigation_id=INVESTIGATION,
            ledger=self.ledger,
            service_id=uuid.uuid4(),
            phase=TracePhase.HYPOTHESIZE,
        )
        reply = await self.gateway.chat(ctx, TaskRole.ANALYST, PROMPT, Verdict)
        return reply.output

    def errors(self) -> list[dict[str, Any]]:
        return [
            dict(s.content)
            for s in self.trace.steps(INVESTIGATION)
            if s.type is TraceStepType.ERROR
        ]


@pytest.mark.parametrize("status", [429, 503])
async def test_busy_with_retry_after_is_retried_and_succeeds(status: int) -> None:
    h = Overload(
        httpx2.Response(status, headers={"retry-after": "3"}, json={}),
        httpx2.Response(status, headers={"retry-after": "1"}, json={}),
        httpx2.Response(200, json=OK),
    )
    assert (await h.chat()).claim == "x"
    assert h.sleeps == [3.0, 1.0]
    assert len(h.requests) == 3
    assert h.ledger.tokens_booked == 0


async def test_retries_stop_at_the_retry_limit() -> None:
    h = Overload(*[httpx2.Response(503, headers={"retry-after": "1"}, json={}) for _ in range(5)])
    with pytest.raises(ModelUnavailable) as caught:
        await h.chat()
    assert caught.value.status_code == 503
    assert len(h.requests) == 3  # one call + max_retries=2
    assert h.ledger.tokens_booked == 0


async def test_retry_after_longer_than_the_time_left_is_not_waited() -> None:
    h = Overload(httpx2.Response(429, headers={"retry-after": "3600"}, json={}))
    with pytest.raises(ModelUnavailable) as caught:
        await h.chat()
    assert caught.value.retry_after_s == 3600.0
    assert h.sleeps == []
    assert len(h.requests) == 1


async def test_busy_without_retry_after_raises_model_unavailable_at_once() -> None:
    h = Overload(httpx2.Response(503, json={}), httpx2.Response(200, json=OK))
    with pytest.raises(ModelUnavailable) as caught:
        await h.chat()
    assert caught.value.retry_after_s is None
    assert len(h.requests) == 1
    assert h.errors(), "the failed call is traced"


async def test_connection_refused_is_model_unavailable() -> None:
    h = Overload(httpx2.ConnectError("connection refused"), httpx2.Response(200, json=OK))
    with pytest.raises(ModelUnavailable):
        await h.chat()
    assert h.ledger.tokens_booked == 0


async def test_slow_response_timeout_is_model_unavailable() -> None:
    h = Overload(httpx2.ReadTimeout("read timed out"), httpx2.Response(200, json=OK))
    with pytest.raises(ModelUnavailable):
        await h.chat()
    assert h.ledger.tokens_booked == 0
    assert h.ledger.tokens_used == 0
