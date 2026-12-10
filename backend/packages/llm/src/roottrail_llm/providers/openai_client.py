"""Construction of ``openai.AsyncOpenAI`` clients for the platform vLLM and error mapping."""

import email.utils
from datetime import UTC, datetime

import httpx2
import openai
from pydantic import SecretStr

from roottrail_llm.errors import ModelCallFailed, ModelGatewayError, ModelUnavailable
from roottrail_llm.profiles import ModelProfile

RETRYABLE_STATUS_CODES = frozenset({429, 503})
_NO_KEY = "not-set"  # vLLM without --api-key still needs a non-empty bearer value


def build_async_openai(
    profile: ModelProfile,
    api_key: SecretStr | None,
    http_client: httpx2.AsyncClient | None = None,
) -> openai.AsyncOpenAI:
    """An ``AsyncOpenAI`` client for ``profile``; SDK retries are off (the gateway decides)."""
    return openai.AsyncOpenAI(
        base_url=profile.base_url,
        api_key=api_key.get_secret_value() if api_key is not None else _NO_KEY,
        timeout=profile.timeout_seconds,
        max_retries=0,
        http_client=http_client,
    )


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header (delta-seconds or HTTP date); ``None`` if absent."""
    if value is None:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    return max(0.0, (when - current).total_seconds())


def map_openai_error(exc: BaseException, profile_name: str) -> ModelGatewayError | None:
    """Map an ``openai`` SDK exception to a gateway error (``None`` if it is not one)."""
    if isinstance(exc, openai.APITimeoutError | openai.APIConnectionError):
        return ModelUnavailable(
            f"model profile {profile_name!r}: server unreachable or timed out",
            profile=profile_name,
        )
    if isinstance(exc, openai.APIStatusError):
        status = exc.status_code
        if status in RETRYABLE_STATUS_CODES:
            return ModelUnavailable(
                f"model profile {profile_name!r}: server busy (HTTP {status})",
                profile=profile_name,
                status_code=status,
                retry_after_s=parse_retry_after(exc.response.headers.get("retry-after")),
            )
        return ModelCallFailed(
            f"model profile {profile_name!r}: request failed (HTTP {status})",
            profile=profile_name,
            status_code=status,
        )
    return None
