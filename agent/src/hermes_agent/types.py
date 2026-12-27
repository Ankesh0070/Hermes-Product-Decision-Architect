"""The shapes the loop speaks in: plain frozen data, standard library only.

A model is any callable `model(system, transcript, tools) -> Turn`. It never touches a tool: it only ASKS (a `Turn` with
`tool_calls`), and the loop decides. Everything it asks is treated as data that an attacker may have influenced.

    system      the one trusted text: the server's own instructions (a fixed paragraph describes the untrusted-data block)
    transcript  a tuple of `Message`: the task, the model's own earlier turns and the tool results, each of the first and last
                kind already wrapped as untrusted data
    tools       a tuple of plain dicts describing only the tools THIS caller is allowed to use

An adapter for a provider may need its own reply back, whole, on the next call. It puts that in `Turn.provider_state`, a string
the loop never reads: it counts it against the text budget and copies it to that reply's `Message`, nowhere else.
"""
from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class ToolCall:
    """What the model asked for. `id` is the provider's own label: it is never trusted or used (the loop numbers the calls)."""
    name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    id: str = ""


@dataclass(frozen=True)
class Turn:
    """One model reply: either a final answer (`text`, no calls) or a request for tools (`tool_calls`, `text` is a note)."""
    text: str = ""
    tool_calls: tuple = ()
    provider_state: str = ""               # the adapter's own, opaque: never parsed, never an instruction, never logged


@dataclass(frozen=True)
class Message:
    """One entry of the transcript. role: user (the task, as untrusted data) | assistant (the model's earlier turn) | tool (a result)."""
    role: str
    content: str
    call_id: str = ""                      # tool: which numbered call this answers
    name: str = ""                         # tool: the registered tool name, or "(unknown)"
    calls: tuple = ()                      # assistant: the calls it made, as ToolCall
    provider_state: str = ""               # assistant: what the adapter returned with that turn, unchanged


class Stop:
    """Why a run ended. A fixed set of words: logged, tested on, never carrying text from the model or a tool."""
    DONE = "done"                          # a final answer passed the output guard
    BUDGET = "budget"                      # a limit was reached (detail says which)
    DENIED = "denied"                      # too many refused tool calls
    LOOP = "loop_detected"                 # the same call was asked for again and again
    ERROR = "error"                        # the model failed, answered in a shape not accepted, or too many calls failed
    WITHHELD = "output_withheld"           # the final answer was refused by the output guard
    CANCELLED = "cancelled"                # the caller asked it to stop
    REFUSED = "input_refused"              # the task itself was refused before any model call
    PLAN_REJECTED = "plan_rejected"        # planned runs: the model never produced a plan the server accepts
    UNVERIFIED = "unverified"              # `enforce` only: the answer could not be verified, so none of it is delivered
    ALL = (DONE, BUDGET, DENIED, LOOP, ERROR, WITHHELD, CANCELLED, REFUSED, PLAN_REJECTED, UNVERIFIED)


# The ceilings no configuration may exceed: a limit that is "unlimited" in practice is not a limit.
HARD = {"max_steps": 100, "max_tool_calls": 500, "max_calls_per_turn": 16, "max_seconds": 3600.0, "max_chars": 5_000_000,
        "max_repeat": 20, "max_denials": 50, "max_task_chars": 100_000, "max_argument_chars": 100_000, "max_answer_chars": 1_000_000,
        "max_plan_steps": 20, "max_plan_retries": 5, "max_plan_chars": 50_000, "max_step_calls": 16, "max_step_result_chars": 50_000}


@dataclass(frozen=True)
class Limits:
    """Every run is bounded. A zero, a negative number, a boolean or a value above its ceiling is refused when the Limits is built."""
    max_steps: int = 12                    # model calls
    max_tool_calls: int = 24               # tool calls asked for, allowed or not, and every retry
    max_calls_per_turn: int = 4            # tool calls in one model reply
    max_seconds: float = 120.0             # wall clock for the whole run (a tool already running is not interrupted)
    max_chars: int = 200_000               # model text + tool results, together; planned runs count them again when copied onward
    max_repeat: int = 3                    # the same call (name + arguments) may be asked for this many times; the next one ends the run
    max_denials: int = 3                   # calls that did not succeed (refused, failed, unknown) before the run ends
    max_task_chars: int = 8_000
    max_argument_chars: int = 4_000        # one call's arguments, as JSON
    max_answer_chars: int = 20_000         # the final answer (the output guard refuses a longer one)
    # planned runs (planner.py). A plan can only ask for less than these: what it declares is clamped, never added to.
    max_plan_steps: int = 8
    max_plan_retries: int = 2              # further planning calls after a plan the server does not accept
    max_plan_chars: int = 8_000
    max_step_calls: int = 6                # tool calls inside one step
    max_step_result_chars: int = 4_000     # what one step hands to the steps that depend on it

    def __post_init__(self):
        for name, ceiling in HARD.items():
            value = getattr(self, name)
            whole = name != "max_seconds"
            if isinstance(value, bool) or not isinstance(value, int if whole else (int, float)):
                raise ValueError(f"{name} must be a number")
            # one chain on purpose: every comparison with NaN is False, so `value <= 0 or value > ceiling` let NaN through,
            # and a NaN wall clock is a wall clock that never expires. Here NaN fails the chain, and so do 0, negatives and infinity.
            if not (0 < value <= ceiling):
                raise ValueError(f"{name} must be a finite number above 0 and at most {ceiling}")


@dataclass(frozen=True)
class TraceStep:
    """What happened at one step, with no content: no task, no arguments, no result, no model text."""
    n: int
    kind: str                              # model | tool | final; planned runs: plan, step, approval; verify
    name: str                              # the registered tool name for kind=tool, else ""
    outcome: str                           # a fixed word: ok, denied, withheld, flagged, failed, bad_turn, ...
    chars: int
    seconds: float
    step: int = 0                          # planned runs: the plan step's position (1-based, a number and not the model's id); else 0


@dataclass(frozen=True)
class RunResult:
    text: str                              # the guarded final answer, or the fixed fallback
    stop: str                              # one of Stop.ALL
    detail: str = ""                       # a fixed word that narrows `stop` (steps, seconds, tool_calls, unknown_tool, ...)
    steps: int = 0                         # model calls made
    tool_calls: int = 0                    # tool calls asked for, and every retry
    trace: tuple = ()                      # TraceStep, in order
    outcomes: tuple = ()                   # planned runs: (step id, status) in the order the steps were taken
    plan_hash: str = ""                    # planned runs: the fingerprint of the accepted plan
    call_records: tuple = ()               # execution.CallRecord, one per attempt, in order
    verification: Any = None               # verify.Verification, when the agent was given a VerificationPolicy
    completion: str = ""                   # effects.Completion of the run's writes, when there is an action journal

    @property
    def ok(self) -> bool:
        """A final answer, and - for a planned run - every step of the plan carried out. With an action journal, also every
        write verified: one that failed, was refused or cancelled, or is not known is no success."""
        return (self.stop == Stop.DONE and self.completion in ("", "completed", "no_write")
                and all(status == "ok" for _step, status in self.outcomes))
