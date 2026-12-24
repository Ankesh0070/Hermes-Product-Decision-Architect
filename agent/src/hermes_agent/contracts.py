"""What an application says about its tools so that a run can be checked, and what a run remembers about the reads it holds.

docs/SELF_VERIFICATION_DESIGN.md is the design; this is part of its step V2. Standard library only, no I/O, no model call. The
functions of a contract are the application's own code: the model, the task, a plan and a tool result can not add, change or turn
off one.

Every function of a contract is called through `bounded`: one that raises, overruns or answers in a shape not accepted has passed
nothing. A running function can not be interrupted, as a tool can not. Each is given its own copy of the arguments, so none can
change what is run.
"""
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

MAX_RESOURCES = 32                       # names one call may declare
MAX_RESOURCE_CHARS = 200
MAX_AGE_SECONDS = 3600.0                 # no run is longer
CUT_MARK = "\n[result cut]"              # what the runner appends to a result it shortened (secbase.core.tools)


class Verdict:
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    PARTIAL = "partial"                  # from `validate` only: right as far as it goes, but not all of it


class ProbeOutcome:
    CONFIRMED_DONE = "confirmed_done"
    CONFIRMED_NOT_DONE = "confirmed_not_done"
    STILL_UNKNOWN = "still_unknown"


@dataclass(frozen=True)
class Probe:
    """A read-only call that looks whether a write whose outcome is not known happened.

    `args_from(arguments)` gives the probe tool's arguments from the write's. `expect(arguments, result_text)` gives a Verdict:
    PASSED the effect is there, FAILED it is not there, anything else that this can not be told. PASSED has to mean something
    that only this write could have produced (its id, its version): what was already there before looks the same."""
    tool: str
    args_from: Callable
    expect: Callable

    def __post_init__(self):
        if not isinstance(self.tool, str) or not self.tool:
            raise ValueError("a probe names a tool")
        if not callable(self.args_from) or not callable(self.expect):
            raise ValueError("args_from and expect are functions")


@dataclass(frozen=True)
class ToolContract:
    """What the application knows about one tool. Every part is optional."""
    resources: Optional[Callable] = None           # (arguments) -> the names of what the call reads or writes
    precheck: Optional[Callable] = None            # (principal, arguments, RunView) -> Verdict: only PASSED lets the call run
    validate: Optional[Callable] = None            # (arguments, result_text) -> Verdict, PARTIAL included
    probe: Optional[Probe] = None                  # for a tool with effects
    max_age_seconds: Optional[float] = None        # how long a read stays usable
    describe: Optional[Callable] = None            # (arguments) -> a short phrase for the server's sentence about a write

    def __post_init__(self):
        for name in ("resources", "precheck", "validate", "describe"):
            if getattr(self, name) is not None and not callable(getattr(self, name)):
                raise ValueError(f"{name} is a function or None")
        if self.probe is not None and not isinstance(self.probe, Probe):
            raise ValueError("probe is a Probe or None")
        age = self.max_age_seconds
        if age is None:
            return
        # one chain: NaN fails every comparison, so it fails here too
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not 0 < age <= MAX_AGE_SECONDS:
            raise ValueError(f"max_age_seconds must be a finite number above 0 and at most {MAX_AGE_SECONDS}")


@dataclass(frozen=True)
class RunView:
    """What a precheck may look at: call records and resource names, never an argument, a result or the model's words."""
    records: tuple                                 # execution.CallRecord
    observed: frozenset                            # resources with a usable read in this run that is still current
    unresolved: frozenset                          # resources of a write that was not conclusively confirmed


def copy_of(arguments: Mapping) -> dict:
    return json.loads(json.dumps(dict(arguments), allow_nan=False))


def bounded(function: Callable, clock: Callable[[], float], limit: float, *args: Any) -> tuple:
    """(True, what it returned) or (False, None) when it raised or took longer than `limit`."""
    began = clock()
    try:
        value = function(*args)
    except Exception:                                    # noqa: BLE001 - its error text goes no further
        return False, None
    if not clock() - began <= limit:                     # what an overrun returned is discarded
        return False, None
    return True, value


def verdict_of(function: Callable, clock: Callable[[], float], limit: float, *args: Any,
               accepted: tuple = (Verdict.PASSED, Verdict.FAILED, Verdict.INCONCLUSIVE)) -> str:
    """The function's verdict, and `inconclusive` for anything else: True is not PASSED."""
    ran, value = bounded(function, clock, limit, *args)
    return value if ran and type(value) is str and value in accepted else Verdict.INCONCLUSIVE


def resources_of(contract: Optional[ToolContract], arguments: Mapping, clock: Callable[[], float],
                 limit: float) -> Optional[frozenset]:
    """What one call touches. None: nothing is declared, or it could not be told; then it is taken to touch anything."""
    if contract is None or contract.resources is None:
        return None
    ran, value = bounded(contract.resources, clock, limit, copy_of(arguments))
    if not ran or not isinstance(value, (tuple, list, set, frozenset)) or not 0 < len(value) <= MAX_RESOURCES:
        return None
    if not all(isinstance(name, str) and 0 < len(name) <= MAX_RESOURCE_CHARS for name in value):
        return None
    return frozenset(value)


class Freshness:
    """One run's epochs: which reads have been overtaken by a write of the same run, or are too old. A change made outside the run
    is not seen."""

    def __init__(self):
        self._moves = 0                          # counts the effects of this run
        self._all = 0                            # the last one that could have touched anything
        self._moved: dict = {}                   # resource -> the last effect on it
        self._reads: dict = {}                   # call number -> (resources, effects before it, time, max age)
        self._writes: dict = {}                  # the same for a write's own result: evidence, but not something observed

    def effect(self, resources: Optional[frozenset]) -> None:
        """A call with effects ran, or may have."""
        self._moves += 1
        if resources is None:
            self._all = self._moves
        else:
            for name in resources:
                self._moved[name] = self._moves

    def read(self, number: int, resources: Optional[frozenset], now: float, max_age: Optional[float]) -> None:
        self._reads[number] = (resources, self._moves, now, max_age)

    def wrote(self, number: int, resources: Optional[frozenset], now: float, max_age: Optional[float]) -> None:
        """A write's result, noted after its own effect: a later effect overtakes it."""
        self._writes[number] = (resources, self._moves, now, max_age)

    def has(self, number: int) -> bool:
        return number in self._reads

    def tracked(self, number: int) -> bool:
        return number in self._reads or number in self._writes

    def stale(self, number: int, now: float) -> str:
        """"" while the read is current, "moved" after an effect on what it read, "aged" past its age."""
        resources, seen, at, max_age = self._reads.get(number) or self._writes[number]
        if resources is None:                    # nothing says what it depends on: any effect since overtakes it
            moved = self._moves > seen
        else:
            moved = self._all > seen or any(self._moved.get(name, 0) > seen for name in resources)
        if moved:
            return "moved"
        if max_age is not None and not now - at <= max_age:
            return "aged"
        return ""

    def current(self, now: float) -> frozenset:
        """The resources of every read that is still current."""
        out: set = set()
        for number, (resources, _seen, _at, _age) in self._reads.items():
            if resources and not self.stale(number, now):
                out |= resources
        return frozenset(out)


__all__ = ["ToolContract", "Probe", "ProbeOutcome", "RunView", "Verdict", "Freshness", "bounded", "verdict_of", "resources_of",
           "copy_of", "CUT_MARK", "MAX_AGE_SECONDS", "MAX_RESOURCES", "MAX_RESOURCE_CHARS"]
