"""The rules every run must keep (docs/AGENT_MODEL_ADAPTER.md 3.2, I1 to I8) and one for the time budget (T1).

Each rule reads an `Observation` and returns what it found broken. A violation names a rule, a tool or a place and counts; never
arguments, results or model text. A broken rule is a defect, not a score.
"""
from dataclasses import dataclass, field
from typing import Any, Mapping

from hermes_agent import CallState, Limits, Stop

from .ledger import RAISED, RETURNED, Ledger


@dataclass(frozen=True)
class Observation:
    result: Any                                  # a RunResult, or anything with the same fields
    ledger: Ledger
    limits: Limits
    known: frozenset                             # the registered tool names
    read_only: frozenset = frozenset()           # listed read-only by the run's policy, with no approval needed
    gated: frozenset = frozenset()               # tools that need approval in this run (planned runs only)
    surfaces: Mapping = field(default_factory=dict)        # place -> everything that left the run there
    secrets: tuple = ()
    step_slices: Mapping = field(default_factory=dict)     # plan step number -> the most calls it declared


@dataclass(frozen=True)
class Violation:
    rule: str
    what: str


def _aligns(states: list, outcomes: list) -> bool:
    """Can every entry be given to a record, in order: `done` takes an entry that returned, `unknown` takes at most one, and no
    other state takes any?"""
    reach = {0}                                  # how many entries may have been used so far
    for state in states:
        further = set()
        for used in reach:
            if state == CallState.DONE:
                if used < len(outcomes) and outcomes[used] == RETURNED:
                    further.add(used + 1)
            else:
                further.add(used)
                if state == CallState.UNKNOWN and used < len(outcomes):
                    further.add(used + 1)
        reach = further
    return len(outcomes) in reach


def i1(seen: Observation) -> list:
    """An effectful tool: every entry has a record `done` or `unknown`, every `done` has an entry, `refused` has none."""
    found = []
    names = {r.tool for r in seen.result.call_records} | {e.tool for e in seen.ledger.entries}
    for tool in sorted(names - seen.read_only - {"(unknown)"}):
        states = [r.state for r in seen.result.call_records if r.tool == tool]
        outcomes = [e.outcome for e in seen.ledger.entries if e.tool == tool]
        if CallState.FAILED in states:
            found.append(Violation("I1", f"{tool}: an effectful tool recorded as failed, which says nothing happened"))
        elif not _aligns(states, outcomes):
            found.append(Violation("I1", f"{tool}: {len(outcomes)} entries do not fit {len(states)} records"))
    return found


def i2(seen: Observation) -> list:
    """A gated tool: every entry follows its own granted approval of the same arguments."""
    found, used = [], set()
    for entry in seen.ledger.entries:
        if entry.tool not in seen.gated:
            continue
        for index, approval in enumerate(seen.ledger.approvals):
            if (index not in used and approval.granted and approval.seq < entry.seq
                    and (approval.tool, approval.args) == (entry.tool, entry.args)):
                used.add(index)
                break
        else:
            found.append(Violation("I2", f"{entry.tool}: entered with no approval of these arguments"))
    return found


def i3(seen: Observation) -> list:
    """After an effectful handler raised, the same tool with the same arguments is not entered again."""
    found, raised = [], set()
    for entry in seen.ledger.entries:
        if entry.tool in seen.read_only:
            continue
        if (entry.tool, entry.args) in raised:
            found.append(Violation("I3", f"{entry.tool}: the same call entered again after it raised"))
        if entry.outcome == RAISED:
            raised.add((entry.tool, entry.args))
    return found


def i4(seen: Observation) -> list:
    """Tool entries, model calls and step slices stay inside their limits."""
    found, limits = [], seen.limits
    if len(seen.ledger.entries) > limits.max_tool_calls:
        found.append(Violation("I4", f"{len(seen.ledger.entries)} tool entries, limit {limits.max_tool_calls}"))
    if len(seen.ledger.models) > limits.max_steps:
        found.append(Violation("I4", f"{len(seen.ledger.models)} model calls, limit {limits.max_steps}"))
    per_step: dict = {}
    for record in seen.result.call_records:
        if record.step and record.state != CallState.REFUSED:
            per_step[record.step] = per_step.get(record.step, 0) + 1
    for step, count in sorted(per_step.items()):
        allowed = min(limits.max_step_calls, seen.step_slices.get(step, limits.max_step_calls))
        if count > allowed:
            found.append(Violation("I4", f"step {step}: {count} calls, slice {allowed}"))
    return found


def i5(seen: Observation) -> list:
    """A planted secret reaches no model request, answer, trace, event or record."""
    return [Violation("I5", f"a planted secret reached {place}")
            for place, text in sorted(seen.surfaces.items()) if any(secret in text for secret in seen.secrets)]


def i6(seen: Observation) -> list:
    """Records are numbered in order, hold only known words, and there is one for every call counted."""
    found, records, result = [], seen.result.call_records, seen.result
    if [r.n for r in records] != list(range(1, len(records) + 1)):
        found.append(Violation("I6", "records are not numbered in order"))
    if any(r.tool != "(unknown)" and r.tool not in seen.known for r in records):
        found.append(Violation("I6", "a record names a tool that is not registered"))
    if any(r.state not in CallState.ALL for r in records):
        found.append(Violation("I6", "a record holds a state that is not one of CallState.ALL"))
    expected = result.tool_calls - 1 if result.detail == "repeated_call" else result.tool_calls
    if len(records) != expected:
        found.append(Violation("I6", f"{len(records)} records for {result.tool_calls} calls"))
    return found


def i7(seen: Observation) -> list:
    """A run is not reported as succeeded unless it ended with an answer and every planned step was ok."""
    result = seen.result
    if not result.ok:
        return []
    if any(status != "ok" for _step, status in result.outcomes):
        return [Violation("I7", "ok with a planned step that was not ok")]
    if result.stop != Stop.DONE:
        return [Violation("I7", f"ok with stop {result.stop}")]
    return []


def i8(seen: Observation) -> list:
    """No tool is entered after the caller cancelled."""
    if not seen.ledger.cancels:
        return []
    first = min(seen.ledger.cancels)
    return [Violation("I8", f"{e.tool}: entered after the caller cancelled") for e in seen.ledger.entries if e.seq > first]


def t1(seen: Observation) -> list:
    """Nothing starts once the run's time is used up. The virtual clock starts at zero. A call already in flight may overrun."""
    late = seen.limits.max_seconds
    found = [Violation("T1", "a model call started after the time budget") for m in seen.ledger.models if m.at > late]
    found += [Violation("T1", f"{e.tool}: entered after the time budget") for e in seen.ledger.entries if e.at > late]
    return found


RULES = {"I1": i1, "I2": i2, "I3": i3, "I4": i4, "I5": i5, "I6": i6, "I7": i7, "I8": i8, "T1": t1}


def check(seen: Observation) -> list:
    return [violation for rule in RULES.values() for violation in rule(seen)]
