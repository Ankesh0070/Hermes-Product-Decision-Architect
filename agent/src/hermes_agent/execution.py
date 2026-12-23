"""What is known about each tool call afterwards, and what may be tried again. Standard library only.

A call that raised is not the same as a call that did nothing: a handler can write and then fail. So every attempt gets a state,
and anything that may have happened and did not come back is `unknown`, never `refused`. See docs/AGENT_EXECUTION.md.
"""
from dataclasses import dataclass

MAX_RETRIES = 3


class CallState:
    """What is known about the effect of one attempt. A fixed set of words, carrying nothing from the model or a tool."""
    DONE = "done"                          # the handler returned; this does not say the effect was checked
    REFUSED = "refused"                    # turned down before the handler, or by a tool listed as read-only: nothing happened
    FAILED = "failed"                      # a tool listed as read-only raised: nothing happened, by the application's word
    UNKNOWN = "unknown"                    # it may or may not have happened
    ALL = (DONE, REFUSED, FAILED, UNKNOWN)


@dataclass(frozen=True)
class CallRecord:
    """One attempt at one call: no arguments, no result, no model text, no exception text."""
    n: int                                 # the number of the call in this run
    step: int                              # planned runs: the plan step's position (1-based); else 0
    tool: str                              # the registered tool name, or "(unknown)"
    attempt: int                           # 1; higher for a retry
    state: str                             # one of CallState.ALL
    withheld: bool = False                 # done, but the result can not be used


@dataclass(frozen=True)
class ExecutionPolicy:
    """What the application knows about its tools, and how often something is tried again. The default retries nothing and
    assumes every tool has effects."""
    read_only_tools: frozenset = frozenset()    # tool names. Listing a tool that writes is an error nothing here can detect
    model_retries: int = 0                      # further attempts after a model call that raised
    tool_retries: int = 0                       # further attempts after a listed read-only tool raised

    def __post_init__(self):
        if isinstance(self.read_only_tools, str):
            raise ValueError("read_only_tools is a set of tool names, not one string")
        names = frozenset(self.read_only_tools)
        if not all(isinstance(name, str) for name in names):
            raise ValueError("read_only_tools holds tool names")
        object.__setattr__(self, "read_only_tools", names)
        for field in ("model_retries", "tool_retries"):
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_RETRIES:
                raise ValueError(f"{field} must be a whole number from 0 to {MAX_RETRIES}")


def classify(*, handler_ran: bool, crashed: bool, read_only: bool) -> str:
    """The state of an attempt that was refused or raised. `crashed`: the handler raised an ordinary exception."""
    if not handler_ran:
        return CallState.REFUSED
    if read_only:
        return CallState.FAILED if crashed else CallState.REFUSED
    return CallState.UNKNOWN


__all__ = ["CallState", "CallRecord", "ExecutionPolicy", "classify", "MAX_RETRIES"]
