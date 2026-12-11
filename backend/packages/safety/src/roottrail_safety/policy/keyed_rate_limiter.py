"""``KeyedRateLimiter``: one token bucket per key, in memory, with a bounded number of keys
(security review H1: per caller address in front of the Mattermost callback, per investigation and
user for the opener buttons).

At most ``max_keys`` buckets are kept; when full, the least recently used bucket is dropped (a
dropped key starts again with a full bucket, which only ever admits ``burst`` more requests).
``try_acquire`` never awaits, so on one event loop it is atomic. Per replica, like the intake
source limiter (follow-up FU-1).
"""

import math
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Final

__all__ = ["DEFAULT_MAX_KEYS", "KeyedRateLimiter"]

DEFAULT_MAX_KEYS: Final = 10_000


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated: float


class KeyedRateLimiter:
    def __init__(
        self,
        *,
        rate_per_second: float,
        burst: int,
        max_keys: int = DEFAULT_MAX_KEYS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if rate_per_second <= 0 or burst < 1 or max_keys < 1:
            msg = "rate_per_second must be positive, burst and max_keys at least 1"
            raise ValueError(msg)
        self._rate = rate_per_second
        self._burst = float(burst)
        self._max_keys = max_keys
        self._monotonic = monotonic
        self._buckets: OrderedDict[Hashable, _Bucket] = OrderedDict()

    def __len__(self) -> int:
        return len(self._buckets)

    def try_acquire(self, key: Hashable) -> int | None:
        """Take one token of ``key``: ``None``, or the whole seconds (at least 1) until a token
        is back when its bucket is empty."""
        now = self._monotonic()
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= self._max_keys:
                self._buckets.popitem(last=False)
            bucket = _Bucket(tokens=self._burst, updated=now)
            self._buckets[key] = bucket
        else:
            self._buckets.move_to_end(key)
        bucket.tokens = min(
            self._burst, bucket.tokens + max(now - bucket.updated, 0.0) * self._rate
        )
        bucket.updated = now
        if bucket.tokens >= 1.0:
            bucket.tokens -= 1.0
            return None
        return max(1, math.ceil((1.0 - bucket.tokens) / self._rate))
