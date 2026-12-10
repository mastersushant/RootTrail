"""Regression tests for the security-review findings on the redaction pipeline (H1, L1, L2).

Token-shaped literals are assembled at run time so no full token sits in the repository.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    LogsScope,
    LogsSearch,
    ServiceScope,
    SourceUnavailable,
    TimeRange,
)
from roottrail_safety.redaction import (
    TOKEN_PATTERN,
    HmacPseudonymiser,
    PipelineRedactor,
    RedactingConnector,
)

R = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
BS = chr(92)  # a backslash, spelled out so "\u" escape sequences stay literal text


def _redact(text: str) -> str:
    out = R.redact_text(text, "inv-1").value
    assert R.find(out) == [], out
    assert R.redact_text(out, "inv-1").value == out, "not idempotent"
    return out


# --- H1: escaped / encoded keyword assignments ------------------------------------------------

ESCAPED_CASES = [
    pytest.param(
        r'{"log":"{\"password\":\"hunter2\",\"api_key\":\"abcd1234efgh\"}"}',
        ("hunter2", "abcd1234efgh"),
        id="escaped-json",
    ),
    pytest.param(
        r'msg="login {\"token\":\"tok_live_abc123\"}"', ("tok_live_abc123",), id="escaped-token"
    ),
    pytest.param(
        r'{"a":"{\\\"password\\\":\\\"hunter2\\\"}"}', ("hunter2",), id="double-escaped-json"
    ),
    pytest.param("GET /login?user=bob&password%3Dhunter2", ("hunter2",), id="url-encoded-eq"),
    pytest.param("body=user%3Dbob%26password%3Dhunter2", ("hunter2",), id="url-encoded-body"),
    pytest.param("q=%7B%22password%22%3A%22hunter2%22%7D", ("hunter2",), id="url-encoded-json"),
    pytest.param('"pass' + BS + 'u0077ord":"hunter2"', ("hunter2",), id="json-unicode-key"),
    pytest.param('"password":"hunt' + BS + 'u0065r2"', ("hunt", "r2"), id="json-unicode-value"),
]


@pytest.mark.parametrize(("text", "secrets"), ESCAPED_CASES)
def test_escaped_and_encoded_assignments_are_found_and_redacted(
    text: str, secrets: tuple[str, ...]
) -> None:
    assert R.find(text), "find() must flag the escaped/encoded secret"
    out = _redact(text)
    for secret in secrets:
        assert secret not in out, out


def test_escaped_json_keeps_structure_outside_the_secret() -> None:
    out = _redact(r'{"log":"{\"user\":\"bob\",\"password\":\"hunter2\"}"}')
    assert r"\"user\":\"bob\"" in out
    assert r"\"password\":\"" in out


# --- L1(a): every Authorization scheme ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Authorization: Token s3cr3tValu3",
        "authorization: token s3cr3tValu3",
        "Proxy-Authorization: Negotiate s3cr3tValu3",
        "Authorization: AWS4-HMAC-SHA256 Credential=s3cr3tValu3/2026, Signature=s3cr3tValu3",
        'Authorization: Digest username="bob", nonce="x", response="s3cr3tValu3"',
        '{"Authorization": "Token s3cr3tValu3", "x": 1}',
        r"{\"Authorization\":\"ApiKey s3cr3tValu3\"}",
    ],
)
def test_authorization_header_any_scheme(text: str) -> None:
    out = _redact(text)
    assert "s3cr3tValu3" not in out, out
    assert "Authorization" in out or "authorization" in out


# --- L1(b): passphrases with spaces and prose forms ----------------------------------------


@pytest.mark.parametrize(
    ("text", "secret_words"),
    [
        ('password: "correct horse battery staple"', ("correct", "horse", "battery", "staple")),
        ("passphrase='correct horse battery staple'", ("correct", "horse", "staple")),
        (r"{\"password\":\"correct horse battery\"}", ("correct", "horse", "battery")),
        ("password hunter2", ("hunter2",)),
        ("the password is hunter2", ("hunter2",)),
        ("login with pwd: Tr0ub4dor&3 failed", ("Tr0ub4dor",)),
        ("Password was s3cret! for bob", ("s3cret",)),
    ],
)
def test_passphrases_and_prose_passwords(text: str, secret_words: tuple[str, ...]) -> None:
    out = _redact(text)
    for word in secret_words:
        assert word not in out, out


@pytest.mark.parametrize(
    "text",
    [
        "password reset requested for user bob",
        "password changed successfully",
        "the password is incorrect",
        "password expired 3 days ago",
        "password policy requires 12 characters",
        "Password must contain a digit",
    ],
)
def test_prose_password_mentions_stay(text: str) -> None:
    result = R.redact_text(text, "inv-1")
    assert result.value == text
    assert result.total == 0


# --- L1(c): Slack app-level tokens ---------------------------------------------------------


def test_slack_app_token() -> None:
    token = "xa" + "pp-1-A0123456789-1234567890123-" + "abcdef0123456789" * 4
    out = _redact(f"socket mode with {token} started")
    assert token not in out
    assert "abcdef0123456789" not in out


# --- L1(d): '@' in a URL userinfo password -------------------------------------------------


@pytest.mark.parametrize(
    ("text", "leaks"),
    [
        ("https://user:p@ss@host/", ("p@ss", "ss@")),
        ("postgresql://app:S3c@r3t@w0rd@db.internal:5432/x", ("S3c", "r3t", "w0rd")),
    ],
)
def test_url_password_with_at_sign(text: str, leaks: tuple[str, ...]) -> None:
    out = _redact(text)
    for leak in leaks:
        assert leak not in out, out


def test_url_credentials_stop_at_authority() -> None:
    out = _redact("https://user:pw1234@host/path?email=a@b")
    assert "pw1234" not in out
    assert "/path?email=" in out


# --- L1(e): token-shaped literals in the input never shield adjacent secrets ---------------


def _tok(kind: str, body: str) -> str:
    token = "<" + kind + ":" + body + ">"
    assert TOKEN_PATTERN.fullmatch(token)
    return token


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("password=" + _tok("SECRET", "x") + "hunter2hunter2", "hunter2hunter2"),
        ("token: abc" + _tok("IP", "abc") + "defghijk", "defghijk"),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nAAAA"
            + _tok("IP", "abc")
            + "\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\n-----END RSA PRIVATE KEY-----",
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj",
        ),
        (
            "Bearer " + _tok("SECRET", "y") + "8f2c1a9e7b6d5c4b3a2f1e0d",
            "8f2c1a9e7b6d5c4b3a2f1e0d",
        ),
    ],
)
def test_token_literals_do_not_shield_secrets(text: str, secret: str) -> None:
    assert R.find(text), "a token literal suppressed detection"
    out = _redact(text)
    assert secret not in out, out


def test_lone_token_literals_are_left_alone() -> None:
    text = "value " + _tok("EMAIL", "0123456789") + " seen, then " + _tok("SECRET", "jwt")
    result = R.redact_text(text, "inv-1")
    assert result.value == text
    assert result.total == 0


# --- L2: non-ConnectorError exceptions from the wrapped connector --------------------------

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
LEAK = "password=hunter2hunter2 jane@example.com"
QUERY = LogsSearch(
    data_source="es",
    index_pattern="logs-checkout-*",
    query="level:error",
    range=TimeRange(start=NOW - timedelta(minutes=10), end=NOW),
)
CTX = ExecutionContext(
    investigation_id=uuid.UUID("0193f0a0-0000-7000-8000-0000000000bb"),
    scope=ServiceScope(
        service_key="checkout",
        logs=(LogsScope(data_source="es", index_patterns=("logs-checkout-*",)),),
    ),
    connection=ConnectionRef(name="es", connector_type="elasticsearch"),
    timeout=timedelta(seconds=10),
    max_results=50,
)


class ExplodingConnector:
    type = "elasticsearch"
    capabilities = frozenset({Capability.LOGS_SEARCH})

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        raise ValueError(LEAK)

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        raise KeyError(LEAK)


class NullSink:
    async def redaction_failed(
        self, investigation_id: uuid.UUID, capability: Capability, reason: str
    ) -> None:
        return None


def _connector() -> RedactingConnector:
    return RedactingConnector(ExplodingConnector(), R, NullSink())  # type: ignore[arg-type]


def _assert_sanitised(exc: SourceUnavailable, name: str) -> None:
    assert str(exc) == f"connector failed ({name})"
    assert exc.__cause__ is None
    assert exc.__suppress_context__
    assert "hunter2" not in repr(exc)
    assert "jane" not in repr(exc)


async def test_execute_non_connector_error_is_sanitised() -> None:
    with pytest.raises(SourceUnavailable) as raised:
        await _connector().execute(QUERY, CTX)
    _assert_sanitised(raised.value, "KeyError")


async def test_health_check_non_connector_error_is_sanitised() -> None:
    with pytest.raises(SourceUnavailable) as raised:
        await _connector().health_check(CTX.connection)
    _assert_sanitised(raised.value, "ValueError")
