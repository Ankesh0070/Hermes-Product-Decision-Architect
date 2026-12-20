"""Rate-limit hook. No external infrastructure: the default limiter is an in-process token bucket.

The hook is the `RateLimiter` protocol. To share limits across several server processes, pass your own object
(for example one backed by Redis) to `create_app(rate_limiter=...)`; nothing else changes.
"""
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Protocol


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after: float          # seconds until one more request would be allowed; 0.0 when allowed


class RateLimiter(Protocol):
    def hit(self, key: str, limit: int, window: float) -> RateDecision:
        """Spend one request from `key`'s allowance of `limit` per `window` seconds."""

    def peek(self, key: str, limit: int, window: float) -> RateDecision:
        """Same answer as hit(), without spending anything."""


class InMemoryRateLimiter:
    """Token bucket per key: `limit` requests of burst, refilled evenly over `window` seconds.
    Memory is bounded: past `max_keys` the least recently used key is forgotten."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, max_keys: int = 10_000):
        self._clock = clock
        self._max_keys = max_keys
        self._buckets: "OrderedDict[str, list]" = OrderedDict()      # key -> [tokens, last_refill]
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._buckets)

    def _refill(self, key: str, limit: int, window: float):
        now = self._clock()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = [float(limit), now]
            while len(self._buckets) > self._max_keys:
                self._buckets.popitem(last=False)
        else:
            tokens, last = bucket
            bucket[0] = min(float(limit), tokens + (now - last) * (limit / window))
            bucket[1] = now
            self._buckets.move_to_end(key)
        return bucket

    def _decide(self, bucket, limit: int, window: float, spend: bool) -> RateDecision:
        if bucket[0] >= 1.0:
            if spend:
                bucket[0] -= 1.0
            return RateDecision(True, limit, int(bucket[0]), 0.0)
        return RateDecision(False, limit, 0, (1.0 - bucket[0]) * window / limit)

    def hit(self, key: str, limit: int, window: float) -> RateDecision:
        with self._lock:
            return self._decide(self._refill(key, limit, window), limit, window, True)

    def peek(self, key: str, limit: int, window: float) -> RateDecision:
        with self._lock:
            return self._decide(self._refill(key, limit, window), limit, window, False)
