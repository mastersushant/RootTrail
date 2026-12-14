"""T181/T181a units: the published tool list, the `roottrail.mcp.*` settings, the access-token
check of `OidcClient` and the ad-hoc trace routing (no database)."""

import logging
import time
import uuid
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from pydantic import AnyHttpUrl, SecretStr

from roottrail_app.config import Settings
from roottrail_app.config.security_settings import OidcSettings
from roottrail_app.mcp.server import tool_list
from roottrail_app.security.oidc import OidcClient, OidcError
from roottrail_app.testing.oidc_stub import (
    CLIENT_ID,
    CLIENT_SECRET,
    ISSUER,
    REDIRECT_URI,
    OidcStub,
    new_rsa_key,
)
from roottrail_app.workercall.adhoc_trace import AdHocTraceRouter, adhoc_call
from roottrail_domain.model import TracePhase, TraceStepType
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    AuditEventDraft,
    AuditEvents,
    ExternalCallAudit,
    InMemoryTraceWriter,
    TraceStepDraft,
)

CONTRACT_TOOLS = (
    "metrics.range_query",
    "metrics.instant_query",
    "logs.search",
    "k8s.events",
    "k8s.workload_state",
    "k8s.rollout_history",
    "git.recent_changes",
)


def test_tool_list_is_the_contract_with_a_target_argument() -> None:
    tools = tool_list()
    assert tuple(t.name for t in tools) == CONTRACT_TOOLS
    for tool in tools:
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert schema.get("additionalProperties") is False
        assert {"investigationId", "serviceKey"} <= schema["properties"].keys()
        # The tool's own arguments are camelCase (the input model's aliases).
        assert not any("_" in name for name in schema["properties"])


def test_mcp_settings_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    monkeypatch.setenv("ROOTTRAIL__MCP__AUDIENCES", '["roottrail-mcp", "account"]')
    monkeypatch.setenv("ROOTTRAIL__MCP__ADHOC_MAX_TOOL_CALLS", "5")
    monkeypatch.setenv("ROOTTRAIL__MCP__ADHOC_WINDOW", "PT10M")
    settings = Settings()  # pyright: ignore[reportCallIssue]
    assert settings.mcp.audiences == ("roottrail-mcp", "account")
    assert settings.mcp.adhoc_max_tool_calls == 5
    assert settings.mcp.adhoc_window == timedelta(minutes=10)


def test_defaults_are_the_contract_budget() -> None:
    mcp = Settings.model_fields["mcp"].default
    assert (mcp.adhoc_max_tool_calls, mcp.adhoc_window) == (20, timedelta(minutes=10))


# --- access tokens --------------------------------------------------------------------------


def oidc_client(stub: OidcStub) -> OidcClient:
    return OidcClient(
        OidcSettings(
            issuer=AnyHttpUrl(ISSUER),
            client_id=CLIENT_ID,
            client_secret=SecretStr(CLIENT_SECRET),
            redirect_uri=AnyHttpUrl(REDIRECT_URI),
        ),
        transport=stub.transport,
    )


async def test_access_token_claims_are_checked() -> None:
    stub = OidcStub()
    client = oidc_client(stub)
    try:
        claims = await client.validate_access_token(
            stub.id_token({"sub": "alice", "groups": ["ops"]}), audiences=frozenset()
        )
        assert (claims.subject, claims.groups_claim) == ("alice", ["ops"])
        other_aud = stub.id_token({"sub": "alice", "aud": ["account", "roottrail-mcp"]})
        accepted = await client.validate_access_token(
            other_aud, audiences=frozenset({"roottrail-mcp"})
        )
        assert accepted.subject == "alice"
        bad: list[dict[str, Any]] = [
            {"sub": "alice", "aud": "account"},  # not an accepted audience
            {"sub": "alice", "iss": "https://evil.test"},
            {"sub": "alice", "exp": 1_000_000},
            {"sub": ""},
        ]
        for claims_override in bad:
            with pytest.raises(OidcError):
                await client.validate_access_token(
                    stub.id_token(claims_override), audiences=frozenset()
                )
        with pytest.raises(OidcError):
            await client.validate_access_token("not.a.jwt", audiences=frozenset())
    finally:
        await client.aclose()


async def test_id_tokens_are_not_bearer_credentials() -> None:
    stub = OidcStub()
    client = oidc_client(stub)
    try:
        ok = stub.id_token({"sub": "alice", "typ": "Bearer"})
        assert (await client.validate_access_token(ok, audiences=frozenset())).subject == "alice"
        for claims in ({"sub": "alice", "typ": "ID"}, {"sub": "alice", "nonce": "n-123"}):
            with pytest.raises(OidcError):
                await client.validate_access_token(stub.id_token(claims), audiences=frozenset())
    finally:
        await client.aclose()


def jwks_fetches(stub: OidcStub) -> int:
    return sum(1 for r in stub.requests if r.url.path.endswith("/certs"))


async def test_jwks_is_refetched_only_for_an_unknown_kid_once_a_minute() -> None:
    stub = OidcStub()
    now = [time.time()]
    client = OidcClient(
        OidcSettings(
            issuer=AnyHttpUrl(ISSUER),
            client_id=CLIENT_ID,
            client_secret=SecretStr(CLIENT_SECRET),
            redirect_uri=AnyHttpUrl(REDIRECT_URI),
        ),
        transport=stub.transport,
        clock=lambda: now[0],
    )
    good = stub.id_token({"sub": "alice"})
    try:
        await client.validate_access_token(good, audiences=frozenset())
        assert jwks_fetches(stub) == 1
        # A forged token with the IdP's known kid never triggers a fetch, however often.
        forger = OidcStub(key=new_rsa_key(stub.key.kid or "stub-1"))
        for _ in range(5):
            with pytest.raises(OidcError):
                await client.validate_access_token(
                    forger.id_token({"sub": "mallory"}), audiences=frozenset()
                )
        assert jwks_fetches(stub) == 1
        # Unknown kids: no fetch within a minute of the last one, then at most one.
        stranger = OidcStub(key=new_rsa_key("unknown-kid"))
        with pytest.raises(OidcError):
            await client.validate_access_token(
                stranger.id_token({"sub": "mallory"}), audiences=frozenset()
            )
        assert jwks_fetches(stub) == 1
        now[0] += 61
        for _ in range(5):
            with pytest.raises(OidcError):
                await client.validate_access_token(
                    stranger.id_token({"sub": "mallory"}), audiences=frozenset()
                )
        assert jwks_fetches(stub) == 2
        # A real key rotation is picked up once the minute has passed.
        stub.key = new_rsa_key("stub-2")
        now[0] += 61
        rotated = stub.id_token({"sub": "alice"})
        assert (await client.validate_access_token(rotated, audiences=frozenset())).subject
        assert jwks_fetches(stub) == 3
    finally:
        await client.aclose()


# --- ad-hoc trace routing -------------------------------------------------------------------


def _step(investigation_id: uuid.UUID) -> TraceStepDraft:
    return TraceStepDraft(
        investigation_id=investigation_id,
        phase=TracePhase.CONTROL,
        type=TraceStepType.TOOL_CALL,
        actor="executor",
        content={"capability": "METRICS_INSTANT_QUERY"},
    )


def _audit(investigation_id: uuid.UUID) -> AuditEventDraft:
    return AuditEvents.external_call(
        ExternalCallAudit(connector="prometheus", operation="q", data_source="prom"),
        investigation_id=investigation_id,
    )


async def test_adhoc_calls_keep_out_of_investigation_traces() -> None:
    inner = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"k" * 32)))
    router = AdHocTraceRouter(inner)
    call_id, investigation_id = uuid.uuid4(), uuid.uuid4()

    with adhoc_call(call_id):
        step = await router.step(_step(call_id))
        await router.audit(_audit(call_id))
        # Another id inside the same context (an investigation) is stored as usual.
        await router.step(_step(investigation_id))
    assert step.seq == 1
    assert inner.steps(call_id) == []
    assert [e.investigation_id for e in inner.audit_events] == [None]
    assert len(inner.steps(investigation_id)) == 1

    # Outside the context nothing is rerouted.
    await router.audit(_audit(investigation_id))
    assert inner.audit_events[-1].investigation_id == investigation_id


# --- JWKS max age (security review L-R7b) ----------------------------------------------------


class FlakyIdp(httpx2.AsyncBaseTransport):
    """The stub IdP behind a switch: `down` answers every request with 503."""

    def __init__(self, stub: OidcStub) -> None:
        self._inner = stub.transport
        self.down = False
        self.failed: list[str] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if self.down:
            self.failed.append(request.url.path)
            return httpx2.Response(503)
        return await self._inner.handle_async_request(request)


def long_lived(stub: OidcStub, subject: str) -> str:
    """A token valid for a day, so the fake clock can move hours ahead."""
    return stub.id_token({"sub": subject, "exp": int(time.time()) + 86_400})


def clocked_client(transport: httpx2.AsyncBaseTransport, now: list[float]) -> OidcClient:
    return OidcClient(
        OidcSettings(
            issuer=AnyHttpUrl(ISSUER),
            client_id=CLIENT_ID,
            client_secret=SecretStr(CLIENT_SECRET),
            redirect_uri=AnyHttpUrl(REDIRECT_URI),
            jwks_max_age=timedelta(hours=1),
        ),
        transport=transport,
        clock=lambda: now[0],
    )


async def test_a_key_revoked_without_a_new_kid_is_dropped_after_the_max_age() -> None:
    stub = OidcStub()
    now = [time.time()]
    client = clocked_client(stub.transport, now)
    leaked = long_lived(stub, "alice")  # signed with the key the IdP will revoke
    try:
        await client.validate_access_token(leaked, audiences=frozenset())
        assert jwks_fetches(stub) == 1
        stub.key = new_rsa_key(stub.key.kid or "stub-1")  # same kid, new key material
        now[0] += 59 * 60  # within the max age: no early refetch, the cached key still works
        await client.validate_access_token(leaked, audiences=frozenset())
        assert jwks_fetches(stub) == 1
        now[0] += 2 * 60  # past the max age: refetched, the revoked key is gone
        with pytest.raises(OidcError):
            await client.validate_access_token(leaked, audiences=frozenset())
        assert jwks_fetches(stub) == 2
        fresh = long_lived(stub, "alice")
        assert (await client.validate_access_token(fresh, audiences=frozenset())).subject
        # A forged token with the (new) known kid still causes no fetch.
        forger = OidcStub(key=new_rsa_key(stub.key.kid or "stub-1"))
        with pytest.raises(OidcError):
            await client.validate_access_token(long_lived(forger, "mallory"), audiences=frozenset())
        assert jwks_fetches(stub) == 2
    finally:
        await client.aclose()


async def test_a_failed_refetch_keeps_the_keys_for_a_grace_period_then_fails_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stub = OidcStub()
    idp = FlakyIdp(stub)
    now = [time.time()]
    client = clocked_client(idp, now)
    token = long_lived(stub, "alice")
    try:
        await client.validate_access_token(token, audiences=frozenset())
        idp.down = True
        now[0] += 61 * 60
        with caplog.at_level(logging.WARNING, logger="roottrail_app.security.oidc"):
            claims = await client.validate_access_token(token, audiences=frozenset())
        assert claims.subject == "alice"
        assert any("JWKS refetch failed" in r.getMessage() for r in caplog.records)
        attempts = len(idp.failed)
        # Retries are throttled: another validation a second later makes no request.
        now[0] += 1
        await client.validate_access_token(token, audiences=frozenset())
        assert len(idp.failed) == attempts
        # Past the grace period the stale keys are no longer trusted (fail closed).
        now[0] += 5 * 60
        with pytest.raises(OidcError):
            await client.validate_access_token(token, audiences=frozenset())
        # The IdP is back: the next attempt (after the throttle) refetches and validation works.
        idp.down = False
        now[0] += 61
        assert (await client.validate_access_token(token, audiences=frozenset())).subject
    finally:
        await client.aclose()


def test_jwks_max_age_bounds() -> None:
    assert OidcSettings().jwks_max_age == timedelta(hours=1)
    for bad in (timedelta(minutes=4), timedelta(hours=25)):
        with pytest.raises(ValueError, match="jwks_max_age"):
            OidcSettings(jwks_max_age=bad)
