"""Per-alert-source rate limit of the intake webhooks (FR-041, research R4, T110).

One token bucket per configured source (`roottrail.alert-sources.<name>.rate-limit`, default
10 requests/s with a burst of 50). A request that finds the bucket empty gets 429 with a
`Retry-After` header (whole seconds until a token is back) and is counted in the
`roottrail.intake.rate_limited{source}` metric; it is not audited (data-model.md: a flood must not
flood the audit table).

The buckets live in memory, per `roottrail-api` replica, so the effective limit is
`rate-limit x replicas`. Accepted for the pilot by the product owner on 2026-12-09.
FU-1 (plan.md "Tracked follow-ups"): move to a shared Postgres-backed limit before RootTrail scales
out beyond the pilot replica count or the pilot services.

`try_acquire` never awaits, so on the single event loop of the process it is atomic.
"""

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus

from opentelemetry import metrics
from opentelemetry.metrics import Meter

from roottrail_app.config.alert_sources import RateLimitSettings
from roottrail_app.problem_details import ProblemError

__all__ = ["RateLimitedError", "SourceRateLimiter"]


class RateLimitedError(ProblemError):
    def __init__(self, retry_after: int) -> None:
        super().__init__(
            HTTPStatus.TOO_MANY_REQUESTS,
            "Rate limit of this alert source exceeded; retry later.",
            problem_type="rate-limited",
            headers={"Retry-After": str(retry_after)},
        )
        self.retry_after = retry_after


@dataclass(slots=True)
class _Bucket:
    rate: float
    burst: float
    tokens: float
    updated: float

    def take(self, now: float) -> float | None:
        """Take one token; `None` when taken, else the seconds until one is available."""
        self.tokens = min(self.burst, self.tokens + max(now - self.updated, 0.0) * self.rate)
        self.updated = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return None
        return (1.0 - self.tokens) / self.rate


class SourceRateLimiter:
    def __init__(
        self,
        limits: Mapping[str, RateLimitSettings],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        meter: Meter | None = None,
    ) -> None:
        self._limits = dict(limits)
        self._monotonic = monotonic
        self._buckets: dict[str, _Bucket] = {}
        self._limited = (meter or metrics.get_meter("roottrail_app")).create_counter(
            "roottrail.intake.rate_limited",
            unit="{request}",
            description="Intake webhook requests refused by the per-source rate limit (429)",
        )

    def try_acquire(self, source: str) -> int | None:
        """Admit one request of `source` (a configured, authenticated source name): `None`, or
        the `Retry-After` seconds (at least 1) when its bucket is empty. Unknown sources get the
        default limit."""
        now = self._monotonic()
        bucket = self._buckets.get(source)
        if bucket is None:
            limit = self._limits.get(source) or RateLimitSettings()
            bucket = _Bucket(
                rate=limit.requests_per_second,
                burst=float(limit.burst),
                tokens=float(limit.burst),
                updated=now,
            )
            self._buckets[source] = bucket
        wait = bucket.take(now)
        if wait is None:
            return None
        self._limited.add(1, {"source": source})
        return max(1, math.ceil(wait))

    def check(self, source: str) -> None:
        """`try_acquire`, raising `RateLimitedError` (429 + `Retry-After`) when limited."""
        retry_after = self.try_acquire(source)
        if retry_after is not None:
            raise RateLimitedError(retry_after)
