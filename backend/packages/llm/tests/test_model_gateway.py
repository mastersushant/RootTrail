"""ModelGateway against a fake platform vLLM (T046).

openai 3.x (and so Pydantic AI's OpenAI model) sends requests through ``httpx2``, which respx does
not patch, so the fake vLLM is an ``httpx2.MockTransport`` handler injected as the client's
transport: no real model call and no network.
"""

import json
from collections.abc import Callable
from typing import Annotated, Any

import httpx2
import pytest
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from roottrail_llm.errors import ModelCallFailed, ModelOutputInvalid, ModelUnavailable
from roottrail_llm.gateway import ModelGateway, clamp_max_tokens
from roottrail_llm.messages import Prompt
from roottrail_llm.profiles import (
    DisallowedModelEndpointError,
    ModelProfilesSettings,
    TaskRole,
)

BASE_LARGE = "http://10.20.0.5:8000/v1"
BASE_SMALL = "http://10.20.0.6:8000/v1"
BASE_EMBED = "http://10.20.0.7:8000/v1"


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tool: str
    args: dict[str, object]


class QueryPlan(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, json_schema_extra={"$id": "roottrail/query-plan/v1"}
    )
    done: bool
    intents: Annotated[list[Intent], Field(max_length=8)]
    note: str | SkipJsonSchema[None] = None


PLAN_JSON = {"done": False, "intents": [{"tool": "logs.search", "args": {"q": "x"}}]}


def settings_dict(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "profiles": {
            "large-reasoner": {
                "base-url": BASE_LARGE,
                "model": "open-large",
                "temperature": 0.1,
                "max-tokens": 4096,
                "api-key": "large-key",
            },
            "small-fast": {
                "base-url": BASE_SMALL,
                "model": "open-small",
                "temperature": 0.0,
                "api-key": "small-key",
            },
            "embedder": {"base-url": BASE_EMBED, "model": "open-embed", "dimensions": 4},
        },
        "routes": {
            "planner": "small-fast",
            "analyst": "large-reasoner",
            "verifier": "large-reasoner",
            "summarizer": "small-fast",
            "embedding": "embedder",
        },
    }
    data.update(overrides)
    return data


def completion(
    content: str, *, prompt_tokens: int = 120, completion_tokens: int = 30
) -> dict[str, Any]:
    return {
        "id": "cmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": "open-served",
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


class FakeVllm:
    """Records requests and answers with queued responses."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.responses: list[httpx2.Response | Exception] = []

    def reply(self, response: httpx2.Response | Exception) -> None:
        self.responses.append(response)

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        item = self.responses.pop(0) if self.responses else httpx2.Response(500)
        if isinstance(item, Exception):
            raise item
        return item

    def body(self, index: int = -1) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self.requests[index].content)
        return loaded


@pytest.fixture
def vllm() -> FakeVllm:
    return FakeVllm()


@pytest.fixture
def make_gateway(vllm: FakeVllm) -> Callable[..., ModelGateway]:
    def _make(**overrides: Any) -> ModelGateway:
        settings = ModelProfilesSettings.model_validate(settings_dict(**overrides))
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(vllm.handler))
        return ModelGateway.from_settings(settings, resolver=no_dns, http_client=client)

    return _make


def no_dns(host: str) -> list[str]:
    raise AssertionError(f"unexpected DNS lookup for {host}")


PROMPT = Prompt(template_id="plan@abc123", system="You plan queries.", user="<<<EVIDENCE>>>")


# --- startup CIDR check ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url",
    [
        "https://api.openai.com/v1",
        "http://8.8.8.8:8000/v1",
        "http://[2001:4860:4860::8888]/v1",
        "ftp://10.0.0.1/v1",
        "http://user:pw@10.0.0.1/v1",
    ],
)
def test_base_url_outside_allowed_cidrs_rejected_at_startup(base_url: str) -> None:
    data = settings_dict()
    data["profiles"]["large-reasoner"]["base-url"] = base_url
    settings = ModelProfilesSettings.model_validate(data)
    with pytest.raises(DisallowedModelEndpointError):
        ModelGateway.from_settings(settings, resolver=lambda _host: ["8.8.8.8"])


def test_host_name_resolving_outside_cidrs_rejected() -> None:
    data = settings_dict()
    data["profiles"]["small-fast"]["base-url"] = "http://vllm-small:8000/v1"
    settings = ModelProfilesSettings.model_validate(data)
    with pytest.raises(DisallowedModelEndpointError, match="vllm-small"):
        ModelGateway.from_settings(settings, resolver=lambda _host: ["10.1.1.1", "52.1.1.1"])


def test_unresolvable_host_rejected() -> None:
    data = settings_dict()
    data["profiles"]["small-fast"]["base-url"] = "http://vllm-small:8000/v1"
    settings = ModelProfilesSettings.model_validate(data)

    def fail(host: str) -> list[str]:
        raise OSError(host)

    with pytest.raises(DisallowedModelEndpointError, match="does not resolve"):
        ModelGateway.from_settings(settings, resolver=fail)


def test_in_cluster_host_name_accepted() -> None:
    data = settings_dict()
    data["profiles"]["small-fast"]["base-url"] = "http://vllm-small.platform.svc:8000/v1"
    settings = ModelProfilesSettings.model_validate(data)
    gateway = ModelGateway.from_settings(settings, resolver=lambda _host: ["10.96.4.20"])
    assert gateway.profile_for(TaskRole.PLANNER)[0] == "small-fast"


def test_loopback_only_when_configured() -> None:
    data = settings_dict()
    data["profiles"]["small-fast"]["base-url"] = "http://127.0.0.1:8000/v1"
    with pytest.raises(DisallowedModelEndpointError):
        ModelGateway.from_settings(ModelProfilesSettings.model_validate(data), resolver=no_dns)
    data["allowed-cidrs"] = ["10.0.0.0/8", "127.0.0.0/8"]
    ModelGateway.from_settings(ModelProfilesSettings.model_validate(data), resolver=no_dns)


# --- structured output, tool execution off -----------------------------------------------------


async def test_json_schema_guided_decoding_sent_and_no_tools(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    vllm.reply(httpx2.Response(200, json=completion(json.dumps(PLAN_JSON))))
    reply = await make_gateway().chat(TaskRole.PLANNER, PROMPT, QueryPlan)

    assert reply.output == QueryPlan.model_validate(PLAN_JSON)
    body = vllm.body()
    assert "tools" not in body
    assert "tool_choice" not in body
    assert "functions" not in body
    response_format = body["response_format"]
    assert response_format["type"] == "json_schema"
    schema = response_format["json_schema"]["schema"]
    assert schema["$id"] == "roottrail/query-plan/v1"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["done", "intents"]
    assert schema["properties"]["intents"]["maxItems"] == 8
    assert body["messages"] == [
        {"role": "system", "content": PROMPT.system},
        {"role": "user", "content": PROMPT.user},
    ]
    assert body["model"] == "open-small"
    assert body["temperature"] == 0.0


async def test_reply_carries_usage_profile_and_model(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    vllm.reply(httpx2.Response(200, json=completion(json.dumps(PLAN_JSON))))
    reply = await make_gateway().chat(TaskRole.ANALYST, PROMPT, QueryPlan)

    assert reply.usage.input_tokens == 120
    assert reply.usage.output_tokens == 30
    assert reply.usage.total_tokens == 150
    assert reply.profile == "large-reasoner"
    assert reply.model_name == "open-served"
    assert vllm.requests[0].url == httpx2.URL(f"{BASE_LARGE}/chat/completions")


async def test_per_role_and_per_profile_api_keys(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    gateway = make_gateway(**{"role-api-keys": {"verifier": "verifier-key"}})
    for role in (TaskRole.ANALYST, TaskRole.VERIFIER, TaskRole.PLANNER):
        vllm.reply(httpx2.Response(200, json=completion(json.dumps(PLAN_JSON))))
        await gateway.chat(role, PROMPT, QueryPlan)
    keys = [r.headers["authorization"] for r in vllm.requests]
    assert keys == ["Bearer large-key", "Bearer verifier-key", "Bearer small-key"]


async def test_per_service_override_routes_to_other_profile(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    gateway = make_gateway(**{"per-service-overrides": {"checkout": {"verifier": "small-fast"}}})
    vllm.reply(httpx2.Response(200, json=completion(json.dumps(PLAN_JSON))))
    reply = await gateway.chat(TaskRole.VERIFIER, PROMPT, QueryPlan, service_key="checkout")
    assert reply.profile == "small-fast"
    assert gateway.profile_for(TaskRole.VERIFIER, "payments")[0] == "large-reasoner"


# --- max_tokens clamp ---------------------------------------------------------------------------


async def test_max_tokens_clamped_to_caller_budget(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    vllm.reply(httpx2.Response(200, json=completion(json.dumps(PLAN_JSON))))
    reply = await make_gateway().chat(TaskRole.ANALYST, PROMPT, QueryPlan, max_tokens=700)
    body = vllm.body()
    # `max_tokens` (vLLM and Ollama honour it; Ollama ignores `max_completion_tokens`, T098).
    assert body["max_tokens"] == 700
    assert "max_completion_tokens" not in body
    assert reply.max_tokens == 700


async def test_max_tokens_never_above_profile_limit(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    vllm.reply(httpx2.Response(200, json=completion(json.dumps(PLAN_JSON))))
    await make_gateway().chat(TaskRole.ANALYST, PROMPT, QueryPlan, max_tokens=100_000)
    assert vllm.body()["max_tokens"] == 4096


# --- reasoning ("thinking") ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reasoning", "effort"),
    [("off", "none"), ("on", "medium"), ("default", None), (None, None)],
)
async def test_reasoning_setting_sends_reasoning_effort(
    vllm: FakeVllm,
    make_gateway: Callable[..., ModelGateway],
    reasoning: str | None,
    effort: str | None,
) -> None:
    """`reasoning: off` sends `reasoning_effort: "none"` (honoured by vLLM and by Ollama's
    OpenAI-compatible API, which ignores `think`/`chat_template_kwargs` there; T098)."""
    data = settings_dict()
    if reasoning is not None:
        data["profiles"]["small-fast"]["reasoning"] = reasoning
    vllm.reply(httpx2.Response(200, json=completion(json.dumps(PLAN_JSON))))
    await make_gateway(**data).chat(TaskRole.PLANNER, PROMPT, QueryPlan)
    body = vllm.body()
    assert body.get("reasoning_effort") == effort
    assert "think" not in body
    assert body["temperature"] == 0.0  # sampling settings are still sent


def test_reasoning_setting_is_validated() -> None:
    data = settings_dict()
    data["profiles"]["small-fast"]["reasoning"] = "maybe"
    with pytest.raises(ValueError, match="reasoning"):
        ModelProfilesSettings.model_validate(data)


def test_clamp_max_tokens() -> None:
    assert clamp_max_tokens(None, None) is None
    assert clamp_max_tokens(4096, None) == 4096
    assert clamp_max_tokens(None, 50) == 50
    assert clamp_max_tokens(4096, 0) == 1


# --- failures -----------------------------------------------------------------------------------


async def test_invalid_output_is_not_retried_and_reports_usage(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    vllm.reply(httpx2.Response(200, json=completion('{"done": "maybe"}', prompt_tokens=90)))
    with pytest.raises(ModelOutputInvalid) as caught:
        await make_gateway().chat(TaskRole.PLANNER, PROMPT, QueryPlan)
    assert len(vllm.requests) == 1
    assert caught.value.usage.input_tokens == 90
    assert "done" in caught.value.validation_error
    assert '"maybe"' not in str(caught.value)


@pytest.mark.parametrize(("status", "retry_after"), [(429, "7"), (503, None)])
async def test_busy_server_maps_to_retryable_model_unavailable(
    vllm: FakeVllm,
    make_gateway: Callable[..., ModelGateway],
    status: int,
    retry_after: str | None,
) -> None:
    headers = {"retry-after": retry_after} if retry_after else {}
    vllm.reply(httpx2.Response(status, headers=headers, json={"error": {"message": "busy"}}))
    with pytest.raises(ModelUnavailable) as caught:
        await make_gateway().chat(TaskRole.PLANNER, PROMPT, QueryPlan)
    assert caught.value.status_code == status
    assert caught.value.retry_after_s == (7.0 if retry_after else None)
    assert len(vllm.requests) == 1  # SDK retries are off; the guarded gateway decides


async def test_connection_error_maps_to_model_unavailable(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    vllm.reply(httpx2.ConnectError("refused"))
    with pytest.raises(ModelUnavailable) as caught:
        await make_gateway().chat(TaskRole.PLANNER, PROMPT, QueryPlan)
    assert caught.value.status_code is None


async def test_client_error_is_not_retryable(
    vllm: FakeVllm, make_gateway: Callable[..., ModelGateway]
) -> None:
    vllm.reply(httpx2.Response(400, json={"error": {"message": "bad schema"}}))
    with pytest.raises(ModelCallFailed) as caught:
        await make_gateway().chat(TaskRole.PLANNER, PROMPT, QueryPlan)
    assert caught.value.status_code == 400


async def test_embedding_role_is_not_a_chat_role(make_gateway: Callable[..., ModelGateway]) -> None:
    with pytest.raises(ValueError, match="not a chat role"):
        await make_gateway().chat(TaskRole.EMBEDDING, PROMPT, QueryPlan)
