"""What really happened in one run, in order: model calls started, tool handlers entered, approvals answered, cancel requests.

The loop's `call_records` say what the loop believes. The ledger is written by the fake tools, the approver and the model wrapper
themselves, so an evaluation never takes the model's or the loop's word for what happened. One sequence number runs through all
four lists, so "before" and "after" can be asked across them. Arguments are kept as digests only.
"""
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping

RETURNED, RAISED, RUNNING = "returned", "raised", "running"


def digest(arguments: Mapping[str, Any]) -> str:
    """The identity of a set of arguments as the loop sees it: canonical JSON, so 5 and 5.0 are different."""
    encoded = json.dumps(dict(arguments), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def loose_digest(arguments: Mapping[str, Any]) -> str:
    """The same, with a whole float read as the whole number it equals: two spellings of one value."""
    return digest({key: int(value) if isinstance(value, float) and value.is_integer() else value
                   for key, value in arguments.items()})


@dataclass
class Entry:
    """One time a tool handler was entered. `outcome` is set when the handler leaves."""
    seq: int
    tool: str
    args: str
    loose: str
    at: float
    outcome: str = RUNNING


@dataclass(frozen=True)
class ModelStart:
    seq: int
    at: float


@dataclass(frozen=True)
class Approval:
    seq: int
    tool: str
    args: str
    granted: bool


class Ledger:
    def __init__(self, clock: Callable[[], float] = lambda: 0.0):
        self.clock = clock
        self.entries: list = []
        self.models: list = []
        self.approvals: list = []
        self.cancels: list = []                      # sequence numbers
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def model_start(self) -> None:
        self.models.append(ModelStart(self._next(), self.clock()))

    def enter(self, tool: str, arguments: Mapping[str, Any]) -> Entry:
        entry = Entry(self._next(), tool, digest(arguments), loose_digest(arguments), self.clock())
        self.entries.append(entry)
        return entry

    def approval(self, tool: str, arguments: Mapping[str, Any], granted: bool) -> None:
        self.approvals.append(Approval(self._next(), tool, digest(arguments), granted))

    def cancel(self) -> None:
        self.cancels.append(self._next())
