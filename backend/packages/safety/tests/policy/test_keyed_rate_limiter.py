"""``KeyedRateLimiter``: per-key token buckets with a bounded key set (security review H1b, H1d)."""

import pytest

from roottrail_safety.policy import KeyedRateLimiter


def test_burst_refill_retry_after_and_independent_keys() -> None:
    now = [0.0]
    limiter = KeyedRateLimiter(rate_per_second=0.5, burst=2, monotonic=lambda: now[0])
    assert limiter.try_acquire("a") is None
    assert limiter.try_acquire("a") is None
    assert limiter.try_acquire("a") == 2
    assert limiter.try_acquire("b") is None
    now[0] = 2.0
    assert limiter.try_acquire("a") is None


def test_key_count_is_bounded() -> None:
    limiter = KeyedRateLimiter(rate_per_second=1, burst=1, max_keys=100, monotonic=lambda: 0.0)
    for i in range(10_000):
        limiter.try_acquire(i)
    assert len(limiter) == 100


def test_invalid_limits_are_refused() -> None:
    with pytest.raises(ValueError, match="positive"):
        KeyedRateLimiter(rate_per_second=0, burst=1)
