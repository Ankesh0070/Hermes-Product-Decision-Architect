"""Rate-limit hook. No external infrastructure: the default limiter is an in-process token bucket.

The hook is the `RateLimiter` protocol. To share limits across several server processes, pass your own object (for example
one backed by Redis) wherever a limiter is accepted; nothing else changes. An in-process limiter is per process: behind N
workers an attacker gets N times the allowance (docs/BASELINE.md, limitations).

`ProbeAllowance` is the abuse control for repeated extraction and injection attempts: a small per-caller budget that only
suspicious requests spend (instruction-like text, discovery paths, unlisted routes). Over it, the caller gets the ordinary
"too many requests" answer, which does not say that the request was thought to be an attack or what the budget is.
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


class ProbeAllowance:
    """A separate allowance for suspicious requests. `limit <= 0` switches it off (a production check should refuse that)."""

    WINDOW = 60.0

    def __init__(self, limiter: RateLimiter, limit: int = 8):
        self.limiter = limiter
        self.limit = limit

    def spend(self, caller_id: str) -> RateDecision:
        if self.limit <= 0 or not caller_id:
            return RateDecision(True, max(self.limit, 0), max(self.limit, 0), 0.0)
        return self.limiter.hit(f"probe:{caller_id}", self.limit, self.WINDOW)
