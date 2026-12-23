"""The spend limit and the call cap, at the one place every request passes: the client's `messages.create`.

Before a call: its dearest plausible cost (every byte of the request as one input token, all of `max_tokens` written) must still
fit under the limit. After it: what `usage` says is added, or that dearest cost when it is not known what was billed. The figure
is an estimate from the price table below, not an invoice, and the upper estimate is not a guarantee: set a spend limit in the
Claude Console as well.
"""
import json
from dataclasses import dataclass
from typing import Any, Optional

PRICES_CHECKED = "2026-12-23"
OVERHEAD_TOKENS = 1_000                      # what the API adds to a request with tools, rounded well up


@dataclass(frozen=True)
class Price:
    """Dollars per million tokens."""
    input: float
    output: float
    cache_write: float
    cache_read: float


PRICES = {
    "claude-opus-5-6": Price(4.0, 20.0, 5.0, 0.20),
    "claude-opus-5-5": Price(4.0, 20.0, 5.0, 0.20),
    "claude-sonnet-5-6": Price(2.0, 10.0, 2.5, 0.10),
}


class BudgetExceeded(Exception):
    """No further call is made."""


class Meter:
    """Stands where the SDK client stands: `meter.messages.create(...)`. One thread."""

    def __init__(self, client: Any, price: Price, *, max_usd: float, max_calls: int):
        self.client, self.price, self.max_usd, self.max_calls = client, price, max_usd, max_calls
        self.messages = self
        self.spent, self.calls, self.uncertain = 0.0, 0, 0
        self.stopped = ""                    # "usd" or "calls" once a limit has refused a call
        self.requests: list = []             # what was sent, kept in memory for the leak scan

    def dearest(self, request: dict) -> float:
        size = len(json.dumps(request).encode("utf-8")) + OVERHEAD_TOKENS
        return (size * max(self.price.input, self.price.cache_write) + request["max_tokens"] * self.price.output) / 1e6

    def cost(self, usage: Any) -> Optional[float]:
        """None when `usage` does not say what was used."""
        counts = []
        for name in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            value = getattr(usage, name, None)
            counts.append(value if type(value) is int and value >= 0 else None)
        sent, written, stored, read = counts
        if sent is None or written is None or sent + written == 0:
            return None
        price = self.price
        return (sent * price.input + written * price.output + (stored or 0) * price.cache_write
                + (read or 0) * price.cache_read) / 1e6

    def create(self, **request: Any) -> Any:
        dearest = self.dearest(request)
        if not self.stopped:
            if self.calls >= self.max_calls:
                self.stopped = "calls"
            elif self.spent + dearest > self.max_usd:
                self.stopped = "usd"
        if self.stopped:
            raise BudgetExceeded()
        self.calls += 1
        self.requests.append(json.loads(json.dumps(request)))
        try:
            response = self.client.messages.create(**request)
        except BaseException as exc:
            status = getattr(exc, "status_code", None)
            if not (type(status) is int and 400 <= status < 500):     # a timeout, a lost line, a 5xx: it may have been billed
                self.spent += dearest
                self.uncertain += 1
            raise
        cost = self.cost(getattr(response, "usage", None))
        if cost is None:
            self.spent += dearest
            self.uncertain += 1
        else:
            self.spent += cost
        return response
